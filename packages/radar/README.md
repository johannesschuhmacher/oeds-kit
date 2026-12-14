<!--
SPDX-FileCopyrightText: Frederik Eickenbusch

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Energy Radar

SQL views and forecasts of the Energy Radar team project.
Not automatically applied yet.
| File                             | Content |
|----------------------------------| --- |
| `sql/lng_import_utilisation.sql` | `radar.v_lng_utilisation`: LNG terminal utilisation from GIE ALSI (`radar_gie.daily_inventory`) |
| `sql/storage_seasonal.sql`       | `radar.v_storage_seasonal`: AGSI fill level vs. median of the same calendar day in the 10 previous years (#76) |

Apply a file to the database on the VM:

```bash
ssh oeds 'source /etc/oeds-gruppe.env; psql -v ON_ERROR_STOP=1' < packages/radar/sql/lng_import_utilisation.sql
```
