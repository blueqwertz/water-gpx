"""
Vercel Serverless Function: POST /api/process

Request  (JSON): {"filename": "tour.gpx", "gpx": "<xml...>", "options": {...}}
Response (JSON): {"ok": true, "stats": {...}, "points": [...],
                  "files": {"gpx": {...}, "tcx": {...}}}
"""

from __future__ import annotations

import json
import os
import re
import sys
import traceback
from http.server import BaseHTTPRequestHandler

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from _core import (  # noqa: E402
    MARK, SOURCE_GROUPS, Options, WaterGpxError, describe, fmt_km, run,
)

# Vercel-Limits: Request-Body max. ~4,5 MB, Function-Timeout (siehe vercel.json).
MAX_GPX_BYTES = 4 * 1024 * 1024
MAX_TRACKPOINTS = 20000
CACHE_DIR = "/tmp/water_cache"   # einziger beschreibbarer Pfad; kurzlebig

NAME_STYLES = ("full", "km", "nr")


def clamp(value, lo, hi, default):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    if v != v:  # NaN
        return default
    return max(lo, min(hi, v))


def build_options(raw: dict) -> Options:
    sources = raw.get("sources") or ["water", "cemetery"]
    if isinstance(sources, str):
        sources = [s for s in sources.split(",") if s.strip()]
    unknown = [s for s in sources if s not in SOURCE_GROUPS]
    if unknown:
        raise WaterGpxError(f"Unbekannte Quelle: {', '.join(unknown)}")

    style = raw.get("name_style", "full")
    if style not in NAME_STYLES:
        style = "full"

    return Options(
        radius=int(clamp(raw.get("radius", 150), 10, 2000, 150)),
        sources=tuple(sources),
        min_gap=clamp(raw.get("min_gap", 2.0), 0, 100, 2.0),
        merge=clamp(raw.get("merge", 40.0), 0, 500, 40.0),
        max_points=int(clamp(raw.get("max_points", 100), 0, 500, 100)),
        name_style=style,
        tcx=bool(raw.get("tcx", True)),
        speed=clamp(raw.get("speed", 22.0), 1, 100, 22.0),
        # auf Serverless getrimmt: parallele Abschnitte, kurze Timeouts,
        # damit die Antwort in das Function-Limit passt
        chunk=400,
        timeout=25,
        cache=CACHE_DIR,
        http_timeout=40,
        attempts=2,
        backoff=2.0,
        workers=4,
    )


def safe_base(filename: str) -> str:
    base = os.path.basename(filename or "route.gpx")
    base = re.sub(r"\.gpx$", "", base, flags=re.IGNORECASE)
    base = re.sub(r"_water$", "", base)
    base = re.sub(r'[\\/:*?"<>|]', "_", base).strip() or "route"
    return base[:120]


def handle(payload: dict) -> dict:
    gpx_text = payload.get("gpx")
    if not isinstance(gpx_text, str) or not gpx_text.strip():
        raise WaterGpxError("Keine GPX-Daten im Request.")
    if len(gpx_text.encode("utf-8")) > MAX_GPX_BYTES:
        raise WaterGpxError("GPX zu groß (max. 4 MB).")
    if gpx_text.count("<trkpt") + gpx_text.count("<rtept") > MAX_TRACKPOINTS:
        raise WaterGpxError(
            f"Zu viele Trackpunkte (max. {MAX_TRACKPOINTS}). "
            "Strecke in der Quell-App ausdünnen oder teilen.")

    base = safe_base(payload.get("filename", ""))
    opts = build_options(payload.get("options") or {})

    logs: list[str] = []
    result = run(gpx_text, opts, log=logs.append, fallback_name=base)

    points = [{
        "km": round(c.at_km, 2),
        "km_text": fmt_km(c.at_km),
        "label": c.label,
        "conf": c.conf,
        "mark": MARK[c.conf],
        "dist": round(c.dist_route),
        "lat": c.lat,
        "lon": c.lon,
        "name": c.tags.get("name", ""),
        "wpt_name": c.name,
        "osm": c.osm,
        "desc": describe(c),
    } for c in result.cands]

    # Streckenverlauf fuer die Kartenvorschau ausdünnen
    step = max(1, len(result.route) // 1500)
    track = [[round(p.lat, 5), round(p.lon, 5)]
             for p in result.route[::step]]
    if track and track[-1] != [round(result.route[-1].lat, 5),
                               round(result.route[-1].lon, 5)]:
        track.append([round(result.route[-1].lat, 5),
                      round(result.route[-1].lon, 5)])

    files = {}
    if result.gpx:
        files["gpx"] = {"filename": f"{base}_water.gpx", "content": result.gpx}
    if result.tcx:
        files["tcx"] = {"filename": f"{base}_water.tcx", "content": result.tcx}

    return {
        "ok": True,
        "stats": {
            "track_name": result.track_name,
            "route_points": len(result.route),
            "total_km": round(result.total_km, 1),
            "found": result.found,
            "near_route": result.near_route,
            "kept": len(result.cands),
            "max_gap_km": round(result.max_gap_km, 1),
        },
        "points": points,
        "track": track,
        "files": files,
        "log": logs,
    }


class handler(BaseHTTPRequestHandler):
    def _send(self, status: int, body: dict) -> None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):  # noqa: N802 - Signatur von BaseHTTPRequestHandler
        self._send(200, {"ok": True, "sources": list(SOURCE_GROUPS)})

    def do_POST(self):  # noqa: N802
        try:
            length = int(self.headers.get("content-length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            self._send(400, {"ok": False, "error": "Leerer Request."})
            return
        if length > MAX_GPX_BYTES + 64 * 1024:
            self._send(413, {"ok": False, "error": "Request zu groß (max. 4 MB)."})
            return

        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("kein JSON-Objekt")
        except (ValueError, UnicodeDecodeError) as exc:
            self._send(400, {"ok": False, "error": f"Ungültiges JSON: {exc}"})
            return

        try:
            self._send(200, handle(payload))
        except WaterGpxError as exc:
            self._send(400, {"ok": False, "error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self._send(500, {"ok": False,
                             "error": f"Unerwarteter Fehler: {exc}"})

    def log_message(self, fmt, *args):  # Zugriffs-Logs unterdruecken
        pass
