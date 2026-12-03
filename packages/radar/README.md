<!--
SPDX-FileCopyrightText: Frederik Eickenbusch

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Energy Radar

SQL views of the Energy Radar team project. 

| File                             | Content |
|----------------------------------| --- |
| `lng_import_utilisation/gas.sql` | gas indicators |

Apply a file to the database on the VM:

```bash
ssh oeds 'source /etc/oeds-gruppe.env; psql -v ON_ERROR_STOP=1' < packages/radar/sql/lng_import_utilisation.sql
```
