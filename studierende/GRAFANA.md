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
| Dashboard-Provider | `deploy/data/provisioning/grafana/dashboardproviders/` |
| Dashboards | `deploy/data/provisioning/grafana/dashboards/` (ein Unterordner pro Grafana-Ordner) |
| Lokale Datenquelle | `studierende/grafana/datasource.yml` (liest alle Werte aus der `.env`) |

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
   docker run --rm -p 3000:3000 \
     --env-file studierende/grafana/.env \
     -v "$PWD/studierende/grafana/datasource.yml:/etc/grafana/provisioning/datasources/datasource.yml:ro" \
     -v "$PWD/deploy/data/provisioning/grafana/dashboardproviders:/etc/grafana/provisioning/dashboards:ro" \
     -v "$PWD/deploy/data/provisioning/grafana/dashboards:/var/lib/grafana/dashboards:ro" \
     grafana/grafana-oss:<Version aus deploy/compose.yml>
   ```

3. <http://localhost:3000> öffnen (erster Login `admin` / `admin`).

Alle Abfragen laufen durch den Tunnel. Große Tabellen (`entsoe_files`) immer nach Zeit und Gebiet
filtern.

## Dashboard ins Repository speichern

Provisionierte Dashboards lassen sich in der Oberfläche nicht speichern. Bearbeiten und dann den
aktuellen Stand über die API in die Datei exportieren, aus der das Dashboard kommt (die `uid`
steht in der URL, `/d/<uid>/...`):

```bash
curl -s -u admin:admin localhost:3000/api/dashboards/uid/<uid> \
  | jq '.dashboard | .id = null' > deploy/data/provisioning/grafana/dashboards/<Ordner>/<Name>.json
```

Grafana lädt die Datei nach wenigen Sekunden neu. Vor dem Commit `git diff` prüfen.

Ein **neues Dashboard** in der Oberfläche anlegen, einmal in Grafana speichern und dann genauso
in einen Unterordner von `deploy/data/provisioning/grafana/dashboards/` exportieren. Gebt ihm
eine feste, eindeutige `uid`.

## Auf die VM bringen

Committen und einen Pull Request öffnen, wie in [README.md](README.md) („Arbeiten mit Git“)
beschrieben. Die Grafana der VM zeigt das Dashboard, sobald die Betreuung den gemergten Stand
deployt hat; an der VM selbst ändern wir nichts.
