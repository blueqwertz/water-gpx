"""
water_gpx core - GPX einlesen, Wasserstellen bei Overpass suchen, GPX/TCX bauen.

Enthaelt keine Ein-/Ausgabe auf Dateien und kein print(); benutzt wird das
Modul von der CLI (water_gpx.py) und von der Serverless-Funktion
(api/process.py).
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable

import requests

GPX_NS = "http://www.topografix.com/GPX/1/1"
TCX_NS = "http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2"
XSI_NS = "http://www.w3.org/2001/XMLSchema-instance"

OVERPASS_URLS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]

R_EARTH = 6371008.8

Log = Callable[[str], None]


def _noop(_msg: str) -> None:
    pass


class WaterGpxError(Exception):
    """Fehler, der dem Benutzer angezeigt werden kann."""


# --------------------------------------------------------------------------
# Geometrie
# --------------------------------------------------------------------------

def haversine(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * R_EARTH * math.asin(math.sqrt(a))


def to_xy(lat: float, lon: float, lat0: float) -> tuple[float, float]:
    """Lokale equirektangulare Projektion in Meter."""
    return (math.radians(lon) * math.cos(math.radians(lat0)) * R_EARTH,
            math.radians(lat) * R_EARTH)


def point_seg_dist(px, py, ax, ay, bx, by) -> tuple[float, float]:
    """Abstand Punkt->Segment und Lauflaenge t (0..1) des Lotfusspunkts."""
    dx, dy = bx - ax, by - ay
    seg2 = dx * dx + dy * dy
    if seg2 == 0:
        return math.hypot(px - ax, py - ay), 0.0
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / seg2))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy)), t


def rdp(points: list[tuple[float, float]], eps_m: float) -> list[tuple[float, float]]:
    """Douglas-Peucker auf (lat, lon) - nur zum Verkleinern der Overpass-Query."""
    if len(points) < 3:
        return points[:]
    lat0 = points[0][0]
    xy = [to_xy(la, lo, lat0) for la, lo in points]
    keep = [False] * len(points)
    keep[0] = keep[-1] = True
    stack = [(0, len(points) - 1)]
    while stack:
        i, j = stack.pop()
        if j <= i + 1:
            continue
        ax, ay = xy[i]
        bx, by = xy[j]
        worst, widx = -1.0, -1
        for k in range(i + 1, j):
            d, _ = point_seg_dist(xy[k][0], xy[k][1], ax, ay, bx, by)
            if d > worst:
                worst, widx = d, k
        if worst > eps_m:
            keep[widx] = True
            stack.append((i, widx))
            stack.append((widx, j))
    return [p for p, k in zip(points, keep) if k]


# --------------------------------------------------------------------------
# GPX einlesen
# --------------------------------------------------------------------------

@dataclass
class RoutePoint:
    lat: float
    lon: float
    ele: float | None
    time: datetime | None
    cum: float  # Meter ab Start


def parse_time(s: str | None) -> datetime | None:
    if not s:
        return None
    s = s.strip().replace("Z", "+00:00")
    # Bruchteile auf 6 Stellen kürzen (fromisoformat mag nur 3 oder 6)
    s = re.sub(r"\.(\d{1,6})\d*", lambda m: "." + m.group(1).ljust(6, "0"), s)
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def read_route(tree: ET.ElementTree) -> list[RoutePoint]:
    root = tree.getroot()
    pts: list[ET.Element] = root.findall(f".//{{{GPX_NS}}}trkpt")
    if not pts:
        pts = root.findall(f".//{{{GPX_NS}}}rtept")
    if not pts:
        raise WaterGpxError("Keine trkpt/rtept im GPX gefunden.")

    route: list[RoutePoint] = []
    cum = 0.0
    for i, p in enumerate(pts):
        lat, lon = float(p.get("lat")), float(p.get("lon"))
        ele_el = p.find(f"{{{GPX_NS}}}ele")
        time_el = p.find(f"{{{GPX_NS}}}time")
        ele = float(ele_el.text) if ele_el is not None and ele_el.text else None
        t = parse_time(time_el.text) if time_el is not None else None
        if i:
            cum += haversine(route[-1].lat, route[-1].lon, lat, lon)
        route.append(RoutePoint(lat, lon, ele, t, cum))
    return route


# --------------------------------------------------------------------------
# Overpass
# --------------------------------------------------------------------------

# key -> (Overpass-Filter, Label, Verlässlichkeit)
SOURCE_GROUPS: dict[str, list[tuple[str, str, str]]] = {
    "water": [
        ('[amenity=drinking_water]["access"!~"private|no"]', "Trinkbrunnen", "sicher"),
        ('[man_made=water_tap]["drinking_water"!="no"]', "Wasserhahn", "sicher"),
        ('[amenity=water_point]', "Wasserstelle", "sicher"),
        ('[drinking_water=yes]', "Trinkwasser", "sicher"),
        ('[amenity=fountain]["drinking_water"!="no"]', "Brunnen", "unsicher"),
        ('[natural=spring]["drinking_water"!="no"]', "Quelle", "unsicher"),
    ],
    "cemetery": [
        ('[landuse=cemetery]', "Friedhof", "wahrscheinlich"),
        ('[amenity=grave_yard]', "Friedhof", "wahrscheinlich"),
    ],
    "toilets": [
        ('[amenity=toilets]["access"!~"private|customers"]', "WC", "unsicher"),
    ],
    "shops": [
        ('[amenity=fuel]', "Tankstelle", "kaufen"),
        ('[shop~"^(supermarket|convenience|bakery|kiosk)$"]', "Geschäft", "kaufen"),
        ('[amenity~"^(cafe|restaurant|fast_food|pub|bar|biergarten)$"]', "Gastro", "kaufen"),
    ],
}

LABEL_RULES = [
    (("amenity", "drinking_water"), "Trinkbrunnen", "sicher"),
    (("man_made", "water_tap"), "Wasserhahn", "sicher"),
    (("amenity", "water_point"), "Wasserstelle", "sicher"),
    (("amenity", "fountain"), "Brunnen", "unsicher"),
    (("natural", "spring"), "Quelle", "unsicher"),
    (("landuse", "cemetery"), "Friedhof", "wahrscheinlich"),
    (("amenity", "grave_yard"), "Friedhof", "wahrscheinlich"),
    (("amenity", "toilets"), "WC", "unsicher"),
    (("amenity", "fuel"), "Tankstelle", "kaufen"),
    (("amenity", "cafe"), "Cafe", "kaufen"),
    (("amenity", "restaurant"), "Gasthaus", "kaufen"),
    (("amenity", "fast_food"), "Imbiss", "kaufen"),
    (("amenity", "pub"), "Pub", "kaufen"),
    (("amenity", "bar"), "Bar", "kaufen"),
    (("amenity", "biergarten"), "Biergarten", "kaufen"),
    (("shop", "supermarket"), "Supermarkt", "kaufen"),
    (("shop", "convenience"), "Nahversorger", "kaufen"),
    (("shop", "bakery"), "Bäckerei", "kaufen"),
    (("shop", "kiosk"), "Kiosk", "kaufen"),
]

CONFIDENCE_ORDER = {"sicher": 0, "wahrscheinlich": 1, "unsicher": 2, "kaufen": 3}

MARK = {"sicher": "+", "wahrscheinlich": "~", "unsicher": "?", "kaufen": "$"}


def classify(tags: dict[str, str]) -> tuple[str, str]:
    for (k, v), label, conf in LABEL_RULES:
        if tags.get(k) == v:
            # explizit als Trinkwasser getaggt schlaegt die Kategorie
            if tags.get("drinking_water") == "yes":
                if (k, v) in (("amenity", "fountain"), ("man_made", "water_tap")):
                    return "Trinkbrunnen", "sicher"
                return f"{label} (Trinkwasser)", "sicher"
            return label, conf
    if tags.get("drinking_water") == "yes":
        return "Trinkwasser", "sicher"
    return "Wasser?", "unsicher"


def build_query(coords: list[tuple[float, float]], radius: int,
                groups: list[str], timeout: int) -> str:
    poly = ",".join(f"{la:.6f},{lo:.6f}" for la, lo in coords)
    parts = []
    for g in groups:
        for filt, _label, _conf in SOURCE_GROUPS[g]:
            parts.append(f"  nwr(around:{radius},{poly}){filt};")
    body = "\n".join(parts)
    return f"[out:json][timeout:{timeout}];\n(\n{body}\n);\nout center tags;"


def overpass(query: str, cache_dir: str | None, log: Log = _noop,
             attempts: int = 3, http_timeout: int = 180,
             backoff: float = 5.0) -> list[dict]:
    key = hashlib.sha1(query.encode()).hexdigest()[:16]
    path = os.path.join(cache_dir, f"{key}.json") if cache_dir else None
    if path and os.path.exists(path):
        log(f"Cache-Treffer {key}")
        try:
            with open(path, encoding="utf-8") as fh:
                return json.load(fh)["elements"]
        except (OSError, ValueError, KeyError):
            log(f"Cache-Datei {key} unbrauchbar - frische Abfrage")

    last_err: Exception | None = None
    for attempt in range(attempts):
        url = OVERPASS_URLS[attempt % len(OVERPASS_URLS)]
        try:
            log(f"Overpass-Abfrage ({url.split('/')[2]}) ...")
            r = requests.post(url, data={"data": query}, timeout=http_timeout,
                              headers={"User-Agent": "water_gpx/1.0"})
            if r.status_code in (429, 504):
                raise RuntimeError(f"HTTP {r.status_code} (ausgelastet)")
            r.raise_for_status()
            data = r.json()
            if path:
                try:
                    os.makedirs(cache_dir, exist_ok=True)
                    with open(path, "w", encoding="utf-8") as fh:
                        json.dump(data, fh)
                except OSError:
                    pass  # Cache ist optional (read-only FS o. ae.)
            return data["elements"]
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            if attempt == attempts - 1:
                break
            wait = backoff * (attempt + 1)
            log(f"Fehlversuch: {exc} - neuer Versuch in {wait:.0f}s")
            time.sleep(wait)
    raise WaterGpxError(f"Overpass nicht erreichbar: {last_err}")


# --------------------------------------------------------------------------
# Kandidaten
# --------------------------------------------------------------------------

@dataclass
class Water:
    lat: float
    lon: float
    label: str
    conf: str
    tags: dict[str, str]
    osm: str
    dist_route: float = 0.0   # Meter Abstand zur Strecke
    at_km: float = 0.0        # Kilometer ab Start
    idx: int = 0              # nächster Streckenpunkt
    name: str = ""
    short: str = ""   # max. 10 Zeichen, TCX-Limit fuer CoursePoint/Name
    extra: list[str] = field(default_factory=list)


def elem_latlon(el: dict) -> tuple[float, float] | None:
    if "lat" in el and "lon" in el:
        return el["lat"], el["lon"]
    c = el.get("center")
    if c:
        return c["lat"], c["lon"]
    return None


def snap(route: list[RoutePoint], cands: list[Water], radius: float) -> list[Water]:
    lat0 = route[0].lat
    xy = [to_xy(p.lat, p.lon, lat0) for p in route]
    out = []
    for c in cands:
        cx, cy = to_xy(c.lat, c.lon, lat0)
        best, bidx, bt = float("inf"), 0, 0.0
        for i in range(len(xy) - 1):
            ax, ay = xy[i]
            bx, by = xy[i + 1]
            # billiger Vorfilter
            if abs(cx - ax) > best and abs(cx - bx) > best:
                continue
            d, t = point_seg_dist(cx, cy, ax, ay, bx, by)
            if d < best:
                best, bidx, bt = d, i, t
        if best > radius:
            continue
        c.dist_route = best
        c.idx = bidx if bt < 0.5 else min(bidx + 1, len(route) - 1)
        seg = route[bidx + 1].cum - route[bidx].cum
        c.at_km = (route[bidx].cum + bt * seg) / 1000.0
        out.append(c)
    return out


def dedupe(cands: list[Water], merge_m: float) -> list[Water]:
    """Gleiche Stelle mehrfach getaggt -> zusammenfassen (beste Verlässlichkeit)."""
    cands.sort(key=lambda c: (c.at_km, CONFIDENCE_ORDER[c.conf]))
    kept: list[Water] = []
    for c in cands:
        merged = False
        for k in kept:
            if abs(k.at_km - c.at_km) * 1000 < merge_m * 3 and \
                    haversine(k.lat, k.lon, c.lat, c.lon) < merge_m:
                if c.label not in k.extra and c.label != k.label:
                    k.extra.append(c.label)
                if CONFIDENCE_ORDER[c.conf] < CONFIDENCE_ORDER[k.conf]:
                    k.label, k.conf, k.tags, k.osm = c.label, c.conf, c.tags, c.osm
                    k.lat, k.lon, k.dist_route = c.lat, c.lon, c.dist_route
                merged = True
                break
        if not merged:
            kept.append(c)
    return kept


def thin(cands: list[Water], min_gap_km: float) -> list[Water]:
    """Nicht alle 200 m eine Warnung: pro Abschnitt die beste Quelle behalten."""
    if min_gap_km <= 0:
        return cands
    kept: list[Water] = []
    for c in cands:
        if kept and (c.at_km - kept[-1].at_km) < min_gap_km:
            prev = kept[-1]
            better = (CONFIDENCE_ORDER[c.conf], c.dist_route) < \
                     (CONFIDENCE_ORDER[prev.conf], prev.dist_route)
            if better:
                kept[-1] = c
            continue
        kept.append(c)
    return kept


# --------------------------------------------------------------------------
# Ausgabe
# --------------------------------------------------------------------------

def fmt_km(km: float) -> str:
    return f"{km:.1f}".replace(".", ",")


def make_names(cands: list[Water], style: str) -> None:
    for i, c in enumerate(cands, 1):
        km = fmt_km(c.at_km)
        mark = "" if c.conf == "sicher" else "?"
        if style == "km":
            c.name = f"W {km} km"
        elif style == "nr":
            c.name = f"W{i} {km}km"
        else:  # full
            c.name = f"W {km}km {c.label}{mark}"
        # TCX erlaubt nur 10 Zeichen - dort nur Kilometer + Unsicherheit
        c.short = f"W {km}km{mark}"[:10]


def describe(c: Water) -> str:
    bits = [c.label, f"Verlässlichkeit: {c.conf}",
            f"km {fmt_km(c.at_km)} der Strecke",
            f"{c.dist_route:.0f} m neben der Route"]
    if c.extra:
        bits.append("auch: " + ", ".join(c.extra))
    for k in ("name", "operator", "opening_hours", "seasonal", "fee", "access",
              "description", "drinking_water", "drinking_water:legal"):
        if k in c.tags:
            bits.append(f"{k}={c.tags[k]}")
    bits.append(f"OSM: {c.osm}")
    return " | ".join(bits)


SYM = {"sicher": "Drinking Water", "wahrscheinlich": "Drinking Water",
       "unsicher": "Water Source", "kaufen": "Convenience Store"}


def _serialize(tree: ET.ElementTree) -> str:
    ET.indent(tree, space="  ")
    body = ET.tostring(tree.getroot(), encoding="unicode")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + body + "\n"


def build_gpx(tree: ET.ElementTree, cands: list[Water],
              route: list[RoutePoint], replace: bool = True) -> str:
    ET.register_namespace("", GPX_NS)
    root = tree.getroot()

    if replace:
        for w in root.findall(f"{{{GPX_NS}}}wpt"):
            t = w.find(f"{{{GPX_NS}}}type")
            if t is not None and (t.text or "").startswith("water_gpx"):
                root.remove(w)

    # <wpt> muss laut Schema vor <rte>/<trk> stehen
    insert_at = 0
    for i, child in enumerate(root):
        if child.tag in (f"{{{GPX_NS}}}metadata", f"{{{GPX_NS}}}wpt"):
            insert_at = i + 1

    for c in cands:
        w = ET.Element(f"{{{GPX_NS}}}wpt", {"lat": f"{c.lat:.6f}", "lon": f"{c.lon:.6f}"})
        ele = route[c.idx].ele
        if ele is not None:
            ET.SubElement(w, f"{{{GPX_NS}}}ele").text = f"{ele:.1f}"
        ET.SubElement(w, f"{{{GPX_NS}}}name").text = c.name
        ET.SubElement(w, f"{{{GPX_NS}}}cmt").text = c.label
        ET.SubElement(w, f"{{{GPX_NS}}}desc").text = describe(c)
        ET.SubElement(w, f"{{{GPX_NS}}}sym").text = SYM[c.conf]
        ET.SubElement(w, f"{{{GPX_NS}}}type").text = f"water_gpx:{c.conf}"
        root.insert(insert_at, w)
        insert_at += 1

    return _serialize(tree)


def tcx_time(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_tcx(route: list[RoutePoint], cands: list[Water], name: str,
              speed_kmh: float) -> str:
    # Zeitachse sicherstellen (TCX braucht streng steigende Zeiten)
    times: list[datetime] = []
    if all(p.time for p in route):
        times = [p.time for p in route]
        for i in range(1, len(times)):
            if times[i] <= times[i - 1]:
                times[i] = times[i - 1] + timedelta(seconds=1)
    else:
        t0 = datetime(2020, 1, 1, tzinfo=timezone.utc)
        mps = max(speed_kmh, 1.0) / 3.6
        times = [t0 + timedelta(seconds=p.cum / mps) for p in route]

    ET.register_namespace("", TCX_NS)
    ET.register_namespace("xsi", XSI_NS)
    root = ET.Element(f"{{{TCX_NS}}}TrainingCenterDatabase")
    courses = ET.SubElement(root, f"{{{TCX_NS}}}Courses")
    course = ET.SubElement(courses, f"{{{TCX_NS}}}Course")
    ET.SubElement(course, f"{{{TCX_NS}}}Name").text = name[:15]

    total_s = (times[-1] - times[0]).total_seconds() or 1.0
    lap = ET.SubElement(course, f"{{{TCX_NS}}}Lap")
    ET.SubElement(lap, f"{{{TCX_NS}}}TotalTimeSeconds").text = f"{total_s:.1f}"
    ET.SubElement(lap, f"{{{TCX_NS}}}DistanceMeters").text = f"{route[-1].cum:.1f}"
    for tag, p in ((f"{{{TCX_NS}}}BeginPosition", route[0]),
                   (f"{{{TCX_NS}}}EndPosition", route[-1])):
        pos = ET.SubElement(lap, tag)
        ET.SubElement(pos, f"{{{TCX_NS}}}LatitudeDegrees").text = f"{p.lat:.6f}"
        ET.SubElement(pos, f"{{{TCX_NS}}}LongitudeDegrees").text = f"{p.lon:.6f}"
    ET.SubElement(lap, f"{{{TCX_NS}}}Intensity").text = "Active"

    track = ET.SubElement(course, f"{{{TCX_NS}}}Track")
    for p, t in zip(route, times):
        tp = ET.SubElement(track, f"{{{TCX_NS}}}Trackpoint")
        ET.SubElement(tp, f"{{{TCX_NS}}}Time").text = tcx_time(t)
        pos = ET.SubElement(tp, f"{{{TCX_NS}}}Position")
        ET.SubElement(pos, f"{{{TCX_NS}}}LatitudeDegrees").text = f"{p.lat:.6f}"
        ET.SubElement(pos, f"{{{TCX_NS}}}LongitudeDegrees").text = f"{p.lon:.6f}"
        if p.ele is not None:
            ET.SubElement(tp, f"{{{TCX_NS}}}AltitudeMeters").text = f"{p.ele:.1f}"
        ET.SubElement(tp, f"{{{TCX_NS}}}DistanceMeters").text = f"{p.cum:.1f}"

    for c in cands:
        cp = ET.SubElement(course, f"{{{TCX_NS}}}CoursePoint")
        ET.SubElement(cp, f"{{{TCX_NS}}}Name").text = (c.short or c.name)[:10]
        ET.SubElement(cp, f"{{{TCX_NS}}}Time").text = tcx_time(times[c.idx])
        pos = ET.SubElement(cp, f"{{{TCX_NS}}}Position")
        ET.SubElement(pos, f"{{{TCX_NS}}}LatitudeDegrees").text = f"{c.lat:.6f}"
        ET.SubElement(pos, f"{{{TCX_NS}}}LongitudeDegrees").text = f"{c.lon:.6f}"
        ET.SubElement(cp, f"{{{TCX_NS}}}PointType").text = "Water"
        ET.SubElement(cp, f"{{{TCX_NS}}}Notes").text = describe(c)[:200]

    return _serialize(ET.ElementTree(root))


# --------------------------------------------------------------------------
# Pipeline
# --------------------------------------------------------------------------

@dataclass
class Options:
    radius: int = 150
    sources: tuple[str, ...] = ("water", "cemetery")
    min_gap: float = 2.0
    merge: float = 40.0
    max_points: int = 100
    name_style: str = "full"
    tcx: bool = False
    speed: float = 22.0
    chunk: int = 300
    timeout: int = 120
    cache: str | None = ".water_cache"
    # Netz: in der Serverless-Funktion kleiner setzen (Function-Timeout!)
    http_timeout: int = 180
    attempts: int = 3
    backoff: float = 5.0
    workers: int = 1


@dataclass
class Result:
    tree: ET.ElementTree
    route: list[RoutePoint]
    cands: list[Water]
    track_name: str
    total_km: float
    found: int          # OSM-Treffer gesamt
    near_route: int     # davon an der Route
    max_gap_km: float
    gpx: str
    tcx: str | None


def validate_sources(sources) -> list[str]:
    groups = [s.strip() for s in sources if s and s.strip()]
    if not groups:
        raise WaterGpxError("Keine Quelle gewählt.")
    for g in groups:
        if g not in SOURCE_GROUPS:
            raise WaterGpxError(
                f"Unbekannte Quelle '{g}'. Möglich: {', '.join(SOURCE_GROUPS)}")
    return groups


def run(gpx_data: bytes | str, opts: Options, log: Log = _noop,
        fallback_name: str = "Route") -> Result:
    try:
        root = ET.fromstring(gpx_data)
    except ET.ParseError as exc:
        raise WaterGpxError(f"GPX nicht lesbar: {exc}") from exc
    tree = ET.ElementTree(root)

    route = read_route(tree)
    total_km = route[-1].cum / 1000
    name_el = root.find(f".//{{{GPX_NS}}}name")
    track_name = (name_el.text if name_el is not None and name_el.text
                  else fallback_name)

    log(f"{len(route)} Punkte, {total_km:.1f} km")

    groups = validate_sources(opts.sources)
    coords = rdp([(p.lat, p.lon) for p in route], eps_m=15.0)
    log(f"Suchgeometrie: {len(coords)} Stützpunkte, Radius {opts.radius} m")

    chunks = [coords[i:i + opts.chunk + 1]
              for i in range(0, max(len(coords) - 1, 1), opts.chunk)]
    queries = [build_query(part, opts.radius, groups, opts.timeout)
               for part in chunks]
    log(f"{len(queries)} Overpass-Abfrage(n)")

    def fetch(q: str) -> list[dict]:
        return overpass(q, opts.cache, log, attempts=opts.attempts,
                        http_timeout=opts.http_timeout, backoff=opts.backoff)

    elements: list[dict] = []
    if opts.workers > 1 and len(queries) > 1:
        with ThreadPoolExecutor(max_workers=min(opts.workers, len(queries))) as pool:
            for part in pool.map(fetch, queries):
                elements += part
    else:
        for n, q in enumerate(queries, 1):
            log(f"Abschnitt {n}/{len(queries)}")
            elements += fetch(q)

    seen: set[tuple[str, int]] = set()
    cands: list[Water] = []
    for el in elements:
        key = (el["type"], el["id"])
        if key in seen:
            continue
        seen.add(key)
        ll = elem_latlon(el)
        if not ll:
            continue
        tags = el.get("tags", {})
        label, conf = classify(tags)
        cands.append(Water(ll[0], ll[1], label, conf, tags,
                           f"https://www.openstreetmap.org/{el['type']}/{el['id']}"))

    found = len(cands)
    log(f"OSM-Treffer: {found}")
    cands = snap(route, cands, opts.radius)
    cands = dedupe(cands, opts.merge)
    near_route = len(cands)
    cands = thin(cands, opts.min_gap)
    cands.sort(key=lambda c: c.at_km)
    if opts.max_points and len(cands) > opts.max_points:
        # bei Überzahl: gleichmäßig ueber die Strecke ausdünnen
        step = len(cands) / opts.max_points
        cands = [cands[int(i * step)] for i in range(opts.max_points)]
    make_names(cands, opts.name_style)
    log(f"an der Route: {near_route}, nach Mindestabstand/Limit: {len(cands)}")

    gap, prev = 0.0, 0.0
    for c in cands:
        gap = max(gap, c.at_km - prev)
        prev = c.at_km
    gap = max(gap, total_km - prev)

    gpx_out = build_gpx(tree, cands, route, replace=True) if cands else ""
    tcx_out = (build_tcx(route, cands, track_name, opts.speed)
               if cands and opts.tcx else None)

    return Result(tree=tree, route=route, cands=cands, track_name=track_name,
                  total_km=total_km, found=found, near_route=near_route,
                  max_gap_km=gap, gpx=gpx_out, tcx=tcx_out)
