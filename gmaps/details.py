"""Per-place extras: full details, reviews and photos, all over plain HTTP.

- Details: /maps/preview/place returns the place's full data array (desc, owner,
  competitors, popular times, about, reservations, ...).
- Reviews: GetLocalBoqProxy, 20 per page with a next-page token.
- Photos:  /maps/rpc/photo/listentityphotos, paged with a token.

Field positions were mapped by inspecting the responses; Google can move them.
"""
import base64
import json
import logging
import os
import re
import statistics
import time
from datetime import datetime, timezone
from urllib.parse import quote, urlencode

from .search import _get, _strip, parse_place

log = logging.getLogger(__name__)

DETAILS_PB = (
    "!1m14!1s{data_id}!3m12!1m3!1d3000!2d{lon}!3d{lat}!2m3!1f0.0!2f0.0!3f0.0!3m2!1i1024!2i768!4f13.1"
    "!12m4!2m3!1i360!2i120!4i8!13m57!2m2!1i203!2i100!3m2!2i4!5b1!6m6!1m2!1i86!2i86!1m2!1i408!2i240"
    "!7m33!1m3!1e1!2b0!3e3!1m3!1e2!2b1!3e2!1m3!1e2!2b0!3e3!1m3!1e8!2b0!3e3!1m3!1e10!2b0!3e3!1m3!1e10!2b1!3e2"
    "!1m3!1e10!2b0!3e4!1m3!1e9!2b1!3e2!2b1!9b0!15m8!1m7!1m2!1m1!1e2!2m2!1i195!2i195!3i20"
    # A session id block; without it Google leaves out fields such as the per-star review counts.
    "!14m3!1s{ei}!7e81!15i10112"
    "!15m108!1m26!13m9!2b1!3b1!4b1!6i1!8b1!9b1!14b1!20b1!25b1!18m15!3b1!4b1!5b1!6b1!13b1!14b1!17b1!21b1"
    "!22b1!30b1!32b1!33m1!1b1!34b1!36e2!10m1!8e3!11m1!3e1!17b1!20m2!1e3!1e6!24b1!25b1!26b1!27b1!29b1"
    "!30m1!2b1!36b1!37b1!39m3!2m2!2i1!3i1!43b1!52b1!54m1!1b1!55b1!56m1!1b1!61m2!1m1!1e1!65m5!3m4!1m3!1m2"
    "!1i224!2i298!72m22!1m8!2b1!5b1!7b1!12m4!1b1!2b1!4m1!1e1!4b1!8m10!1m6!4m1!1e1!4m1!1e3!4m1!1e4"
    "!3sother_user_google_review_posts__and__hotel_and_vr_partner_review_posts!6m1!1e1!9b1!89b1!90m2!1m1"
    "!1e2!98m3!1b1!2b1!3b1!103b1!113b1!114m3!1b1!2m1!1b1!117b1!122m1!1b1!126b1!127b1!128m1!1b1!21m0!22m1"
    "!1e81!30m8!3b1!6m2!1b1!2b1!7m2!1e3!2b1!9b1!34m5!7b1!10b1!14b1!15m1!1b0!37i802"
)

PHOTOS_PB = (
    "!1e2!3m5!1s{fid}!9e0!15m2!1m1!4s{kg}!5m{n}!2m2!1i203!2i100!3m{m}!2i200{tok}!5b1"
    "!7m33!1m3!1e1!2b0!3e3!1m3!1e2!2b1!3e2!1m3!1e2!2b0!3e3!1m3!1e8!2b0!3e3!1m3!1e10!2b0!3e3"
    "!1m3!1e10!2b1!3e2!1m3!1e10!2b0!3e4!1m3!1e9!2b1!3e2!2b1!9b0!15m8!1m7!1m2!1m1!1e2!2m2!1i195!2i195!3i200!16m2!2b1!4e1"
)

REVIEW_SORT = {"most_relevant": 1, "newest": 2, "highest_rating": 3, "lowest_rating": 4}
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def _https(u):
    if not isinstance(u, str) or not u:
        return None
    u = u.split("&opi")[0]
    if u.startswith("/url?q="):
        u = u[7:]
    return u if u.startswith("http") else "https:" + u


def _iso_ms(ms):
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    except (TypeError, ValueError, OSError):
        return None


def _flatten_strings(node):
    out = []
    if isinstance(node, str):
        out.append(node)
    elif isinstance(node, list):
        for x in node:
            out.extend(_flatten_strings(x))
    return out


def _description(e):
    blocks = [b for b in (_get(e, 32) or []) if isinstance(b, list)]
    for block in reversed(blocks):
        for item in reversed(block):
            if isinstance(item, list):
                strings = _flatten_strings(item)
                if strings:
                    return "\n".join(strings)
            if isinstance(item, str):
                return item
    return _get(e, 154, 0, 0)


def _hours(e):
    rows = _get(e, 203, 0) or _get(e, 34, 1) or []
    out = []
    for r in rows:
        if not (isinstance(r, list) and r and isinstance(r[0], str)):
            continue
        slots = r[3] if len(r) > 3 and isinstance(r[3], list) else None
        times = [s[0] for s in slots if isinstance(s, list) and s and isinstance(s[0], str)] if slots \
            else [t for t in (_get(r, 1) or []) if isinstance(t, str)]
        out.append({"day": r[0], "times": [t.replace(" ", " ") for t in times]})
    out.sort(key=lambda d: DAYS.index(d["day"]) if d["day"] in DAYS else 9)
    return out


def _workday_timing(hours):
    counts = {}
    for h in hours:
        t = ", ".join(h["times"])
        if re.search(r"\d", t):
            counts[t] = counts.get(t, 0) + 1
    return max(counts, key=counts.get) if counts else None


def _closed_on(hours):
    closed = [h["day"] for h in hours if not re.search(r"\d", "".join(h["times"]))]
    return ", ".join(closed) if closed else ("Open All Days" if hours else None)


def _popular_times(e):
    rows = _get(e, 84, 0) or []
    out = {}
    for r in sorted((r for r in rows if isinstance(r, list) and r), key=lambda r: r[0] or 0):
        day_no, hours = r[0], _get(r, 1)
        if not hours or not isinstance(day_no, int) or not 1 <= day_no <= 7:
            continue
        out[DAYS[day_no - 1]] = [
            {"hour": h[0], "label": _get(h, 4), "busy_percent": _get(h, 1), "description": _get(h, 2) or "Idle"}
            for h in hours if isinstance(h, list)]
    return out


def _most_popular(popular):
    agg = {}
    for hours in popular.values():
        for h in hours:
            a = agg.setdefault(h["hour"], [0, 0, h["label"]])
            a[0] += h["busy_percent"] or 0
            a[1] += 1
    ranked = sorted(((v[0] / v[1], k, v[2]) for k, v in agg.items() if v[1]), reverse=True)
    return [{"hour": k, "label": lbl, "avg_busy_percent": round(avg, 1)} for avg, k, lbl in ranked[:3]]


def _about(e):
    out = []
    for sec in _get(e, 100, 1) or []:
        opts = []
        for o in _get(sec, 2) or []:
            flag = _get(o, 2, 1, 0, 0)
            if flag is None:
                flag = _get(o, 4, 0)
            opts.append({"name": _get(o, 1), "enabled": flag != 0})
        out.append({"section": _get(sec, 1), "options": opts})
    return out


def _competitors(e):
    out = []
    for c in _get(e, 99, 0, 0, 1) or []:
        t = _get(c, 1)
        if not t:
            continue
        coords = _get(t, 9) or []
        out.append({
            "name": _get(t, 11),
            "rating": _get(t, 4, 7),
            "reviews": _get(t, 4, 8),
            "main_category": (_get(t, 13) or [None])[0],
            "latitude": coords[-2] if len(coords) >= 2 else None,
            "longitude": coords[-1] if len(coords) >= 2 else None,
        })
    return out


def _can_claim(e):
    link = _get(e, 226, 0)
    if isinstance(link, str) and link.split("?")[0].rstrip("/").endswith("setup/create"):
        return True
    text = _get(e, 49, 1)
    return isinstance(text, str) and (text.lower().startswith("claim") or " claim" in text.lower())


def _spend(e):
    """Spend per person, from the price answers in the place's featured reviews.

    Google stopped sending one price for the whole place. Each answer looks like
    [["GUIDED_DINING_PRICE_RANGE"], question, [[[["E:INR_400_TO_600"], "\u20b9400\u2013600", ...]]], ...].
    The IDs do not change with the page language; the labels do.
    """
    answers = []  # (low, high, label, currency)
    for r in _get(e, 175, 9, 0, 0) or []:
        for item in _get(r, 0, 2, 6) or []:
            if _get(item, 0, 0) != "GUIDED_DINING_PRICE_RANGE":
                continue
            code, label = _get(item, 2, 0, 0, 0, 0), _get(item, 2, 0, 0, 1)
            nums = [int(n) for n in re.findall(r"\d+", code)] if isinstance(code, str) else []
            if not nums or not isinstance(label, str):
                continue
            cur = re.match(r"E:([A-Z]{3})_", code)
            answers.append((nums[0], nums[-1], label, cur.group(1) if cur else None))
    if not answers:
        return {"spend_per_person": None, "spend_currency": None, "spend_answers": 0, "price_range": _get(e, 4, 2)}
    low, high = min(answers), max(answers, key=lambda a: (a[1], a[0]))
    return {
        "spend_per_person": round(statistics.median((a[0] + a[1]) / 2 for a in answers)),
        "spend_currency": answers[0][3],
        "spend_answers": len(answers),
        # Lowest to highest reported, e.g. "\u20b9400\u2013600" and "\u20b9800\u20131,000" give "\u20b9400\u20131,000".
        "price_range": low[2] if low[2] == high[2]
        else low[2].split("\u2013")[0] + "\u2013" + high[2].split("\u2013")[-1],
    }


def _image_link(photo):
    return _https(_get(photo, 6, 0))


def parse_details(data):
    """Map the /maps/preview/place array into flat-ish fields."""
    e = _get(data, 6)
    if not e:
        return None
    hours = _hours(e)
    popular = _popular_times(e)
    owner_id = _get(e, 57, 2) or _get(e, 57, 8)
    owner_name = _get(e, 57, 1)
    rpr = _get(e, 175, 3) or []
    feat = _get(e, 72, 0, 1, 6, 0) or _get(e, 72, 0, 1, 6) or _get(e, 51, 0, 0, 6, 0) or _get(e, 37, 0, 0, 6, 0)
    menu_link = _get(e, 38, 0)
    return {
        **(parse_place(e) or {}),
        "description": _description(e),
        **_spend(e),
        "reviews_per_rating": {str(i + 1): (rpr[i] if i < len(rpr) else 0) or 0 for i in range(5)},
        "review_keywords": [{"keyword": _get(k, 1), "count": _get(k, 3, 4)} for k in (_get(e, 153, 0) or [])],
        "reviews_link": _https(_get(e, 4, 3, 0)),
        "phone_international": _get(e, 178, 0, 1, 1, 0),
        "plus_code": _get(e, 183, 2, 2, 0),
        "owner_name": owner_name,
        "owner_id": owner_id,
        "owner_link": f"https://www.google.com/maps/contrib/{owner_id}" if owner_id else None,
        "can_claim": _can_claim(e),
        "is_temporarily_closed": (_get(e, 160, 0) or 0) >= 1,
        "is_permanently_closed": (_get(e, 23) or 0) >= 1,
        "image_count": _get(e, 51, 1) or _get(e, 37, 1) or _get(e, 105, 0, 1, 1) or 0,
        "featured_image": _https(feat) if isinstance(feat, str) else None,
        "hours_detail": hours,
        "workday_timing": _workday_timing(hours),
        "closed_on": _closed_on(hours),
        "popular_times": popular,
        "most_popular_times": _most_popular(popular),
        "about": _about(e),
        "menu_link": _https(menu_link),
        "reservations": [{"link": _https(_get(r, 0)), "source": _get(r, 1)} for r in (_get(e, 46) or [])],
        "order_online": [{"source": _get(r, 0, 0), "link": _https(_get(r, 1, 2, 0))}
                         for r in (_get(e, 75, 0, 1, 2) or _get(e, 75, 0, 0, 2) or [])],
        "competitors": _competitors(e),
        "cid": _get(data, 25, 3, 0, 13, 0, 0, 1),
    }


def _parse_review(r):
    owner_text = _get(r, 4, 2)
    return {
        "review_id": _get(r, 5),
        "reviewer": _get(r, 3, 0),
        "reviewer_profile": _get(r, 3, 2),
        "reviewer_avatar": _get(r, 3, 1),
        "reviewer_reviews": _get(r, 3, 3) or 0,
        "reviewer_photos": _get(r, 3, 4) or 0,
        "is_local_guide": _get(r, 3, 5, 1) == 1,
        "rating": _get(r, 1),
        "text": _get(r, 27),
        "translated_text": _get(r, 37),
        "language": _get(r, 26),
        "published": _get(r, 2, 0),
        "published_date": _iso_ms(_get(r, 2, 2)),
        "owner_response": owner_text,
        "owner_response_ago": _get(r, 4, 1),
        "photos": [_get(p, 0) for p in (_get(r, 14) or []) if _get(p, 0)],
        "link": _get(r, 12),
    }


class DetailsClient:
    """Fetches details/reviews/photos through a SearchClient (shares sessions, proxies, pacer)."""

    def __init__(self, search_client):
        self.sc = search_client

    def _json(self, url):
        sc = self.sc
        for attempt in range(3):
            if not sc.pacer.wait(sc.stop):
                return None
            try:
                resp = sc._session().get(url, headers={"accept": "*/*", "Referer": "https://www.google.com/"},
                                         timeout=sc.timeout + 10)
                sc.requests_made += 1
            except Exception as exc:
                log.warning("details request error: %s", exc)
                time.sleep(2)
                continue
            if resp.status_code == 200:
                sc.pacer.ok()
                try:
                    return json.loads(_strip(resp.text))
                except ValueError:
                    return None
            if resp.status_code in (429, 503) or "/sorry/" in str(getattr(resp, "url", "")):
                pause = sc.pacer.blocked()
                log.warning("HTTP %s on details, pausing %.0fs", resp.status_code, pause)
                sc._session(fresh=True)
                continue
            return None
        return None

    def details(self, data_id, lat, lon):
        ei = base64.urlsafe_b64encode(os.urandom(16)).decode().rstrip("=")[:22]
        pb = DETAILS_PB.format(data_id=data_id, lat=lat or 0, lon=lon or 0, ei=ei)
        params = {"authuser": "0", "hl": self.sc.lang}
        if self.sc.region:
            params["gl"] = self.sc.region
        url = "https://www.google.com/maps/preview/place?" + urlencode(params) + "&pb=" + quote(pb, safe="!:")
        data = self._json(url)
        return parse_details(data) if data else None

    def reviews(self, data_id, max_reviews=20, sort="newest", since=None):
        """sort: newest | most_relevant | highest_rating | lowest_rating. since: 'YYYY-MM-DD'."""
        since_ms = None
        if since:
            try:
                since_ms = datetime.strptime(since, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1000
            except ValueError:
                pass
        out, seen, token = [], set(), None
        while True:
            req = [None, REVIEW_SORT.get(sort, 2), None, None, None, None, None, None, None, 20, None, [data_id],
                   None, None, "", None, [1, 1, None, [[3], [4], [5], [6], [7]]], None, None, token,
                   None, None, None, 0]
            payload = json.dumps([None, [None] * 9 + [req]], separators=(",", ":"))
            url = ("https://www.google.com/httpservice/web/PrivateLocalSearchUiDataService/GetLocalBoqProxy"
                   f"?sourceid=chrome&hl={self.sc.lang}" + (f"&gl={self.sc.region}" if self.sc.region else "")
                   + f"&reqpld={quote(payload)}&msc=gwsrpc&opi=89978449")
            data = self._json(url)
            block = _get(data, 1, 10)
            if not block:
                break
            for raw in _get(block, 2) or []:
                rv = _parse_review(raw)
                key = rv["review_id"] or (rv["reviewer"], rv["text"])
                if key in seen:
                    continue
                seen.add(key)
                if since_ms and sort == "newest" and (_get(raw, 2, 2) or 0) and int(_get(raw, 2, 2)) < since_ms:
                    return out
                out.append(rv)
                if max_reviews and len(out) >= max_reviews:
                    return out
            token = _get(block, 6)
            if not token:
                break
        return out

    def photos(self, data_id, kgmid, max_photos=20):
        out, token = [], None
        while True:
            tok = f"!3s{token}" if token else ""
            pb = PHOTOS_PB.format(fid=quote(data_id, safe=":"), kg=quote(kgmid or "", safe=""),
                                  n=51 if token else 50, m=3 if token else 2, tok=tok)
            params = {"authuser": "0", "hl": self.sc.lang, "gl": self.sc.region or "us"}
            data = self._json("https://www.google.com/maps/rpc/photo/listentityphotos?" + urlencode(params) + "&pb=" + pb)
            page = _get(data, 0) or []
            for p in page:
                link = _image_link(p)
                if link:
                    out.append(link)
                    if max_photos and len(out) >= max_photos:
                        return out
            token = _get(data, 5)
            if not page or not token:
                break
        return out
