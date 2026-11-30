# Bike Route Lübeck
Prototyp mit Flask, Leaflet, OpenStreetMap, Nominatim, BRouter und SurfaceAI.

## Lokal starten
Python 3.11 empfohlen. Im Projektordner:

```sh
python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
python app.py
```
Öffne http://localhost:8000. Beim ersten Scan lädt der Server die Originalmodelle (Repository ca. 587 MB). Die Modelldateien und deren Abhängigkeiten wurden nicht live ausgeführt; bei Fehlern das Serverprotokoll und die Originalanforderungen unter https://huggingface.co/SurfaceAI/models-moved prüfen. Verwende nur vertrauenswürdige Modellquellen. Die Oberfläche benötigt Internet für Karten und Routing. Bilder werden nicht dauerhaft durch die App gespeichert. Fotografiere nur im Stillstand und vermeide erkennbare Personen/Kennzeichen.

## GitHub
ZIP entpacken, neues Repository anlegen, Dateien hochladen. Für die komplette App ist ein Python-Host nötig; GitHub Pages allein unterstützt das Backend nicht. Für öffentliches Hosting HTTPS, Produktions-WSGI-Server, Upload-/Anfragelimits und Nutzungsbedingungen der Kartendienste beachten. Keine API-Schlüssel im Repository speichern.

## Grenzen
Trekking und fastbike sind unterschiedliche BRouter-Profile, keine Garantie für die objektiv sicherste oder schnellste Route. Radweganteil wird nicht berechnet. Die externe Navigation kann eine andere Route berechnen. Die Skala 1–5 ist eine eigene Zuordnung bekannter Qualitätslabels, nicht ein Sicherheitswert; unbekannte Labels bleiben ohne Punktzahl. Die Modelle analysieren nur das einzelne Foto, nicht die gesamte Route. Keine Erkennung von Hindernissen oder Verkehrssicherheit. Keine Live-Integration von SurfaceAI in die Routenauswahl.

## Quellen
SurfaceAI, HTW Berlin: https://huggingface.co/SurfaceAI/models-moved — Kapp et al. (2025), StreetSurfaceVis, Scientific Data 12, 92, https://doi.org/10.1038/s41597-024-04295-9 .
OpenStreetMap contributors, Leaflet, Nominatim, BRouter.
