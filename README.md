# water_gpx

Trägt Wasserstellen aus OpenStreetMap als Wegpunkte in eine GPX-Strecke ein –
damit Uhr bzw. Radcomputer unterwegs meldet, wenn eine Wasserstelle kommt.

Zwei Oberflächen, eine Logik ([`api/_core.py`](api/_core.py)):

- **Web-App** – GPX hochladen, Ergebnis auf der Karte ansehen, GPX/TCX laden.
  Läuft auf dem Gratis-Tarif von Vercel.
- **CLI** – `python water_gpx.py tour.gpx --tcx`, auch für viele Dateien auf einmal.

## Web-App auf Vercel deployen

Vorbereitung: Repo zu GitHub pushen (oder direkt die Vercel-CLI benutzen).

```bash
npm i -g vercel
vercel
```

Beim Import in Vercel nichts einstellen: kein Framework („Other"), kein
Build-Command. Vercel erkennt

| Pfad | Rolle |
| --- | --- |
| `public/index.html` | Oberfläche (statisch, kein Build) |
| `api/process.py` | Python-Serverless-Function `POST /api/process` |
| `api/_core.py` | gemeinsame Logik (Unterstrich ⇒ keine eigene Route) |
| `requirements.txt` | `requests` |
| `vercel.json` | 60 s Laufzeit, 1 GB RAM für die Function |

Danach steht die App unter `https://<projekt>.vercel.app`. Kosten: keine –
statische Dateien und Function-Aufrufe liegen im Hobby-Kontingent, es gibt
keine Datenbank und keinen API-Key.

Lokal testen ohne Vercel-CLI:

```bash
pip install requests
python dev_server.py
```

→ <http://localhost:8000>, bildet dasselbe Routing nach.

### Grenzen der Serverless-Variante

- **4 MB pro Upload** (Vercel-Limit für den Request-Body) und max. 20.000
  Trackpunkte. Das reicht für ~1000 km Strecke; sonst die CLI nehmen.
- **60 Sekunden pro Anfrage.** Die Overpass-Abfragen laufen deshalb parallel
  und mit kurzem Timeout. Sehr lange Strecken oder eine ausgelastete
  Overpass-API können in einen Fehler laufen – dann einfach nochmal drücken.
- **Kein dauerhafter Cache.** `/tmp` überlebt nur, solange die Function warm
  ist; die CLI cached dagegen in `.water_cache/`.
- Hochgeladene Dateien werden nur im Speicher verarbeitet und nicht abgelegt.

## CLI

```bash
pip install requests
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

In der Web-App unter „Einstellungen", auf der Kommandozeile als Flags:

| Option | Standard | Bedeutung |
| --- | --- | --- |
| `-r, --radius` | `150` | max. Abstand von der Route in Metern |
| `-g, --min-gap` | `2.0` | Mindestabstand zwischen Wegpunkten in km. `0` = jede Stelle (in Wien sonst 70+ Brunnen) |
| `--max-points` | `100` | Obergrenze; Garmin-Kurse vertragen je nach Gerät ~100–200 Course Points |
| `--name-style` | `full` | `full` = „W 24,7km Trinkbrunnen", `km` = „W 24,7 km", `nr` = „W3 24,7km" |
| `--sources` | `water,cemetery` | siehe Tabelle oben |
| `--merge` | `40` | Treffer im Umkreis von X m gelten als eine Stelle |
| `--speed` | `22` | angenommene km/h, falls die GPX keine Zeitstempel hat (nur für TCX nötig) |
| `--no-cache` | – | Overpass-Antworten nicht in `.water_cache/` zwischenspeichern (nur CLI) |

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

## API

Die Function lässt sich auch direkt ansprechen:

```bash
curl -X POST https://<projekt>.vercel.app/api/process \
  -H "Content-Type: application/json" \
  -d "{\"filename\":\"tour.gpx\",\"gpx\":\"<gpx ...>\",\"options\":{\"tcx\":true}}"
```

Antwort: `{"ok":true,"stats":{…},"points":[…],"track":[[lat,lon],…],"files":{"gpx":{"filename","content"},"tcx":{…}}}`.
Fehler kommen als `{"ok":false,"error":"…"}` mit Status 400/413/500.
`GET /api/process` liefert die verfügbaren Quellen.

## Grenzen

- Die Daten sind nur so gut wie OSM. `?`-Punkte (Brunnen, Quellen) sind nicht
  garantiert trinkbar; Friedhofs-Wasser ist Nutzwasser, meist aber Leitungswasser.
- Saisonal abgestellte Brunnen (Winter) erkennt OSM nur, wenn `seasonal=*` getaggt
  ist – steht dann in der `<desc>`.
- Der Wegpunkt liegt an der echten OSM-Position, nicht auf der Route; der Abstand
  steht im Namen der Beschreibung.
