"""Fast Google Maps search over the internal `tbm=map` endpoint.

One HTTP request returns up to 20 places, already parsed into a nested JSON
array. No browser is needed. Field positions were mapped by inspecting the
array; Google can change them without notice.
"""
import json
import logging
import threading
import time
from urllib.parse import urlencode

from botasaurus.request import Request

log = logging.getLogger(__name__)

PAGE_SIZE = 20
MAX_OFFSET = 400  # Google stops returning new rows past ~420 results per query.

USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36")


def build_url(query, lat, lon, zoom=15, offset=0, lang="en", region=None):
    pb = (
        f"!4m12!1m3!1d3826.902183192154!2d{lon:.4f}!3d{lat:.4f}"
        f"!2m3!1f0!2f0!3f0!3m2!1i600!2i800!4f{zoom}"
        f"!7i{PAGE_SIZE}!8i{offset}!10b1"
        "!12m22!1m3!18b1!30b1!34e1!2m3!5m1!6e2!20e3!4b0!10b1!12b1!13b1!16b1"
        "!17m1!3e1!20m3!5e2!6b1!14b1!46m1!1b0!96b1!19m4!2m3!1i360!2i120!4i8"
    )
    params = {"tbm": "map", "authuser": "0", "hl": lang}
    if region:
        params["gl"] = region
    params.update({"q": query, "pb": pb})
    return "https://maps.google.com/search?" + urlencode(params)


def _strip(body):
    t = body.strip()
    for prefix in ('/*""*/', ")]}'"):
        if t.startswith(prefix):
            t = t[len(prefix):].lstrip()
    if t.endswith('/*""*/'):
        t = t[:-6].rstrip()
    return t


def _get(node, *path):
    for key in path:
        try:
            node = node[key]
        except (IndexError, KeyError, TypeError):
            return None
        if node is None:
            return None
    return node


def parse_place(e):
    name = _get(e, 11)
    if not name:
        return None
    categories = [str(c) for c in (_get(e, 13) or [])]
    reviews = _get(e, 4, 8)
    phone = _get(e, 178, 0, 0)
    addr = _get(e, 183, 1) or []
    # e[203][0] = weekly hours rows: [day, day_no, date, [[text, ...], ...], ...]
    hours = []
    for day in _get(e, 203, 0) or []:
        if isinstance(day, list) and day and isinstance(day[0], str):
            slots = [s[0] for s in (_get(day, 3) or []) if isinstance(s, list) and s and isinstance(s[0], str)]
            hours.append(f"{day[0]}: {', '.join(slots) or 'Closed'}".replace(" ", " "))
    # e[203][1][4][0] = live status text, e.g. "Closed · Opens 7 am" or "Permanently closed"
    status = _get(e, 203, 1, 4, 0) or _get(e, 34, 4, 4)
    place_id = _get(e, 78)
    return {
        "name": name,
        "main_category": categories[0] if categories else None,
        "categories": ", ".join(categories),
        "rating": _get(e, 4, 7),
        "reviews": int(reviews) if isinstance(reviews, (int, float)) else 0,
        "website": _get(e, 7, 0),
        "phone": phone.replace(" ", "") if isinstance(phone, str) else None,
        "address": ", ".join(_get(e, 2) or []),
        "street": _get(addr, 1),
        "city": _get(addr, 3),
        "postal_code": _get(addr, 4),
        "state": _get(addr, 5),
        "country_code": _get(addr, 6),
        "latitude": _get(e, 9, 2),
        "longitude": _get(e, 9, 3),
        "status": status.replace(" ", " ") if isinstance(status, str) else status,
        "time_zone": _get(e, 30),
        "hours": " | ".join(hours),
        "place_id": place_id,
        "data_id": _get(e, 10),
        "kgmid": _get(e, 89),
        "link": f"https://www.google.com/maps/place/?q=place_id:{place_id}" if place_id else None,
    }


def parse_page(body):
    data = json.loads(_strip(body))
    rows = _get(data, 0, 1) or []
    places = []
    ad_ids = set()
    for row in rows:
        place = parse_place(_get(row, 14))
        if place:
            place["is_spending_on_ads"] = False
            places.append(place)
            continue
        # Sponsored listings carry their place array at row[5][15] instead of row[14].
        ad = parse_place(_get(row, 5, 15))
        if ad:
            ad["is_spending_on_ads"] = True
            ad_ids.add(ad["data_id"])
            places.append(ad)
    for p in places:
        if p["data_id"] in ad_ids:
            p["is_spending_on_ads"] = True
    return places


class SearchClient:
    """Thread-safe client. Each thread keeps its own botasaurus TLS session."""

    def __init__(self, pacer, lang="en", region=None, proxies=None, timeout=15):
        self.pacer = pacer
        self.lang = lang
        self.region = region
        self.proxies = proxies or []
        self.timeout = timeout
        self._local = threading.local()
        self._proxy_i = 0
        self._proxy_lock = threading.Lock()
        self.requests_made = 0
        self.stop = threading.Event()

    def _session(self, fresh=False):
        if fresh or getattr(self._local, "req", None) is None:
            proxy = None
            if self.proxies:
                with self._proxy_lock:
                    proxy = self.proxies[self._proxy_i % len(self.proxies)]
                    self._proxy_i += 1
            self._local.req = Request(proxy=proxy, user_agent=USER_AGENT)
        return self._local.req

    def fetch_page(self, query, lat, lon, zoom, offset, attempts=3):
        """Return a list of places, or None if every attempt failed."""
        url = build_url(query, lat, lon, zoom, offset, self.lang, self.region)
        headers = {"accept": "*/*", "Referer": "https://www.google.com/"}
        tries = 0
        blocks = 0
        while tries < attempts:
            tries += 1
            if not self.pacer.wait(self.stop):
                return None
            try:
                resp = self._session().get(url, headers=headers, timeout=self.timeout)
                self.requests_made += 1
            except Exception as exc:  # network error
                log.warning("request error (%s/%s) %s: %s", tries, attempts, query, exc)
                time.sleep(2)
                continue
            if resp.status_code == 200:
                self.pacer.ok()
                try:
                    return parse_page(resp.text)
                except (ValueError, TypeError) as exc:
                    log.warning("unparseable response for %s: %s", query, exc)
                    return None
            if resp.status_code in (429, 503):
                pause = self.pacer.blocked()
                log.warning("HTTP %s, pausing all workers %.0fs", resp.status_code, pause)
                self._session(fresh=True)
                blocks += 1
                if blocks <= 6:
                    tries -= 1  # blocks do not use up normal attempts
                continue
            log.warning("HTTP %s for %s", resp.status_code, query)
            time.sleep(2)
        return None

    def search_all(self, query, lat, lon, zoom, max_offset=MAX_OFFSET, on_page=None):
        """Page through one query at one point.

        Returns (places, saturated). saturated=True means results ran to max_offset
        while still adding new places, so the area holds more than one query returns.

        on_page(page) may return how many new useful places the page added. Two
        pages in a row adding none stops paging: Google has drifted out of the area
        or is repeating results.
        """
        out = []
        offset = 0
        dry = 0
        while offset <= max_offset:
            page = self.fetch_page(query, lat, lon, zoom, offset)
            if page is None:
                break
            out.extend(page)
            added = on_page(page) if on_page else None
            if len(page) < PAGE_SIZE:
                return out, False
            if added == 0:
                dry += 1
                if dry >= 2:
                    return out, False
            else:
                dry = 0
            offset += PAGE_SIZE
        return out, offset > max_offset
