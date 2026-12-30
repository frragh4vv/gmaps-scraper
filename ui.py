"""Local web UI for the scraper.

Run:  .venv\\Scripts\\python ui.py      then open http://127.0.0.1:8765
Only listens on localhost. Tasks and results are saved under output/tasks/.
"""
import csv
import io
import json
import os
import sys
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from gmaps.runner import Job

HOST, PORT = "127.0.0.1", int(os.environ.get("PORT", 8765))
ROOT = os.path.dirname(os.path.abspath(__file__))
TASK_DIR = os.path.join(ROOT, "output", "tasks")
INDEX = os.path.join(ROOT, "web", "index.html")
os.makedirs(TASK_DIR, exist_ok=True)

TASKS = {}          # id -> {"id", "name", "created_at", "params", "job"|None, "state", "places"}
LOCK = threading.Lock()
RUN_SLOT = threading.Semaphore(1)  # one job at a time, so jobs don't share Google's rate budget


def _path(tid):
    return os.path.join(TASK_DIR, f"{tid}.json")


def save(t):
    data = {k: t[k] for k in ("id", "name", "created_at", "params")}
    data["state"] = t["job"].snapshot() if t.get("job") else t["state"]
    data["places"] = t["job"].places if t.get("job") else t["places"]
    tmp = _path(t["id"]) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, _path(t["id"]))


def load_all():
    for name in os.listdir(TASK_DIR):
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(TASK_DIR, name), encoding="utf-8") as f:
                d = json.load(f)
        except (OSError, ValueError):
            continue
        if d["state"].get("status") in ("queued", "running"):
            d["state"]["status"] = "stopped"  # the app was closed mid-run
        d["job"] = None
        TASKS[d["id"]] = d


def state_of(t):
    return t["job"].snapshot() if t.get("job") else t["state"]


def places_of(t):
    job = t.get("job")
    if job:
        return job.places or (job.collector.places if job.collector else [])
    return t["places"]


def summary(t):
    return {"id": t["id"], "name": t["name"], "created_at": t["created_at"], "state": state_of(t)}


def start_task(params):
    job = Job(params)  # validates
    p = job.params
    mode = p["area_mode"]
    if mode == "links":
        n = len([x for x in p["links"].splitlines() if x.strip()])
        name = f"{n} Google Maps link{'s' if n != 1 else ''}"
    else:
        area = {"city": p["city"], "bbox": p["bbox"], "point": p["point"], "polygon": "custom polygon"}[mode]
        name = f"{', '.join(p['queries'])[:60]} · {area}"
    tid = uuid.uuid4().hex[:10]
    t = {"id": tid, "name": name, "created_at": time.time(),
         "params": p, "job": job, "state": job.snapshot(), "places": []}
    with LOCK:
        TASKS[tid] = t
    save(t)

    def worker():
        with RUN_SLOT:
            if not job.stop.is_set():
                saver_stop = threading.Event()

                def autosave():
                    while not saver_stop.wait(5):
                        save(t)

                threading.Thread(target=autosave, daemon=True).start()
                job.run()
                saver_stop.set()
            else:
                job.state["status"] = "stopped"
        t["state"], t["places"] = job.snapshot(), job.places
        save(t)
        t["job"] = None

    threading.Thread(target=worker, daemon=True).start()
    return t


FLAT_SKIP = {"reviews_list", "hours_detail", "popular_times", "details_fetched"}


def _cell(v):
    if isinstance(v, list) and all(isinstance(x, str) for x in v):
        return ", ".join(v)
    if isinstance(v, (list, dict)):
        if not v:
            return ""
        return json.dumps(v, ensure_ascii=False)
    return v


def flatten(rows):
    out = []
    for r in rows:
        out.append({k: _cell(v) for k, v in r.items() if k not in FLAT_SKIP})
    return out


def review_rows(rows):
    """One row per review, with the place it belongs to."""
    out = []
    for p in rows:
        for rv in p.get("reviews_list") or []:
            out.append({"place_name": p.get("name"), "place_id": p.get("place_id"),
                        **{k: _cell(v) for k, v in rv.items()}})
    return out


def row_key(r):
    return str(r.get("place_id") or r.get("data_id") or r.get("name"))


def to_csv(rows):
    buf = io.StringIO()
    if rows:
        fields = list(dict.fromkeys(k for r in rows for k in r))
        w = csv.DictWriter(buf, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)
    return "﻿" + buf.getvalue()


def to_xlsx(sheets):
    """sheets: {name: rows}. Returns xlsx bytes."""
    from openpyxl import Workbook
    from openpyxl.styles import Font
    wb = Workbook()
    wb.remove(wb.active)
    for name, rows in sheets.items():
        ws = wb.create_sheet(name[:31])
        fields = list(dict.fromkeys(k for r in rows for k in r))
        ws.append(fields)
        for c in ws[1]:
            c.font = Font(bold=True)
        for r in rows:
            ws.append([("" if r.get(f) is None else str(r.get(f))[:32000]) if isinstance(r.get(f), str) or r.get(f) is None
                       else r.get(f) for f in fields])
        ws.freeze_panes = "A2"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json", extra=None):
        if not isinstance(body, (bytes, str)):
            body = json.dumps(body, ensure_ascii=False)
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if "text" in ctype or "json" in ctype else ""))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _task(self, tid):
        t = TASKS.get(tid)
        if not t:
            self._send(404, {"error": "Task not found"})
        return t

    def do_GET(self):
        u = urlparse(self.path)
        parts = [p for p in u.path.split("/") if p]
        if u.path == "/":
            with open(INDEX, "rb") as f:
                return self._send(200, f.read(), "text/html")
        if parts == ["api", "tasks"]:
            items = sorted(TASKS.values(), key=lambda t: -t["created_at"])
            return self._send(200, [summary(t) for t in items])
        if len(parts) == 3 and parts[:2] == ["api", "tasks"]:
            t = self._task(parts[2])
            if t:
                return self._send(200, {**summary(t), "params": t["params"], "places": places_of(t)})
            return
        if len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[3] == "download":
            t = self._task(parts[2])
            if not t:
                return
            q = parse_qs(u.query)
            return self._download(t, q.get("format", ["csv"])[0], None)
        self._send(404, {"error": "Not found"})

    def _download(self, t, fmt, ids):
        rows = places_of(t)
        if ids:  # subset chosen in the UI after its filters/sort, in that order
            order = {k: i for i, k in enumerate(ids)}
            rows = sorted((r for r in rows if row_key(r) in order), key=lambda r: order[row_key(r)])
        slug = "".join(c if c.isalnum() else "-" for c in t["name"].lower())[:50].strip("-")
        disp = lambda name: {"Content-Disposition": f'attachment; filename="{name}"'}
        if fmt == "json":
            return self._send(200, json.dumps(rows, ensure_ascii=False, indent=2), "application/json", disp(slug + ".json"))
        if fmt == "xlsx":
            sheets = {"Places": flatten(rows)}
            if any(r.get("reviews_list") for r in rows):
                sheets["Reviews"] = review_rows(rows)
            return self._send(200, to_xlsx(sheets),
                              "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", disp(slug + ".xlsx"))
        if fmt == "reviews_csv":
            return self._send(200, to_csv(review_rows(rows)), "text/csv", disp(slug + "-reviews.csv"))
        return self._send(200, to_csv(flatten(rows)), "text/csv", disp(slug + ".csv"))

    def do_POST(self):
        parts = [p for p in urlparse(self.path).path.split("/") if p]
        n = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return self._send(400, {"error": "Invalid JSON"})
        if parts == ["api", "tasks"]:
            try:
                t = start_task(body)
            except (ValueError, TypeError) as exc:
                return self._send(400, {"error": str(exc)})
            return self._send(201, summary(t))
        if len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[3] == "download":
            t = self._task(parts[2])
            if t:
                return self._download(t, body.get("format", "csv"), body.get("ids") or None)
            return
        if len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[3] == "stop":
            t = self._task(parts[2])
            if t:
                if t.get("job"):
                    t["job"].cancel()
                return self._send(200, summary(t))
            return
        self._send(404, {"error": "Not found"})

    def do_DELETE(self):
        parts = [p for p in urlparse(self.path).path.split("/") if p]
        if len(parts) == 3 and parts[:2] == ["api", "tasks"]:
            t = self._task(parts[2])
            if not t:
                return
            if t.get("job"):
                return self._send(409, {"error": "Stop the task before deleting it."})
            with LOCK:
                TASKS.pop(t["id"], None)
            try:
                os.remove(_path(t["id"]))
            except OSError:
                pass
            return self._send(200, {"ok": True})
        self._send(404, {"error": "Not found"})


def main():
    load_all()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    url = f"http://{HOST}:{PORT}/"
    print(f"Google Maps Scraper UI running at {url}  (Ctrl+C to quit)")
    if "--no-browser" not in sys.argv:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
