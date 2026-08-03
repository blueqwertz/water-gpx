#!/usr/bin/env python3
"""
water_gpx - fuegt einer GPX-Strecke Wasserstellen aus OpenStreetMap als
Wegpunkte hinzu, damit Uhr/Radcomputer unterwegs warnt.

Ausgabe:
  *_water.gpx  -> GPX mit <wpt> (Suunto, komoot, Garmin Connect, OsmAnd, ...)
  *_water.tcx  -> optional: Garmin-Kurs mit CoursePoints Typ "Water"
                  (Edge/Forerunner geben damit echte Alarme aus)

Datenquelle: OpenStreetMap via Overpass API (ODbL).

Die eigentliche Logik liegt in api/_core.py und wird von der Web-Version
(Vercel) mitbenutzt.
"""

from __future__ import annotations

import argparse
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "api"))

try:
    from _core import (MARK, SOURCE_GROUPS, Options, WaterGpxError, fmt_km,
                       run)
except ImportError as exc:  # pragma: no cover
    if "requests" in str(exc):
        sys.exit("Fehlt: pip install requests")
    raise


def process(path: str, args: argparse.Namespace) -> None:
    # erneuter Lauf auf einer Ausgabedatei -> nicht "_water_water" erzeugen
    base = re.sub(r"_water$", "", os.path.splitext(path)[0])

    print(f"\n== {os.path.basename(path)}")

    opts = Options(
        radius=args.radius,
        sources=tuple(s for s in args.sources.split(",") if s.strip()),
        min_gap=args.min_gap,
        merge=args.merge,
        max_points=args.max_points,
        name_style=args.name_style,
        tcx=args.tcx,
        speed=args.speed,
        chunk=args.chunk,
        timeout=args.timeout,
        cache=None if args.no_cache else args.cache,
    )

    def log(msg: str) -> None:
        print(f"   {msg}")

    with open(path, "rb") as fh:
        data = fh.read()
    result = run(data, opts, log=log if args.verbose else _quiet_log(print),
                 fallback_name=os.path.basename(base))

    if not result.cands:
        print("   -> nichts gefunden, keine Datei geschrieben")
        return

    print(f"   größte Lücke ohne Wasser: {result.max_gap_km:.1f} km")
    for c in result.cands:
        print(f"     {MARK[c.conf]} km {fmt_km(c.at_km):>6}  {c.label:<14} "
              f"{c.dist_route:>4.0f} m  {c.tags.get('name', '')}")

    out_gpx = args.out or f"{base}_water.gpx"
    with open(out_gpx, "w", encoding="utf-8") as fh:
        fh.write(result.gpx)
    print(f"   -> {out_gpx}")

    if result.tcx:
        out_tcx = os.path.splitext(out_gpx)[0] + ".tcx"
        with open(out_tcx, "w", encoding="utf-8") as fh:
            fh.write(result.tcx)
        print(f"   -> {out_tcx}")


def _quiet_log(printer):
    """Ohne -v nur die Zusammenfassungen zeigen, keine Overpass-Details."""
    noisy = ("Cache-Treffer", "Overpass-Abfrage", "Abschnitt")

    def log(msg: str) -> None:
        if not msg.startswith(noisy):
            printer(f"   {msg}")
    return log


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
        try:
            process(p, args)
        except WaterGpxError as exc:
            sys.exit(str(exc))


if __name__ == "__main__":
    main()
