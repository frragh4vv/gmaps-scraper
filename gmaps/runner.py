"""One scrape job: shared by the CLI and the web UI.

Stages: plan area -> search Google Maps -> (optional) details / reviews / photos
per place -> (optional) website contacts.
"""
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from .contacts import enrich
from .details import DetailsClient
from .limiter import Pacer
from .planner import Area, Collector, geocode, parse_maps_link, run_grid, run_point
from .search import SearchClient

DEFAULTS = {
    "queries": [],
    "area_mode": "city",      # city | bbox | point | polygon | links
    "city": "",
    "bbox": "",               # "south,north,west,east"
    "point": "",              # "lat,lon"
    "polygons": "",           # GeoJSON text
    "links": "",              # Google Maps search/place links, one per line
    "zoom": 14,
    "cell_km": 4.0,
    "max_depth": 3,
    "strict_area": True,
    "workers": 3,
    "delay_ms": 250,
    "warmup": True,
    "proxies": [],
    "lang": "en",
    "region": "",
    "limit": None,
    # filters
    "min_rating": None,
    "min_reviews": None,
    "max_reviews": None,
    "website": "any",         # any | has | none
    "has_phone": False,
    "operational": False,
    "category_in": "",        # comma list, exact category names
    "category_match": "any",  # any | main
    "category_keywords": "",  # comma list, whole-word match
    # extras
    "details": False,
    "reviews": False,
    "reviews_max": 20,
    "reviews_sort": "newest", # newest | most_relevant | highest_rating | lowest_rating
    "reviews_since": "",
    "photos": False,
    "photos_max": 20,
    "detail_workers": 4,
    "contacts": False,
    "contact_workers": 16,
}

INT_KEYS = ("zoom", "max_depth", "workers", "delay_ms", "contact_workers", "detail_workers")


def _int_or_none(v):
    return int(float(v)) if v not in (None, "") else None


def normalize(params):
    p = {**DEFAULTS, **{k: v for k, v in params.items() if v not in (None, "")}}
    if isinstance(p["queries"], str):
        p["queries"] = [q.strip() for q in p["queries"].splitlines() if q.strip()]
    if isinstance(p["proxies"], str):
        p["proxies"] = [x.strip() for x in p["proxies"].splitlines() if x.strip()]
    for k in INT_KEYS:
        p[k] = int(float(p[k]))
    p["cell_km"] = float(p["cell_km"])
    for k in ("limit", "min_reviews", "max_reviews", "reviews_max", "photos_max"):
        p[k] = _int_or_none(p[k])
    p["min_rating"] = float(p["min_rating"]) if p["min_rating"] not in (None, "") else None
    mode = p["area_mode"]
    if mode != "links" and not p["queries"]:
        raise ValueError("Add at least one search query.")
    if mode == "city" and not p["city"]:
        raise ValueError("Enter a city or area name.")
    if mode == "bbox" and len(str(p["bbox"]).split(",")) != 4:
        raise ValueError("Bounding box must be south,north,west,east.")
    if mode == "point" and len(str(p["point"]).split(",")) != 2:
        raise ValueError("Point must be lat,lon.")
    if mode == "polygon":
        Area.from_geojson(p["polygons"])  # validates
    if mode == "links":
        links = [x.strip() for x in str(p["links"]).splitlines() if x.strip()]
        if not links:
            raise ValueError("Add at least one Google Maps link.")
        for link in links:
            parse_maps_link(link)
    if p["min_reviews"] is not None and p["max_reviews"] is not None and p["max_reviews"] < p["min_reviews"]:
        raise ValueError("Max reviews must be at least Min reviews.")
    return p


def _split(s):
    return [x.strip().lower() for x in str(s or "").split(",") if x.strip()]


def make_filter(p):
    cat_in = set(_split(p["category_in"]))
    keywords = [re.compile(r"\b" + re.escape(k) + r"\b", re.I) for k in _split(p["category_keywords"])]

    def cats_of(x):
        if p["category_match"] == "main":
            return [x["main_category"] or ""]
        return [c.strip() for c in (x["categories"] or "").split(",") if c.strip()]

    def keep(x):
        if p["min_rating"] and (x["rating"] or 0) < p["min_rating"]:
            return False
        if p["min_reviews"] is not None and x["reviews"] < p["min_reviews"]:
            return False
        if p["max_reviews"] is not None and x["reviews"] > p["max_reviews"]:
            return False
        if p["website"] == "has" and not x["website"]:
            return False
        if p["website"] == "none" and x["website"]:
            return False
        if p["has_phone"] and not x["phone"]:
            return False
        if p["operational"] and "permanently closed" in str(x.get("status") or "").lower():
            return False
        if cat_in or keywords:
            cats = cats_of(x)
            if cat_in and not any(c.lower() in cat_in for c in cats):
                return False
            if keywords and not any(k.search(c) for k in keywords for c in cats):
                return False
        return True

    return keep


class Job:
    """Runs a scrape and exposes live progress. Call run() in a thread."""

    def __init__(self, params):
        self.params = normalize(params)
        self.stop = threading.Event()
        self.state = {
            "status": "queued", "phase": "", "query": "", "cells_done": 0, "cells_left": 0,
            "requests": 0, "seen": 0, "kept": 0, "details_done": 0, "details_total": 0,
            "sites_done": 0, "sites_total": 0,
            "started_at": None, "finished_at": None, "error": None, "area": None,
        }
        self.places = []
        self.collector = None
        self.client = None

    def snapshot(self):
        s = dict(self.state)
        if self.client:
            s["requests"] = self.client.requests_made
        if self.collector:
            s["seen"] = self.collector.raw_seen
            s["kept"] = len(self.collector.places)
        return s

    def cancel(self):
        self.stop.set()
        if self.client:
            self.client.stop.set()

    # ---- stages -------------------------------------------------------------

    def _search(self, area):
        p, st = self.params, self.state

        def progress(done, left, kept):
            st["cells_done"], st["cells_left"] = done, left

        if p["area_mode"] == "links":
            dc = DetailsClient(self.client)
            for link in [x.strip() for x in p["links"].splitlines() if x.strip()]:
                if self.collector.full():
                    break
                kind, *rest = parse_maps_link(link)
                st["query"] = link[:80]
                if kind == "place":
                    data_id, lat, lon = rest
                    rec = dc.details(data_id, lat, lon)
                    if rec:
                        rec["details_fetched"] = True
                        self.collector.add([rec], link)
                else:
                    q, lat, lon, zoom = rest
                    run_point(self.client, self.collector, q, lat or 0.0, lon or 0.0, zoom)
            return

        for q in p["queries"]:
            if self.collector.full():
                break
            st["query"] = q
            st["cells_done"] = st["cells_left"] = 0
            if p["area_mode"] == "point":
                lat, lon = (float(x) for x in p["point"].split(","))
                run_point(self.client, self.collector, q, lat, lon, p["zoom"])
            else:
                run_grid(self.client, self.collector, q, area.bbox, p["cell_km"],
                         p["max_depth"], p["workers"], progress)

    def _extras(self):
        p, st = self.params, self.state
        dc = DetailsClient(self.client)
        todo = self.places
        st["details_total"], st["details_done"] = len(todo), 0
        lock = threading.Lock()

        def one(place):
            if self.stop.is_set():
                return
            did = place.get("data_id")
            if did:
                if p["details"] and not place.get("details_fetched"):
                    d = dc.details(did, place.get("latitude"), place.get("longitude"))
                    if d:
                        # Details win where they have a value; search fields stay otherwise.
                        for k, v in d.items():
                            if k != "query" and (v not in (None, "", [], {}) or k not in place):
                                place[k] = v
                        place["details_fetched"] = True
                if p["reviews"] and not self.stop.is_set():
                    place["reviews_list"] = dc.reviews(did, p["reviews_max"], p["reviews_sort"], p["reviews_since"] or None)
                if p["photos"] and not self.stop.is_set():
                    place["photos"] = dc.photos(did, place.get("kgmid"), p["photos_max"])
            with lock:
                st["details_done"] += 1

        with ThreadPoolExecutor(max_workers=max(1, p["detail_workers"])) as pool:
            list(pool.map(one, todo))

    def run(self):
        p, st = self.params, self.state
        st["status"] = "running"
        st["started_at"] = time.time()
        try:
            pacer = Pacer(base_ms=p["delay_ms"], jitter_ms=p["delay_ms"] * 0.6,
                          warmup_factor=3.0 if p["warmup"] else 1.0)
            self.client = SearchClient(pacer, lang=p["lang"], region=p["region"] or None, proxies=p["proxies"])
            if self.stop.is_set():
                self.client.stop.set()

            area = None
            if p["area_mode"] == "city":
                st["phase"] = "Locating area"
                area = Area(geocode(p["city"]))
            elif p["area_mode"] == "bbox":
                area = Area(tuple(float(x) for x in p["bbox"].split(",")))
            elif p["area_mode"] == "polygon":
                area = Area.from_geojson(p["polygons"])
            st["area"] = area.bbox if area else None

            self.collector = Collector(filters=make_filter(p),
                                       bbox=area if (area and p["strict_area"]) else None,
                                       limit=p["limit"], stop=self.stop)
            st["phase"] = "Searching Google Maps"
            self._search(area)
            self.places = self.collector.places

            if (p["details"] or p["reviews"] or p["photos"]) and self.places and not self.stop.is_set():
                st["phase"] = "Fetching place details"
                self._extras()

            if p["contacts"] and self.places and not self.stop.is_set():
                st["phase"] = "Scraping website contacts"

                def site_progress(i, n):
                    st["sites_done"], st["sites_total"] = i, n

                enrich(self.places, p["contact_workers"], site_progress, self.stop)
            st["status"] = "stopped" if self.stop.is_set() else "done"
        except Exception as exc:
            st["status"] = "failed"
            st["error"] = str(exc)
            if self.collector:
                self.places = self.collector.places
        finally:
            st["phase"] = ""
            st["finished_at"] = time.time()
        return self.places
