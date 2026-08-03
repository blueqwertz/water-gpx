# water_gpx

Trägt Wasserstellen aus OpenStreetMap als Wegpunkte in eine GPX-Strecke ein –
damit Uhr bzw. Radcomputer unterwegs meldet, wenn eine Wasserstelle kommt.

## Installation

```bash
pip install requests
```

Sonst nur Python 3.10+ (Standardbibliothek).

## Benutzung

```bash
python water_gpx.py "meine_tour.gpx" --tcx
```

Erzeugt neben der Eingabedatei:

| Datei | wofür |
| --- | --- |
| `meine_tour_water.gpx` | Suunto (App → Route mit POIs), komoot, OsmAnd, Wahoo, Garmin Connect |
| `meine_tour_water.tcx` | Garmin Edge / Forerunner: echte **Course Points vom Typ „Water"**, die das Gerät als Hinweis ankündigt |

Die Originaldatei bleibt unverändert; Strecke, Zeiten und Höhen werden 1:1 übernommen.

## Was gefunden wird

Abgefragt wird die Overpass-API (OpenStreetMap, ODbL-Lizenz) entlang der Route.

| Gruppe (`--sources`) | Tags | Kennzeichnung |
| --- | --- | --- |
| `water` *(Standard)* | `amenity=drinking_water`, `man_made=water_tap`, `amenity=water_point`, `drinking_water=yes`, Brunnen, Quellen | `+` sicher / `?` unsicher |
| `cemetery` *(Standard)* | Friedhöfe – in AT/DE fast immer mit Wasserhahn | `~` wahrscheinlich |
| `toilets` | öffentliche WCs | `?` |
| `shops` | Tankstellen, Supermärkte, Bäckereien, Gastro | `$` (kaufen) |

Beispiel mit allem:

```bash
python water_gpx.py "tour.gpx" --sources water,cemetery,toilets,shops --tcx
```

## Wichtige Optionen

| Option | Standard | Bedeutung |
| --- | --- | --- |
| `-r, --radius` | `150` | max. Abstand von der Route in Metern |
| `-g, --min-gap` | `2.0` | Mindestabstand zwischen Wegpunkten in km. `0` = jede Stelle (in Wien sonst 70+ Brunnen) |
| `--max-points` | `100` | Obergrenze; Garmin-Kurse vertragen je nach Gerät ~100–200 Course Points |
| `--name-style` | `full` | `full` = „W 24,7km Trinkbrunnen", `km` = „W 24,7 km", `nr` = „W3 24,7km" |
| `--sources` | `water,cemetery` | siehe Tabelle oben |
| `--merge` | `40` | Treffer im Umkreis von X m gelten als eine Stelle |
| `--speed` | `22` | angenommene km/h, falls die GPX keine Zeitstempel hat (nur für TCX nötig) |
| `--no-cache` | – | Overpass-Antworten nicht in `.water_cache/` zwischenspeichern |

Mehrere Dateien auf einmal gehen: `python water_gpx.py *.gpx --tcx`

## Ausgabe lesen

```
   1503 Punkte, 73.9 km
   OSM-Treffer: 20
   an der Route: 19, nach Mindestabstand/Limit: 10
   größte Lücke ohne Wasser: 21.0 km        <- Planungshilfe: hier volle Flaschen
     + km    7,6  Trinkbrunnen     57 m
     ? km    9,8  Quelle           49 m  Katharinenquelle
     ~ km   43,2  Friedhof         90 m
```

`+` sicher · `~` wahrscheinlich · `?` unsicher · `$` zu kaufen.
Die letzte Spalte ist der Abstand zur Route, davor der OSM-Name.
Jeder Wegpunkt trägt in `<desc>` die Details inkl. OSM-Link zum Nachschauen.

## Auf das Gerät bringen

**Suunto:** GPX in der Suunto-App importieren (Route hinzufügen → GPX). Die
Wegpunkte erscheinen als POIs auf der Route und werden beim Navigieren angezeigt.

**Garmin Edge / Forerunner:** die **TCX** in Garmin Connect als Kurs importieren
(Training → Strecken → Importieren). Die Course Points vom Typ „Water" löst das
Gerät während der Navigation als Hinweis aus. Die GPX-Variante funktioniert dort
auch, zeigt die Punkte aber je nach Modell nur auf der Karte, ohne Alarm.

**Wahoo / komoot / OsmAnd:** GPX genügt.

## Grenzen

- Die Daten sind nur so gut wie OSM. `?`-Punkte (Brunnen, Quellen) sind nicht
  garantiert trinkbar; Friedhofs-Wasser ist Nutzwasser, meist aber Leitungswasser.
- Saisonal abgestellte Brunnen (Winter) erkennt OSM nur, wenn `seasonal=*` getaggt
  ist – steht dann in der `<desc>`.
- Der Wegpunkt liegt an der echten OSM-Position, nicht auf der Route; der Abstand
  steht im Namen der Beschreibung.
