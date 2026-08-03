#!/usr/bin/env python3
"""
water_gpx - fuegt einer GPX-Strecke Wasserstellen aus OpenStreetMap als
Wegpunkte hinzu, damit Uhr/Radcomputer unterwegs warnt.

Ausgabe:
  *_water.gpx  -> GPX mit <wpt> (Suunto, komoot, Garmin Connect, OsmAnd, ...)
  *_water.tcx  -> optional: Garmin-Kurs mit CoursePoints Typ "Water"
                  (Edge/Forerunner geben damit echte Alarme aus)

Datenquelle: OpenStreetMap via Overpass API (ODbL).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

try:
    import requests
except ImportError:  # pragma: no cover
    sys.exit("Fehlt: pip install requests")

GPX_NS = "http://www.topografix.com/GPX/1/1"
TCX_NS = "http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2"
XSI_NS = "http://www.w3.org/2001/XMLSchema-instance"

OVERPASS_URLS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]

R_EARTH = 6371008.8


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
        sys.exit("Keine trkpt/rtept im GPX gefunden.")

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


def overpass(query: str, cache_dir: str | None, verbose: bool) -> list[dict]:
    key = hashlib.sha1(query.encode()).hexdigest()[:16]
    path = os.path.join(cache_dir, f"{key}.json") if cache_dir else None
    if path and os.path.exists(path):
        if verbose:
            print(f"    Cache-Treffer {key}")
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)["elements"]

    last_err = None
    for attempt in range(3):
        url = OVERPASS_URLS[attempt % len(OVERPASS_URLS)]
        try:
            if verbose:
                print(f"    Overpass-Abfrage ({url.split('/')[2]}) ...")
            r = requests.post(url, data={"data": query}, timeout=180,
                              headers={"User-Agent": "water_gpx/1.0"})
            if r.status_code in (429, 504):
                raise RuntimeError(f"HTTP {r.status_code} (ausgelastet)")
            r.raise_for_status()
            data = r.json()
            if path:
                os.makedirs(cache_dir, exist_ok=True)
                with open(path, "w", encoding="utf-8") as fh:
                    json.dump(data, fh)
            return data["elements"]
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            wait = 5 * (attempt + 1)
            print(f"    Fehlversuch: {exc} - neuer Versuch in {wait}s", file=sys.stderr)
            time.sleep(wait)
    raise SystemExit(f"Overpass nicht erreichbar: {last_err}")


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


def write_gpx(tree: ET.ElementTree, cands: list[Water], route: list[RoutePoint],
              out_path: str, replace: bool) -> None:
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

    ET.indent(tree, space="  ")
    tree.write(out_path, encoding="UTF-8", xml_declaration=True)


def tcx_time(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def write_tcx(route: list[RoutePoint], cands: list[Water], name: str,
              out_path: str, speed_kmh: float) -> None:
    # Zeitachse sicherstellen (TCX braucht streng steigende Zeiten)
    times: list[datetime] = []
    if all(p.time for p in route):
        times = [p.time for p in route]
        for i in range(1, len(times)):
            if times[i] <= times[i - 1]:
                times[i] = times[i - 1] + timedelta(seconds=1)
    else:
        t0 = datetime(2020, 1, 1, tzinfo=timezone.utc)
        mps = speed_kmh / 3.6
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

    tree = ET.ElementTree(root)
    ET.indent(tree, space="  ")
    tree.write(out_path, encoding="UTF-8", xml_declaration=True)


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------

def process(path: str, args: argparse.Namespace) -> None:
    tree = ET.parse(path)
    route = read_route(tree)
    total_km = route[-1].cum / 1000
    # erneuter Lauf auf einer Ausgabedatei -> nicht "_water_water" erzeugen
    base = re.sub(r"_water$", "", os.path.splitext(path)[0])
    name_el = tree.getroot().find(f".//{{{GPX_NS}}}name")
    track_name = (name_el.text if name_el is not None and name_el.text
                  else os.path.basename(base))

    print(f"\n== {os.path.basename(path)}")
    print(f"   {len(route)} Punkte, {total_km:.1f} km")

    coords = rdp([(p.lat, p.lon) for p in route], eps_m=15.0)
    print(f"   Suchgeometrie: {len(coords)} Stützpunkte, Radius {args.radius} m")

    groups = [g for g in args.sources.split(",") if g.strip()]
    for g in groups:
        if g not in SOURCE_GROUPS:
            sys.exit(f"Unbekannte Quelle '{g}'. Möglich: {', '.join(SOURCE_GROUPS)}")

    elements: list[dict] = []
    chunk = args.chunk
    chunks = [coords[i:i + chunk + 1] for i in range(0, len(coords) - 1, chunk)]
    for n, part in enumerate(chunks, 1):
        print(f"   Abschnitt {n}/{len(chunks)} ({len(part)} Stützpunkte)")
        q = build_query(part, args.radius, groups, args.timeout)
        elements += overpass(q, None if args.no_cache else args.cache, args.verbose)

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

    print(f"   OSM-Treffer: {len(cands)}")
    cands = snap(route, cands, args.radius)
    cands = dedupe(cands, args.merge)
    before = len(cands)
    cands = thin(cands, args.min_gap)
    cands.sort(key=lambda c: c.at_km)
    if args.max_points and len(cands) > args.max_points:
        # bei Überzahl: gleichmäßig ueber die Strecke ausdünnen
        step = len(cands) / args.max_points
        cands = [cands[int(i * step)] for i in range(args.max_points)]
    make_names(cands, args.name_style)

    print(f"   an der Route: {before}, nach Mindestabstand/Limit: {len(cands)}")
    if not cands:
        print("   -> nichts gefunden, keine Datei geschrieben")
        return

    gap = 0.0
    prev = 0.0
    for c in cands:
        gap = max(gap, c.at_km - prev)
        prev = c.at_km
    gap = max(gap, total_km - prev)
    print(f"   größte Lücke ohne Wasser: {gap:.1f} km")

    for c in cands:
        mark = {"sicher": "+", "wahrscheinlich": "~", "unsicher": "?", "kaufen": "$"}[c.conf]
        print(f"     {mark} km {fmt_km(c.at_km):>6}  {c.label:<14} "
              f"{c.dist_route:>4.0f} m  {c.tags.get('name', '')}")

    out_gpx = args.out or f"{base}_water.gpx"
    write_gpx(tree, cands, route, out_gpx, replace=True)
    print(f"   -> {out_gpx}")

    if args.tcx:
        out_tcx = os.path.splitext(out_gpx)[0] + ".tcx"
        write_tcx(route, cands, track_name, out_tcx, args.speed)
        print(f"   -> {out_tcx}")


def main() -> None:
    try:  # Windows-Konsole: Umlaute aus OSM-Namen nicht crashen lassen
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass

    ap = argparse.ArgumentParser(
        description="Wasserstellen aus OpenStreetMap als Wegpunkte in eine GPX-Strecke eintragen.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    ap.add_argument("gpx", nargs="+", help="GPX-Datei(en)")
    ap.add_argument("-o", "--out", help="Ausgabedatei (nur bei einer Eingabedatei)")
    ap.add_argument("-r", "--radius", type=int, default=150,
                    help="max. Abstand von der Route in Metern")
    ap.add_argument("-s", "--sources", default="water,cemetery",
                    help="Quellen: " + ",".join(SOURCE_GROUPS))
    ap.add_argument("-g", "--min-gap", type=float, default=2.0,
                    help="Mindestabstand zwischen Wegpunkten in km (0 = alle behalten)")
    ap.add_argument("--merge", type=float, default=40.0,
                    help="Treffer im Umkreis von X m als eine Stelle zusammenfassen")
    ap.add_argument("--max-points", type=int, default=100,
                    help="max. Wegpunkte (Garmin-Kurse: ~100-200)")
    ap.add_argument("--name-style", choices=["full", "km", "nr"], default="full",
                    help="Beschriftung der Wegpunkte")
    ap.add_argument("--tcx", action="store_true",
                    help="zusätzlich Garmin-TCX mit CoursePoints 'Water' schreiben")
    ap.add_argument("--speed", type=float, default=22.0,
                    help="Annahme km/h für ein TCX, falls die GPX keine Zeiten hat")
    ap.add_argument("--chunk", type=int, default=300,
                    help="Stützpunkte pro Overpass-Abfrage")
    ap.add_argument("--timeout", type=int, default=120, help="Overpass-Timeout")
    ap.add_argument("--cache", default=".water_cache", help="Cache-Verzeichnis")
    ap.add_argument("--no-cache", action="store_true")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    if args.out and len(args.gpx) > 1:
        sys.exit("--out geht nur mit einer Eingabedatei.")
    for p in args.gpx:
        process(p, args)


if __name__ == "__main__":
    main()
