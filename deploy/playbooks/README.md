<!--
SPDX-FileCopyrightText: Johannes Schuhmacher

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Operations

For the installation, see [the deployment README](../README.md). For a clean
VM test, follow [the step-by-step test guide](../docs/testing.md).

Ansible runs on the OEDS VM itself: run the commands below from this
directory on the VM. `inventory.yml` (named in `ansible.cfg`) has the single
host `localhost` with a local connection, sudo and the current user. `-K`
asks for the sudo password; for automation, use
`--become-password-file /path/to/file` (mode `600`) instead.

```bash
export ANSIBLE_CONFIG=ansible.cfg
ansible-galaxy collection install -r requirements.yml
ansible oeds -m ping
```

The defaults of all playbooks, with comments, are in `group_vars/all.yml`. To
change one for a host, set it in `group_vars/oeds.yml` (ignored by Git) or
with `-e`. For installer runs, that file belongs in the installer's clone
(`$HOME/oeds-modular-git-install/oeds-kit/deploy/playbooks/group_vars/`);
leave the committed files unchanged, because the installer refuses a clone
with local changes.

The automated host preparation targets CentOS Stream and Fedora (Docker CE from
the repository of the distribution; EPEL and CRB only on CentOS) and sets
SELinux to permissive mode. Review this host-wide security change with your administrator.
Ubuntu host setup has not been verified. Docker access grants host-level control;
only trusted operators should join the `docker` group.

## Update without losing settings

Re-run the installer with the options of the installation; it fetches the
requested revision (`--ref`, default `main`) into its clone. `--backup` dumps
the database first.

```bash
bash deploy/tools/oeds_clean_install_from_git.sh --crawler-env-file "$HOME/crawler.env"
```

Or check out the new revision of oeds-kit outside the installed `repo/`
directory (for example `$HOME/oeds-kit`) and run, from this directory:

```bash
ansible-playbook -K oeds-install-crawlers.yml -e oeds_repo_local_src="$HOME/oeds-kit"
```

For private forks, use your Git credential helper or the installer's
temporary `GIT_ASKPASS` token mechanism. Never embed credentials in clone URLs.

Install and update are the same run of `oeds-deploy.yml`, which
`oeds-install-crawlers.yml` imports together with the smoke test and the
post-processing SQL. The source is the checkout at `oeds_repo_local_src` on
the VM, copied as it is (including uncommitted changes, without `.git`).

1. The new source is copied to `repo.next/` and the crawler image is built
   and missing service images pulled there, while the running services continue.
   If the build fails, the build cache is cleared and the build repeated once;
   a second failure stops the update with the old services still running.
2. With `-e oeds_backup_before_update=true` (installer: `--backup`) the
   database is dumped (`pg_dump -Fc` plus the globals) into
   `/home/oeds/backups/<timestamp>/` (`oeds_backup_dir`); only the newest
   `oeds_backup_keep` (default 3) directories are kept. The dump is off by
   default because it takes over 30 minutes for a 140-GB database and an
   update does not change the database.
3. The update waits up to `oeds_update_wait_for_crawls_minutes` (default 15)
   for running crawls, then moves `repo/` to `repo.prev/` and `repo.next/`
   to `repo/`.
4. `docker compose up -d --remove-orphans` replaces only the containers whose
   image or settings changed; Grafana and pgAdmin are recreated because they
   mount files from `repo/`. PostgreSQL keeps running unless its image changed.
   `repo.prev/` is removed afterwards.

Crawler settings, Compose passwords/ports and Docker volumes are preserved.
Docker itself is installed and configured by `oeds-install-host-prep.yml`,
which the installer runs first unless `--skip-host-prep` is given;
`oeds-install-crawlers.yml` expects Docker to be there.
`ansible-playbook -K oeds-packages.yml -e oeds_package_state=latest`
also updates the Docker packages; normal runs leave them alone. PostgreSQL
major version changes require a separate migration (`oeds-db-migrate.yml`),
not an ordinary update.

The crawler image installs exactly the root `uv.lock` (`uv sync --frozen`).
When a package changes its dependencies or the `oeds` revision in the root
`pyproject.toml` moves, run `uv lock` and commit the lock in the same change.

## Backup and restore

```bash
ansible-playbook -K oeds-db-backup.yml
ansible-playbook -K oeds-db-migrate.yml \
  -e oeds_apply_cutover=false
```

The first command stores a private logical backup and runtime settings under
`/home/oeds/backups/<timestamp>` (`oeds_backup_dir`), the same directory the
update backups use, so it is subject to the same `oeds_backup_keep` pruning.
The second restores into a separate staging database on port 6543. Compare
row counts and query results before continuing.
The port is bound to localhost. The target bootstrap administrator must match
the source bootstrap role (normally `opendata`); role ownership and grants are
restored from the private globals dump.

For an approved migration, rerun with `oeds_apply_cutover=true` and
`oeds_enable_crawlers_after_cutover=true`. The old database directory is retained
under the backup path printed by Ansible. Cutover stops the scheduler and admin
before taking its backup. Stop any external writers yourself first. If restore
fails, inspect the error before restarting those services. Rollback uses that directory:

```bash
ansible-playbook -K oeds-db-rollback.yml \
  -e oeds_rollback_source_dir=/absolute/path/to/postgres-home-pre-cutover \
  -e oeds_enable_crawlers_after_rollback=true
```

For a major-version rollback, also restore the compatible database image in
Compose. Do not start a newer image against an older major-version data directory.
Migration, cutover and rollback are administrator operations, not first-install steps.

## Stop or remove OEDS

```bash
ansible-playbook -K oeds-uninstall.yml
```

This stops and removes OEDS containers/networks, preserving database volumes,
source, runtime settings and backups. Docker and host-level settings remain.
Use the explicit reset command in the test guide to destroy data as well.
Optional flags `oeds_uninstall_remove_backups=true` (removes `oeds_backup_dir`
and the migration backups in `/open_energy_data_server/backups`) and
`oeds_uninstall_remove_images=true` are deliberately not enabled by default.

## Credentials and permissions

Crawler API keys belong in `runtime/crawler/.env`. Service passwords and port
overrides belong in the installed `repo/deploy/.env`. Ansible protects
both with group `docker` and mode `0640`; `repo/deploy/.env` belongs to root.
Both crawler containers run as UID 1000; `runtime/crawler/.env` (the admin UI
writes it), the runtime config file and the data/log/admin-state directories are
owned by that UID (group `docker`, not world-writable), and every update
re-applies this ownership, recursively for `logs/`. Keep the admin port behind
SSH or authenticated access.

The password rotation feature requires the Bitwarden `bw` CLI on the VM
and `BW_CLIENTID`, `BW_CLIENTSECRET`, `BW_PASSWORD` in the environment of the
shell that runs Ansible.
Set `BW_SERVER_URL` for a self-hosted vault. It rotates database, readonly,
Grafana and pgAdmin passwords, verifies services and stores credentials in
Bitwarden. It attempts rollback on failure.
For Vaultwarden use Bitwarden CLI 2026.8.0 or older: from 2026.9.0 `bw unlock`
fails with a 404 on the user key id backfill (Vaultwarden issues #7750, #7820).

```bash
ansible-playbook -K oeds-rotate-passwords.yml \
  -e oeds_rotation_deployment_name=intern-test \
  -e oeds_rotation_access_host=iip-vm-oeds-intern-test.iip.kit.edu
```

Both default to the inventory host name `localhost`. The deployment name
selects the Bitwarden folder `OEDS/<name>`; the access host is used in the
service URLs stored with the credentials.

Use `-e oeds_rotation_dry_run=true` for a preview. Direct host invocation is
`python3 oeds_ops/password_rotation.py --dry-run` from `repo/deploy`. Real Bitwarden writes require
separate vault credentials and are not covered by fixture tests.

## Status email

The optional `oeds_mail` Ansible callback uses `OEDS_EMAIL_MAILHOST`,
`OEDS_EMAIL_FROMADDR` and comma-separated `OEDS_EMAIL_TOADDRS`. Dedicated
`OEDS_ANSIBLE_EMAIL_*` settings override crawler mail settings. For authenticated
SMTP, set `OEDS_ANSIBLE_EMAIL_USERNAME`, `OEDS_ANSIBLE_EMAIL_PASSWORD` and
`OEDS_ANSIBLE_EMAIL_STARTTLS=true`. Identical messages are limited to one per
hour by default; `OEDS_ANSIBLE_EMAIL_RATE_LIMIT_SECONDS` changes this interval.

Test without sending mail using `OEDS_ANSIBLE_EMAIL_DRY_RUN=true` and
`OEDS_ANSIBLE_EMAIL_DRY_RUN_FILE=/tmp/oeds-status.eml`. Live delivery depends on
your SMTP service. Syntax errors before callback initialization cannot send mail.

## Playbooks

| File | Purpose |
| --- | --- |
| `oeds-install-host-prep.yml` | OS repositories, SELinux policy, Docker packages |
| `oeds-install-post.yml` | Post-processing SQL functions, safe to rerun |
| `oeds-install-radar.yml` | Energy Radar SQL (`packages/radar/sql/*.sql`) in file name order; a file whose source tables do not exist yet is skipped with a warning, any other SQL error fails the deploy after all files were tried; imported by `oeds-install-crawlers.yml` |
| `oeds-install-crawlers.yml` | Complete stack (database, Grafana, pgAdmin, PostgREST, scheduler and admin UI) on a prepared host, smoke test and post-processing SQL; also the update |
| `oeds-deploy.yml` | Stage, build, optional backup, switch; imported by `oeds-install-crawlers.yml` |
| `oeds-smoke-test.yml` | Service/database health checks, `oeds-crawl --list` and an offline crawler run in the built image |
| `oeds-db-backup.yml`, `oeds-db-migrate.yml`, `oeds-db-rollback.yml` | Database recovery lifecycle |
| `oeds-rotate-passwords.yml` | Bitwarden-backed credential rotation |
| `oeds-uninstall.yml` | Conservative removal or explicitly confirmed reset |
