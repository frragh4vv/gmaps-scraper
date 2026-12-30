"""Website contacts enrichment: emails and social links from each business website.

Fetches the homepage plus a few same-site contact/about pages, then pulls
emails and social profile links out of the HTML.
"""
import logging
import re
import socket
from concurrent.futures import ThreadPoolExecutor
from html import unescape
from urllib.parse import urljoin, urlparse

from botasaurus.request import Request

from .search import USER_AGENT

log = logging.getLogger(__name__)

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,24}")
HREF_RE = re.compile(r"""href\s*=\s*["']([^"'#>]+)""", re.I)
BAD_EMAIL_TAIL = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".css", ".js")
BAD_EMAIL_PART = ("example.", "sentry", "wixpress", "@2x", "domain.com", "yourname", "email.com")
CONTACT_HINTS = ("contact", "about", "impressum", "team", "kontakt", "reach-us", "get-in-touch")

SOCIAL = {
    "facebook": r"facebook\.com/(?!sharer|share|plugins|dialog|tr\b)[^\s\"'?<>]+",
    "instagram": r"instagram\.com/(?!p/|explore)[^\s\"'?<>]+",
    "linkedin": r"linkedin\.com/(?:company|in)/[^\s\"'?<>]+",
    "twitter": r"(?:twitter|x)\.com/(?!intent|share|home)[A-Za-z0-9_]{2,}",
    "youtube": r"youtube\.com/(?:@|c/|channel/|user/)[^\s\"'?<>]+",
    "tiktok": r"tiktok\.com/@[^\s\"'?<>]+",
    "pinterest": r"pinterest\.[a-z.]+/(?!pin/)[^\s\"'?<>]+",
    "whatsapp": r"(?:wa\.me|api\.whatsapp\.com/send)[^\s\"'<>]*",
    "telegram": r"t\.me/[^\s\"'?<>]+",
    "yelp": r"yelp\.[a-z.]+/biz/[^\s\"'?<>]+",
}
SOCIAL_RE = {k: re.compile(r"https?://(?:[a-z0-9-]+\.)?" + v, re.I) for k, v in SOCIAL.items()}


def _emails(html):
    found = []
    for m in EMAIL_RE.findall(unescape(html)):
        e = m.strip(".").lower()
        if e.endswith(BAD_EMAIL_TAIL) or any(b in e for b in BAD_EMAIL_PART):
            continue
        if e not in found:
            found.append(e)
    return found


def _resolves(url):
    # botasaurus_requests retries "no such host" forever, so check DNS first.
    host = urlparse(url).hostname
    try:
        socket.getaddrinfo(host, 443)
        return True
    except (socket.gaierror, UnicodeError, TypeError):
        return False


def _fetch(req, url, timeout):
    if not _resolves(url):
        return None
    try:
        r = req.get(url, timeout=timeout)
        if r.status_code == 200 and "html" in r.headers.get("content-type", "html"):
            return r.text
    except Exception as exc:
        log.debug("contact fetch failed %s: %s", url, exc)
    return None


def scrape_site(website, max_pages=4, timeout=15):
    out = {"emails": "", **{k: "" for k in SOCIAL}}
    if not website:
        return out
    if not website.startswith("http"):
        website = "https://" + website
    req = Request(user_agent=USER_AGENT)
    host = urlparse(website).netloc.removeprefix("www.")
    home = _fetch(req, website, timeout)
    if home is None:
        return out
    pages = [home]
    links = []
    for href in HREF_RE.findall(home):
        url = urljoin(website, href)
        if urlparse(url).netloc.removeprefix("www.") != host:
            continue
        if any(h in url.lower() for h in CONTACT_HINTS) and url not in links:
            links.append(url)
    for url in links[: max_pages - 1]:
        html = _fetch(req, url, timeout)
        if html:
            pages.append(html)

    emails, socials = [], {k: [] for k in SOCIAL}
    for html in pages:
        for e in _emails(html):
            if e not in emails:
                emails.append(e)
        for k, rx in SOCIAL_RE.items():
            for m in rx.findall(html):
                m = m.rstrip("/\\")
                if m not in socials[k]:
                    socials[k].append(m)
    # Put same-domain emails first; they are usually the real business address.
    emails.sort(key=lambda e: 0 if e.split("@")[1].endswith(host) else 1)
    out["emails"] = ", ".join(emails)
    for k, v in socials.items():
        out[k] = v[0] if v else ""
    return out


def enrich(places, workers=16, progress=None, stop=None):
    sites = {p["website"] for p in places if p.get("website")}
    results = {}

    def job(site):
        if stop is not None and stop.is_set():
            return site, scrape_site(None)
        return site, scrape_site(site)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for i, (site, data) in enumerate(pool.map(job, sites), 1):
            results[site] = data
            if progress:
                progress(i, len(sites))
    empty = scrape_site(None)
    for p in places:
        p.update(results.get(p.get("website"), empty))
    return places
