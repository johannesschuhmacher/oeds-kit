<!--
SPDX-FileCopyrightText: Johannes Schuhmacher

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Site dashboards

Grafana provisions this directory in addition to `../dashboards/`. It stays
empty in the repository. An installation that needs its own dashboards, for
example a public site that keeps the UIDs of links published elsewhere, sets

```
OEDS_GRAFANA_SITE_DASHBOARDS=/open_energy_data_server/runtime/grafana-site-dashboards
```

in `/open_energy_data_server/repo/deploy/.env` (updates keep this file) and puts
its dashboard JSON files there. Subdirectories become Grafana folders. A
dashboard here must not reuse a UID from `../dashboards/`.
