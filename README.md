# Home TV

Eine automatisch aktualisierte M3U-Playlist aus drei öffentlichen IPTV-org-Quellen. Sie enthält nur zwei Gruppen: **Favorites** und **All Channels A-Z**. Favoriten werden absichtlich zusätzlich in der A–Z-Gruppe ausgegeben; die Quelldaten selbst werden vorher dedupliziert.

## Playlist-Adresse

Nach Aktivierung von GitHub Pages:

`https://stefan2206.github.io/home-tv/home-tv.m3u`

## Enthaltene Funktionen

- Quellen: `countries/de.m3u`, `languages/deu.m3u`, `index.category.m3u`
- Favoriten: RTL, RTL2, RTLup, SAT.1, VOX, ARD, ZDF, ProSieben, n-tv, WELT, TLC, HSE, HGTV, sixx, ARTE
- Auswahl je Sender: 1080p, dann 720p, dann andere verfügbare Auflösungen
- Deduplizierung anhand `tvg-id` (ohne Qualitäts-Suffix), ersatzweise normalisierter Name
- Erhalt von `tvg-id`, Logos, EPG-Kopfzeilen, User-Agent/Referrer-Attributen und M3U-Direktiven
- Täglicher Lauf um 03:17 UTC (07:17 Dubai)
- Atomisches Schreiben: Bei Download-, Parsing- oder Plausibilitätsfehler bleibt `home-tv.m3u` unverändert
- `status.json` dokumentiert Quellen, Zähler, gefundene/fehlende Favoriten und Fehler
- Keine Aufnahmefunktion, Konten, Passwörter, Tokens oder privaten IPTV-Zugänge

## Einmalige Einrichtung

1. ZIP herunterladen und entpacken.
2. Im Repository `Stefan2206/home-tv` auf **Add file → Upload files** gehen.
3. Den **Inhalt** des entpackten Ordners hochladen, einschließlich des versteckten Ordners `.github` (nicht den äußeren Ordner selbst).
4. Commit-Nachricht eingeben und direkt nach `main` committen.
5. Unter **Actions** den Workflow **Update Home TV playlist** öffnen und **Run workflow** wählen.
6. Nach grünem Lauf unter **Settings → Pages → Build and deployment** als Quelle **Deploy from a branch**, Branch **main**, Ordner **/(root)** wählen und speichern.
7. Nach einigen Minuten die oben angegebene Playlist-Adresse in IPTVX als eine neue Playlist eintragen. Erst nach erfolgreichem Test die drei alten Playlists entfernen.

Hinweis: GitHub zeigt versteckte Ordner beim Dateiauswahldialog eventuell nicht. Auf macOS blendet `Cmd`+`Shift`+`.` versteckte Dateien ein. Alternativ den gesamten entpackten Inhalt per Drag-and-drop in die Upload-Fläche ziehen und kontrollieren, dass `.github/workflows/update-playlist.yml` in der Dateiliste erscheint.

## Status lesen

`status.json` hat bei Erfolg `"status": "ok"`. Unter `favorites_missing` stehen Wunschsender, für die die drei Quellen aktuell keinen passenden öffentlichen Eintrag liefern. Es werden keine inoffiziellen Ersatz-URLs erfunden.

Bei Fehlern wird `"status": "failed"` geschrieben. Die letzte gute Playlist bleibt bestehen. Der Actions-Lauf wird trotzdem rot markiert, damit der Fehler sichtbar ist.

## Cloud- und Verfügbarkeitsgrenzen

GitHub Actions prüft, ob Quellen heruntergeladen, gelesen und sinnvoll verarbeitet werden können. Es prüft **nicht**, ob jeder Livestream auf einem bestimmten Gerät, in Dubai oder hinter einem VPN tatsächlich abspielbar ist. Geo-Blocking, kurzlebige Tokens, Senderwartung, CDN-Regeln, Netzprovider und IPTVX-Kompatibilität können sich jederzeit ändern.

Die Quellen werden von IPTV-org als öffentlich erreichbare Links gesammelt. Dieses Projekt hostet oder restreamt keine Videos. Die bloße technische Erreichbarkeit beweist jedoch keine Senderechte. Vor Nutzung sind die Bedingungen des jeweiligen Senders und die Rechtslage am Nutzungsort zu beachten. Ein Link wird bei Zweifeln in `config.json` nicht ergänzt.

## Lokaler Test (optional)

```bash
python3 -m unittest discover -s tests -v
python3 src/build_playlist.py
```

Es werden keine zusätzlichen Python-Pakete benötigt.
