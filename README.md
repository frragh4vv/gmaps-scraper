# gmaps-scraper

A fast Google Maps lead scraper written in Python on top of [Botasaurus](https://github.com/omkarcloud/botasaurus).
It doesn't drive a browser. Each search is one HTTP request to the internal `maps.google.com/search?tbm=map` endpoint, which returns up to 20 places already parsed.

## Setup

```bash
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
```

## Web UI

```bash
.venv\Scripts\python ui.py
```

This opens http://127.0.0.1:8765. The UI only listens on localhost.
- **Simple form:** what to look for, a city or area, and who to keep (everyone, good established businesses, or no website yet). A summary line states exactly what will be kept. **Help** explains every term.
- **More options:** everything below that is not on the simple form. The area can also be set in other ways:
  - **City:** looked up on OpenStreetMap, then covered with an adaptive grid.
  - **Box:** a south,north,west,east bounding box.
  - **Point:** one lat,lon at a chosen zoom.
  - **Polygon:** GeoJSON drawn at geojson.io. Only places inside the shapes are kept.
  - **Links:** Google Maps search links or place links.
- **Filters for faster runs:** quick picks, min and max reviews, min rating, website (any, has, none), has phone, exclude permanently closed, exact category, whole-word category keyword, and main-category-only matching.
- **Extra data per place:**
  - **Full details:** spend per person, description, owner, claimable, rating breakdown, review keywords, amenities, reservations, order online, menu, plus code, closed flags, photo count, featured image.
  - **Reviews:** max per place, sort order, and an "only newer than" date.
  - **Photos:** max per place.
- **Website contacts:** emails and social links from each business website.
- **Tasks:** progress updates live. Results show while the search runs. You can stop or delete a task.
- **Results:**
  - **Check ads:** links to the Google Ads Transparency Center (by website) and the Meta Ad Library (by name).
  - **Views:** Overview, Contacts, Details, Location, Hours, Featured reviews, Detailed reviews (one row per review), Photos, All fields.
  - **Finding rows:** a free-text search, a filter panel, and sort presets, including the original app's "Tech savvy, high earners" order.
  - **Downloads:** CSV, Excel (a Places sheet, plus a Reviews sheet when reviews were fetched), JSON, or Reviews CSV. Each download contains exactly the rows currently filtered and sorted.
- **Saving:** tasks are saved in `output/tasks/` and survive restarts. Only one task runs at a time; any others wait in a queue.

It uses only the Python standard library. No Node is needed.

## Command line

```bash
# Whole city, adaptive grid
.venv\Scripts\python main.py "coffee shop" --city "Manhattan, New York"

# Several queries, filters, and website contacts
.venv\Scripts\python main.py "dentist" "orthodontist" --city "Austin, TX" --min-reviews 20 --has-website --contacts

# One point (fastest, about 150-400 places)
.venv\Scripts\python main.py "plumber" --point 40.7580,-73.9855 --zoom 14

# Explicit bounding box: south,north,west,east
.venv\Scripts\python main.py "gym" --bbox 28.40,28.88,76.84,77.35 --cell-km 3
```

Results go to `output/<query>.csv` and `output/<query>.json`. Press Ctrl+C to stop early and save what has been collected.

## How it works

| Piece | File | What it does |
|---|---|---|
| Search request | `gmaps/search.py` | Builds the `pb` parameter (lat, lon, zoom, page offset), sends it through a botasaurus TLS session, and parses the `)]}'`-prefixed JSON array. |
| Pacing | `gmaps/limiter.py` | One schedule shared by all workers: a 250-400 ms gap, 3x slower for the first 8 minutes. HTTP 429/503 pauses everyone (10 s, then 61 s doubling, max 10 min) and gets a fresh session. |
| Area planning | `gmaps/planner.py` | Geocodes the city with OpenStreetMap Nominatim and covers it with a grid. A cell whose results hit the ~420-per-query cap is split into 4 smaller cells, up to 3 times. Paging stops after 2 pages that add nothing new inside the area. |
| Dedupe and filters | `gmaps/planner.py` | Deduplicates by kgmid or place_id. Rating, review, website, phone, open-status and category filters cost nothing, because the list response already holds those fields. |
| Website contacts | `gmaps/contacts.py` | Fetches each website's homepage plus up to 3 contact/about pages. Pulls out emails (same-domain addresses first) and Facebook, Instagram, LinkedIn, X, YouTube, TikTok, Pinterest, WhatsApp, Telegram and Yelp links. |

## Fields

name, main_category, categories, rating, reviews, website, phone, address, street, city, postal_code, state, country_code, latitude, longitude, status, time_zone, hours, place_id, data_id, kgmid, link, is_spending_on_ads, query.
With **Full details**: description, spend_per_person (median of the spend reported in the place's featured reviews, usually 5 or fewer), spend_currency, spend_answers (how many reported it), price_range (lowest to highest reported), reviews_per_rating, review_keywords, reviews_link, phone_international, plus_code, owner_name, owner_id, owner_link, can_claim, is_temporarily_closed, is_permanently_closed, image_count, featured_image, workday_timing, closed_on, about, menu_link, reservations, order_online, cid. The fields popular_times, most_popular_times and competitors are parsed too, but Google currently leaves them out for sessions that aren't logged in.
With **Reviews**: reviews_list. Each review has reviewer, rating, text, published date, owner response, the reviewer's review and photo counts, local-guide status, language, photos and link.
With **Photos**: photos, a list of image URLs.
With `--contacts` it also adds: emails, facebook, instagram, linkedin, twitter, youtube, tiktok, pinterest, whatsapp, telegram, yelp.

`is_spending_on_ads` is not reliable: Google currently sends no sponsored rows to this endpoint (checked 2026-12-26), so it is always false. Use the Check ads links instead.

## Tuning

- `--workers` (default 3): overlaps network wait time. The request rate is still set by the pacer.
- `--delay-ms` (default 250) and `--no-warmup`: go faster, with a higher chance of being blocked.
- `--proxies proxies.txt`: rotates proxies across workers. Use this for big runs.
- `--cell-km`: smaller cells search more thoroughly but send more requests. Use 1-2 km for dense downtowns and 5-10 km for suburbs.

## Caveats

- Google can change the `pb` format and the field positions at any time. If fields come back empty, re-map the indices in `parse_place`.
- Scraping Google Maps goes against Google's Terms of Service. Heavy use from one IP leads to rate limits or blocks.
- Use the collected contact data in line with anti-spam and privacy law (CAN-SPAM, GDPR and similar).
