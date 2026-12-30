"""Turns "query in area" into many point searches and merges the results.

One query returns at most ~420 places, so a large area is split into a grid of
cells. A cell that hits that cap is split into 4 smaller cells, so dense areas
get more detail and empty areas stay cheap.
"""
import json
import logging
import math
import re
import threading
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

from botasaurus.request import Request

log = logging.getLogger(__name__)

KM_PER_DEG_LAT = 110.574


def geocode(place):
    """Return (south, north, west, east) for a place name via OpenStreetMap Nominatim."""
    req = Request(user_agent="gmaps-scraper/1.0 (personal research tool)")
    resp = req.get("https://nominatim.openstreetmap.org/search",
                   params={"q": place, "format": "json", "limit": 1}, timeout=20)
    resp.raise_for_status()
    hits = resp.json()
    if not hits:
        raise ValueError(f"Could not geocode {place!r}")
    s, n, w, e = (float(x) for x in hits[0]["boundingbox"])
    return s, n, w, e


def zoom_for(cell_km, lat):
    """Pick the map zoom whose 800 px viewport is about one cell wide."""
    m_per_px_needed = cell_km * 1000 / 800
    z = math.log2(156543.03 * math.cos(math.radians(lat)) / m_per_px_needed)
    return max(10, min(18, round(z)))


def grid(bbox, cell_km):
    s, n, w, e = bbox
    mid = (s + n) / 2
    dlat = cell_km / KM_PER_DEG_LAT
    dlon = cell_km / (111.320 * max(0.01, math.cos(math.radians(mid))))
    cells = []
    lat = s + dlat / 2
    while lat < n + dlat / 2:
        lon = w + dlon / 2
        while lon < e + dlon / 2:
            cells.append((lat, lon))
            lon += dlon
        lat += dlat
    return cells, dlat, dlon


class Area:
    """A bounding box, optionally narrowed to GeoJSON polygons."""

    def __init__(self, bbox, rings=None):
        self.bbox = bbox
        self.rings = rings or []  # list of [(lon, lat), ...]

    @classmethod
    def from_geojson(cls, gj):
        if isinstance(gj, str):
            gj = json.loads(gj)
        geoms = []
        if gj.get("type") == "FeatureCollection":
            geoms = [f.get("geometry") for f in gj.get("features", [])]
        elif gj.get("type") == "Feature":
            geoms = [gj.get("geometry")]
        else:
            geoms = [gj]
        rings = []
        for g in geoms:
            if not g:
                continue
            if g["type"] == "Polygon":
                rings.append(g["coordinates"][0])
            elif g["type"] == "MultiPolygon":
                rings.extend(poly[0] for poly in g["coordinates"])
        if not rings:
            raise ValueError("GeoJSON has no Polygon or MultiPolygon geometry.")
        lons = [pt[0] for r in rings for pt in r]
        lats = [pt[1] for r in rings for pt in r]
        return cls((min(lats), max(lats), min(lons), max(lons)), rings)

    def contains(self, lat, lon):
        if lat is None or lon is None:
            return True
        s, n, w, e = self.bbox
        if not (s <= lat <= n and w <= lon <= e):
            return False
        if not self.rings:
            return True
        return any(_in_ring(lon, lat, r) for r in self.rings)


def _in_ring(x, y, ring):
    inside = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-12) + xi:
            inside = not inside
        j = i
    return inside


def parse_maps_link(url):
    """Return ('search', query, lat, lon, zoom) or ('place', data_id, lat, lon) for a Google Maps link."""
    from urllib.parse import unquote_plus, urlparse, parse_qs
    u = urlparse(url.strip())
    path = unquote_plus(u.path)
    at = re.search(r"@(-?\d+\.\d+),(-?\d+\.\d+)(?:,(\d+(?:\.\d+)?)z)?", path)
    lat, lon = (float(at.group(1)), float(at.group(2))) if at else (None, None)
    zoom = int(float(at.group(3))) if at and at.group(3) else 14
    did = re.search(r"!1s(0x[0-9a-f]+:0x[0-9a-f]+)", url)
    if "/maps/place/" in path and did:
        return ("place", did.group(1), lat, lon)
    if "/maps/search/" in path:
        q = path.split("/maps/search/", 1)[1].split("/@")[0].split("/")[0]
        return ("search", q.strip(), lat, lon, zoom)
    q = parse_qs(u.query).get("q") or parse_qs(u.query).get("query")
    if q:
        return ("search", q[0], lat, lon, zoom)
    raise ValueError(f"Not a Google Maps search or place link: {url}")


def _key(p):
    return p.get("kgmid") or p.get("place_id") or f"{p['name']}|{p['address']}"


class Collector:
    """Thread-safe dedupe + filter + area check."""

    def __init__(self, filters=None, bbox=None, limit=None, stop=None):
        self.stop = stop
        self.filters = filters
        # bbox may be a (s, n, w, e) tuple or an Area (box + optional polygons).
        self.area = bbox if (bbox is None or isinstance(bbox, Area)) else Area(bbox)
        self.limit = limit
        self.seen = set()
        self.places = []
        self.raw_seen = 0
        self.lock = threading.Lock()

    def full(self):
        if self.stop is not None and self.stop.is_set():
            return True
        return self.limit is not None and len(self.places) >= self.limit

    def add(self, places, query):
        """Returns how many new in-area places the page held, before filters.

        Filters are left out of this count so a strict filter doesn't stop paging early.
        """
        new_in_area = 0
        with self.lock:
            for p in places:
                k = _key(p)
                if k in self.seen:
                    continue
                self.seen.add(k)
                self.raw_seen += 1
                if self.area and not self.area.contains(p.get("latitude"), p.get("longitude")):
                    continue
                new_in_area += 1
                if self.filters and not self.filters(p):
                    continue
                if self.full():
                    break
                p["query"] = query
                self.places.append(p)
        return new_in_area



def run_point(client, collector, query, lat, lon, zoom):
    places, _ = client.search_all(query, lat, lon, zoom,
                                  on_page=lambda pg: collector.add(pg, query))
    return places


def run_grid(client, collector, query, bbox, cell_km=4.0, max_depth=3, workers=3,
             progress=None):
    """Adaptive grid search. Returns the number of cells searched."""
    cells, _, _ = grid(bbox, cell_km)
    tasks = [(lat, lon, cell_km, 0) for lat, lon in cells]
    log.info("%s: %d starting cells of %.1f km", query, len(tasks), cell_km)
    done = 0

    def work(lat, lon, size, depth):
        z = zoom_for(size, lat)
        _, saturated = client.search_all(query, lat, lon, z,
                                         on_page=lambda pg: collector.add(pg, query))
        return lat, lon, size, depth, saturated

    with ThreadPoolExecutor(max_workers=workers) as pool:
        pending = set()
        while tasks or pending:
            while tasks and len(pending) < workers * 2 and not collector.full():
                pending.add(pool.submit(work, *tasks.pop()))
            if not pending:
                break
            finished, pending = wait(pending, return_when=FIRST_COMPLETED)
            for f in finished:
                lat, lon, size, depth, saturated = f.result()
                done += 1
                if progress:
                    progress(done, len(tasks) + len(pending), len(collector.places))
                if saturated and depth < max_depth and not collector.full():
                    half = size / 2
                    dlat = half / KM_PER_DEG_LAT / 2
                    dlon = half / (111.320 * max(0.01, math.cos(math.radians(lat)))) / 2
                    for a in (-1, 1):
                        for b in (-1, 1):
                            tasks.append((lat + a * dlat, lon + b * dlon, half, depth + 1))
            if collector.full():
                for f in pending:
                    f.cancel()
                tasks.clear()
    return done
