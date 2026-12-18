<!--
SPDX-FileCopyrightText: Frederik Eickenbusch

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Grafana-Dashboards lokal bearbeiten

Die Grafana auf der Gruppen-VM lädt ihre Dashboards aus dem Repository (Provisioning, nur
lesen). Änderungen in ihrer Oberfläche lassen sich nicht speichern und sind nicht versioniert.
Um ein Dashboard zu ändern, startet ihr Grafana auf dem eigenen Rechner gegen die Datenbank der
VM, bearbeitet dort und exportiert das JSON ins Repository.

```text
eigener Rechner                            Gruppen-VM
Grafana (Docker) ── SSH-Tunnel ──────────> Datenbank (Gruppenzugang, nur lesen)
     │
     └── lädt und exportiert die Dashboard-JSONs in diesem Repository
```

## Was ihr von der VM braucht

Alles steht in [README.md](README.md):

| Was | Wo |
|---|---|
| Hostname der VM und SSH-Zugang | Abschnitt „Die Gruppen-VM“ |
| Zugangsdatei der Gruppe | „Zugangsdaten der Gruppe“ nennt die Datei, die ihr `source`t |
| Datenbank: Host, Port, Name, Nutzer, Passwort | Variablen `PGHOST`, `PGPORT`, `PGDATABASE`, `PGUSER`, `PGPASSWORD` in dieser Datei |

Werte (ohne Passwort) auf der VM anzeigen:

```bash
source <Zugangsdatei der Gruppe>
echo "$PGHOST $PGPORT $PGDATABASE $PGUSER"
```

## Was ihr aus dem Repository braucht

| Was | Wo |
|---|---|
| Grafana-Version und Plugins | Service `grafana` in `deploy/compose.yml` (`image`, `GF_PLUGINS_PREINSTALL`) |
| Dashboards | `deploy/data/provisioning/grafana/dashboards/` (ein Unterordner pro Grafana-Ordner) |
| Lokale Datenquelle | `studierende/grafana/datasource.yml` (liest alle Werte aus der `.env`) |
| Lokaler Dashboard-Provider | `studierende/grafana/dashboardproviders.yml` (wie der vom Server, aber Speichern in der Oberfläche erlaubt) |

## Einrichten (einmalig)

```bash
cp studierende/grafana/.env.example studierende/grafana/.env
```

Die `.env` mit den Werten von der VM ausfüllen. Sie enthält das Gruppenpasswort und wird von git
ignoriert; sie gehört nie in einen Commit.

## Bei jeder Sitzung

1. Tunnel öffnen (Terminal offen lassen):

   ```bash
   ssh -N -L <lokaler Tunnel-Port>:<PGHOST>:<PGPORT> <VM>
   ```

2. Grafana im Wurzelverzeichnis des Repositorys starten:

   ```bash
   docker run --rm --name grafana-local -p 127.0.0.1:3000:3000 \
     --env-file studierende/grafana/.env \
     -v "$PWD/studierende/grafana/datasource.yml:/etc/grafana/provisioning/datasources/datasource.yml:ro" \
     -v "$PWD/studierende/grafana/dashboardproviders.yml:/etc/grafana/provisioning/dashboards/dashboardproviders.yml:ro" \
     -v "$PWD/deploy/data/provisioning/grafana/dashboards:/var/lib/grafana/dashboards:ro" \
     grafana/grafana-oss:<Version aus deploy/compose.yml>
   ```

   Unter Linux erreicht der Container den Tunnel nicht über `host.docker.internal`, weil
   `ssh -L` nur auf 127.0.0.1 lauscht. Dort `-p 127.0.0.1:3000:3000` durch
   `--network host -e GF_SERVER_HTTP_ADDR=127.0.0.1` ersetzen und in der `.env`
   `OEDS_DB_HOST=localhost` setzen.

3. <http://localhost:3000> öffnen, Login `admin` / `admin`. Die Aufforderung, das Passwort zu
   ändern, mit „Skip“ überspringen, sonst muss es auch im `curl` unten angepasst werden.

Alle Abfragen laufen durch den Tunnel. Große Tabellen (`entsoe_files`) immer nach Zeit und Gebiet
filtern.

Grafana startet bei jedem Mal frisch aus den Dateien im Repository (`--rm`). Was ihr nur in
Grafana gespeichert, aber nicht exportiert habt, ist nach dem Beenden weg.

Die lokale Grafana zeigt die Dashboards eures Branches. Die Grafana der VM zeigt den zuletzt
deployten Stand von `main` (siehe „Auf die VM bringen“); Unterschiede zwischen beiden sind daher
normal.

## Dashboard ins Repository speichern

1. Dashboard in der Oberfläche bearbeiten und **in Grafana speichern**.
2. Den gespeicherten Stand über die API in die Datei exportieren, aus der das Dashboard kommt
   (die `uid` steht in der URL, `/d/<uid>/...`):

   ```bash
   curl -s -u admin:admin localhost:3000/api/dashboards/uid/<uid> \
     | jq '.dashboard | .id = null' > deploy/data/provisioning/grafana/dashboards/<Ordner>/<Name>.json
   ```

3. Vor dem Commit `git diff` prüfen. Beim ersten Export eines bestehenden Dashboards ändert
   Grafana die Reihenfolge der Schlüssel im JSON; der Diff ist dann größer als die eigentliche
   Änderung.

Die laufende Grafana liest geänderte Dateien nicht neu ein. Um den Stand aus dem Repository zu
sehen, Grafana beenden (`docker stop grafana-local`) und neu starten.

Ein **neues Dashboard** in der Oberfläche anlegen, ihm in den Einstellungen eine feste, eindeutige
`uid` geben, speichern und genauso in einen Unterordner von
`deploy/data/provisioning/grafana/dashboards/` exportieren. Der Unterordner wird zum
Grafana-Ordner.

## Auf die VM bringen

Die Grafana der VM liest ihre Dashboards aus `/open_energy_data_server/repo/`. Das ist eine Kopie
des Repositorys (ohne `.git`) vom letzten Update des Servers, nicht `/srv/oeds-gruppe/oeds-kit`
und nicht der Branch `studierende`. Das Update holt `main` und wird nur von der Betreuung
ausgeführt.

Ein Dashboard kommt also in drei Schritten auf die VM:

1. Committen und einen Pull Request nach `studierende` öffnen, wie in [README.md](README.md)
   („Arbeiten mit Git“) beschrieben.
2. Die Betreuung übernimmt den Stand nach `main`.
3. Die Betreuung führt das Update des Servers aus.

Erst danach zeigt die Grafana der VM das Dashboard; an der VM selbst ändern wir nichts. Welche
Dashboards auf der VM von `studierende` abweichen, zeigt auf der VM (nur lesen):

```bash
diff -rq /open_energy_data_server/repo/deploy/data/provisioning/grafana/dashboards \
         /srv/oeds-gruppe/oeds-kit/deploy/data/provisioning/grafana/dashboards
```
