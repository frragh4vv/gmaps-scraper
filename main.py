"""Google Maps scraper CLI.

Examples:
  python main.py "coffee" --city "Manhattan, New York"
  python main.py "dentist" "orthodontist" --city "Austin, TX" --min-reviews 20 --contacts
  python main.py "plumber" --point 40.7580,-73.9855 --zoom 14
  python main.py "gym" --bbox 28.40,28.88,76.84,77.35 --cell-km 3
"""
import argparse
import csv
import json
import logging
import os
import re
import sys
import time

from gmaps.contacts import enrich
from gmaps.limiter import Pacer
from gmaps.planner import Collector, geocode, run_grid, run_point
from gmaps.search import SearchClient


def build_filters(a):
    cats = [c.strip().lower() for c in a.category.split(",")] if a.category else None

    def keep(p):
        if a.min_rating and (p["rating"] or 0) < a.min_rating:
            return False
        if a.min_reviews and p["reviews"] < a.min_reviews:
            return False
        if a.has_website and not p["website"]:
            return False
        if a.has_phone and not p["phone"]:
            return False
        if a.operational and p["status"] and "permanently closed" in str(p["status"]).lower():
            return False
        if cats and not any(c in p["categories"].lower() for c in cats):
            return False
        return True

    return keep


def write(places, out_base):
    os.makedirs(os.path.dirname(out_base) or ".", exist_ok=True)
    with open(out_base + ".json", "w", encoding="utf-8") as f:
        json.dump(places, f, ensure_ascii=False, indent=2)
    if places:
        fields = list(dict.fromkeys(k for p in places for k in p))
        with open(out_base + ".csv", "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=fields)
            w.writeheader()
            w.writerows(places)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("queries", nargs="+", help="search terms, e.g. 'coffee shop'")
    area = ap.add_mutually_exclusive_group(required=True)
    area.add_argument("--city", help="place name to geocode into a bounding box")
    area.add_argument("--bbox", help="south,north,west,east")
    area.add_argument("--point", help="lat,lon: one point search, no grid")
    ap.add_argument("--zoom", type=int, default=14, help="zoom for --point (default 14)")
    ap.add_argument("--cell-km", type=float, default=4.0, help="starting grid cell size (default 4)")
    ap.add_argument("--max-depth", type=int, default=3, help="max times a dense cell is split (default 3)")
    ap.add_argument("--no-strict-area", action="store_true", help="keep results outside the area")
    ap.add_argument("--workers", type=int, default=3, help="parallel search workers (default 3)")
    ap.add_argument("--delay-ms", type=int, default=250, help="base gap between requests (default 250)")
    ap.add_argument("--no-warmup", action="store_true", help="skip the 3x slow start")
    ap.add_argument("--proxies", help="file with one proxy URL per line, rotated per worker")
    ap.add_argument("--lang", default="en")
    ap.add_argument("--region", help="2-letter country code, e.g. us, in")
    ap.add_argument("--limit", type=int, help="stop after N kept places (default: no limit)")
    ap.add_argument("--min-rating", type=float)
    ap.add_argument("--min-reviews", type=int)
    ap.add_argument("--has-website", action="store_true")
    ap.add_argument("--has-phone", action="store_true")
    ap.add_argument("--operational", action="store_true", help="drop closed places")
    ap.add_argument("--category", help="comma list; keep places whose categories contain any")
    ap.add_argument("--contacts", action="store_true", help="scrape emails + socials from websites")
    ap.add_argument("--contact-workers", type=int, default=16)
    ap.add_argument("--out", help="output path without extension (default output/<query>)")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()

    logging.basicConfig(level=logging.INFO if a.verbose else logging.WARNING,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")

    proxies = None
    if a.proxies:
        with open(a.proxies, encoding="utf-8") as f:
            proxies = [ln.strip() for ln in f if ln.strip() and not ln.startswith("#")]

    pacer = Pacer(base_ms=a.delay_ms, jitter_ms=a.delay_ms * 0.6,
                  warmup_factor=1.0 if a.no_warmup else 3.0)
    client = SearchClient(pacer, lang=a.lang, region=a.region, proxies=proxies)

    bbox = None
    if a.city:
        bbox = geocode(a.city)
        print(f"Area {a.city}: lat {bbox[0]:.4f}..{bbox[1]:.4f}, lon {bbox[2]:.4f}..{bbox[3]:.4f}")
    elif a.bbox:
        bbox = tuple(float(x) for x in a.bbox.split(","))

    collector = Collector(filters=build_filters(a),
                          bbox=None if (a.no_strict_area or not bbox) else bbox,
                          limit=a.limit)
    t0 = time.time()

    def progress(done, left, kept):
        rate = client.requests_made / max(1e-6, time.time() - t0)
        sys.stdout.write(f"\r  cells {done} done, {left} queued | kept {kept} | "
                         f"{client.requests_made} requests ({rate:.1f}/s)   ")
        sys.stdout.flush()

    try:
        for q in a.queries:
            print(f"Searching: {q}")
            if a.point:
                lat, lon = (float(x) for x in a.point.split(","))
                run_point(client, collector, q, lat, lon, a.zoom)
            else:
                run_grid(client, collector, q, bbox, a.cell_km, a.max_depth, a.workers, progress)
                print()
            if collector.full():
                break
    except KeyboardInterrupt:
        print("\nStopped. Saving what was collected.")

    places = collector.places
    print(f"Found {collector.raw_seen} unique places, kept {len(places)} "
          f"in {time.time() - t0:.0f}s with {client.requests_made} requests.")

    if a.contacts and places:
        print("Scraping website contacts...")
        enrich(places, a.contact_workers,
               lambda i, n: (sys.stdout.write(f"\r  sites {i}/{n}   "), sys.stdout.flush()))
        print()

    slug = re.sub(r"[^a-z0-9]+", "-", "-".join(a.queries).lower()).strip("-")[:60] or "results"
    out = a.out or os.path.join("output", slug)
    write(places, out)
    print(f"Saved {out}.csv and {out}.json")


if __name__ == "__main__":
    main()
