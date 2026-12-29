# Nesono infrastructure

This repository manages self-hosted services on Hetzner servers running Ubuntu,
using Ansible and Docker Compose. Server instances alternate between the names
`blue` and `green` during migrations; these names identify instances rather
than a permanent server. The current instance is `green`, running Ubuntu
22.04.5 LTS, and is configured in [production/hosts](production/hosts).
The commands below use the current `green_nesono.yml` playbook. Routine changes
are made in this repository and copied to the server by Ansible.

## Local checks

Run `prek run --all-files` from the repository root to reproduce the CI
checks. The [workflow](.github/workflows/linting.yml) pins prek and uses the
hooks in `.pre-commit-config.yaml`. CI fetches the collections from upstream
Git tags and runs Ansible lint offline. Local runs use the default Ansible
lint configuration and may contact Galaxy to install missing collections.
To run them on staged files before each commit, use `prek install`.

## Current services

The service definitions, image tags, mounts, networks, and secrets are in
[roles/compose/files/docker-compose.yaml](roles/compose/files/docker-compose.yaml).

| Area | Services |
| --- | --- |
| HTTPS and certificates | Nginx, docker-gen, acme-companion |
| Mail | Postfix with integrated spam/signing milters, Dovecot, PostfixAdmin, Roundcube, MySQL, PostgreSQL |
| Cloud | Two Nextcloud instances, each with MariaDB and Redis |
| Websites and Git | WordPress with MySQL, static Nginx sites, Gitea with PostgreSQL |
| Monitoring | Prometheus, Grafana, Loki, Alloy, node_exporter, postfix_exporter |
| Host protection and backups | Fail2ban, Borgmatic |

The `mail_nesono_com` HTTP service requests certificates for the mail hostnames.
Postfix and Dovecot mount the resulting certificates. Postfix runs SpamAssassin, OpenDKIM, and
OpenDMARC in its own image and connects to Rspamd over the `mail_external` bridge.

## Configuration and persistent data

| Location | Purpose |
| --- | --- |
| `roles/compose/files/` | Version-controlled Compose file and service configuration |
| `roles/compose/templates/dovecot/` | SQL configuration rendered with local secrets |
| `secrets/secret_*.txt` on the Ansible controller | Deployment credentials; excluded from Git |
| `/svc/volumes/docker-compose/docker-compose.yaml` | Deployed Compose file |
| `/svc/volumes/` | Persistent application data and service configuration |
| `/svc/volumes/php/security.ini` | PHP settings shared by PostfixAdmin, Roundcube, and WordPress |
| `/svc/volumes/acme/certs/` | Managed TLS certificates |
| `/var/docker_compose_secrets/` | Secret files mounted into containers under `/run/secrets/` |
| `/usr/local/sbin/nightly-maintenance.sh` | Host command for cold backups and Compose image updates |

Named Compose volumes mostly bind to directories under `/svc/volumes`.
Changing or recreating a container is separate from deleting its persistent
data. The mail store uses UID 3000 and GID 8; keep these consistent with the
custom Postfix image and Dovecot userdb configuration.

Host-local settings also matter: root's crontab, SSH access, host mail
notifications, and the installed operating system are not fully described by
the Compose file. Root's host crontab is managed separately by `host_crontab.yml`.

## Bootstrap a Hetzner server with installimage

Use Hetzner's Rescue System and
[installimage](https://docs.hetzner.com/robot/dedicated-server/operating-systems/installimage/)
to install the host operating system before provisioning it with Ansible.

1. Log in to Hetzner Robot and activate the Linux Rescue System for the server.
2. Reboot the server into Rescue using Robot's reset controls.
3. Connect as `root@<server-ip>` using the Rescue credentials.
4. Select an Ubuntu image with `installimage` and adapt its configuration for
   the server's disks and hostname.

The RAID-1/Btrfs layout used by this setup is shown below. Replace the drive
paths, hostname, and `IMAGE` path with values for the target server and the
Ubuntu image available in Rescue. Installation erases the selected drives.

```sh
cat > installimage.conf <<'CONFIG'
DRIVE1 /dev/sda
DRIVE2 /dev/sdb
SWRAID 1
SWRAIDLEVEL 1
HOSTNAME green.<example.com>
PART   btrfs.raid    btrfs    all
SUBVOL btrfs.raid    @        /
SUBVOL btrfs.raid    @var     /var
SUBVOL btrfs.raid    @svc     /svc
SUBVOL btrfs.raid    @tmp     /tmp
IMAGE <full-path-to-ubuntu-image.tar.gz>
CONFIG
```

After reviewing the configuration, run the installation in the Rescue shell:

```sh
installimage -a -c installimage.conf
```

Once installation finishes, reboot into the installed system. Confirm SSH
access and update `production/hosts` if the server address changed, then use
the Ansible roles below to provision the host, Docker, and Compose services.
Restore the host-local crontab and backup access as part of rebuilding a server.

## Provision and deploy from the local checkout

Run Ansible on the controller, from the repository root. First install the
required collections and check the playbook syntax:

```sh
ansible-galaxy collection install -r requirements.yml
ansible-playbook -i production/hosts green_nesono.yml --syntax-check
```

### Initial server provisioning

After `installimage`, prepare the local secrets described below and review the
host-specific settings. Run the full playbook without a tag filter:

```sh
ansible-playbook -i production/hosts green_nesono.yml
```

This runs the `common`, `docker`, and `compose` roles in that order, including
the provisioning and deployment tasks in the Compose role. Tasks explicitly
tagged `never`, such as Docker package removal, remain excluded by default.

The `provision` tag is a task filter, not an automatic prerequisite for
`hot_compose`. Running only `--tags provision` does not install the complete
host setup or start the services.

### Routine deployment to an existing server

On an existing server, complete the [one-time mount migration](#one-time-mount-migration)
before the first `hot_compose` run with this layout. Then apply service configuration changes with:

```sh
ansible-playbook -i production/hosts green_nesono.yml --tags hot_compose
```

Use a checkout containing the latest merged changes. Deploying an older PR
branch can revert unrelated service images and settings.

The `hot_compose` tasks copy the Compose file and selected service configuration,
render the Dovecot SQL files, and run `docker compose up --wait --remove-orphans`
on the server. They reconcile the whole Compose project, not just the service
edited in the current change. They also require the local mail database secret
files used by the Dovecot templates.

Deployment does not explicitly pull every image. Pulling updated images under
existing tags is a separate operation, also performed by the host's scheduled
update command.

| Tag | Scope |
| --- | --- |
| `hot_compose` | Routine configuration and Compose deployment |
| `static_sites` | Publish all four static sites without reconciling Compose |
| `provision` | Initial directories, secret copies, and selected configuration; does not include all deployment tasks |
| `compose` | The entire Compose role, including provisioning tasks |

The `common` and `docker` roles configure the host and Docker installation.
Full provisioning includes host-specific filesystem quotas, ownership changes,
and possible service restarts. Review those tasks before using them to provision
the freshly installed server or rebuild the existing installation.

### Static sites

Use `static_sites` for all four sites or select one tag. The first three
also run during `hot_compose`. Site tags alone never restart containers.

| Site and source | Tag and Compose service |
| --- | --- |
| [the.issing.link](roles/compose/files/the.issing.link) | `the_issing_link` |
| [katja.issing.link](roles/compose/files/katja.issing.link) | `katja_issing_link` |
| [mail.nesono.com](roles/compose/files/mail.nesono.com) | `mail_nesono_com` |
| [www.nesono.com](#wwwnesonocom) | `www_nesono_com` |

Install the pinned collections with `ansible-galaxy collection install -r requirements.yml`.
Use Python 3.9+ and rsync on both machines, production root SSH access with a
verified host key, and the [Hugo prerequisites](#wwwnesonocom) for www.
From the repository root, preview the selected sites first. Check mode rebuilds
local Hugo output and compares file names and contents without writing releases
on the server. Review local source changes and stop on unexpected results.

```sh
ansible-playbook -i production/hosts green_nesono.yml --tags static_sites --check --diff
```

To test locally with Docker running, run `bash tests/static_sites.sh` from
the repository root. It uses temporary web roots and a disposable Nginx
container. It deploys edits to a copy of the.issing.link, rejects a missing
stylesheet, verifies a third release and checks rollback over HTTP.

**Production.** Back up the current sites first. On the server, record the
current link for each migrated site before publishing. For example, run
`readlink /svc/volumes/static_sites/the.issing.link/html`. The following
command runs on the controller and publishes one site at a time. On an
unmigrated server it prepares the new roots for the migration below.

```sh
ansible-playbook -i production/hosts green_nesono.yml --tags static_sites
```

For each changed site Ansible transfers a fresh copy under
`/svc/volumes/static_sites/<hostname>/`. It validates the homepage and
referenced local assets and compares the staged files with the controller.
A relative `html` symlink switches atomically to the validated release.
Nginx sees that link inside a read-only parent mount. Files omitted from
the new release disappear from the served tree. Each successful switch keeps
the preceding release for rollback and prunes older managed releases for that
site. Keep backups outside these directories. A validation failure preserves
both releases. Sites already published in the same run stay updated.

After a switch, compare the homepage and assets over HTTPS. For example,
from the repository root run

```sh
curl -fsS https://the.issing.link/ | cmp - roles/compose/files/the.issing.link/index.html
curl -fsS https://the.issing.link/style.css | cmp - roles/compose/files/the.issing.link/style.css
```

If verification fails, stop deployments. In the affected site's directory
on the server, set `previous` to the relative directory name recorded above.
Confirm the release still exists and switch back. Verify the page and assets
again before resuming deployments. For the first migration use the saved
Compose configuration below instead.

```sh
test -f "$previous/index.html" && ln -s "$previous" html.rollback && mv -Tf html.rollback html
```

#### One-time mount migration

The old containers bind the document roots directly. Replacing a host link
cannot switch those mounts. Prepare all four releases first. Keep the old
`/svc/volumes/*_data` directories, named volumes and Compose configuration
until verification succeeds. Pause other Compose deployments during migration.

From the repository root, upload the new Compose file alongside the existing
one after reviewing the diff.

```sh
ansible -i production/hosts green -m ansible.builtin.copy -a 'src=roles/compose/files/docker-compose.yaml dest=/svc/volumes/docker-compose/sites.yaml mode=0644'
```

On the server, start with the.issing.link. Review the config and dry run.
Stop if another service would change or the release is missing.

```sh
cd /svc/volumes/docker-compose
cp -p docker-compose.yaml docker-compose.before-sites.yaml
docker compose -f sites.yaml config --quiet
test -s /svc/volumes/static_sites/the.issing.link/html/index.html
docker compose -f sites.yaml --dry-run up -d --no-deps the_issing_link
```

Recreate only this Nginx container. A brief interruption is possible.

```sh
docker compose -f sites.yaml up --wait --no-deps the_issing_link
```

Verify HTTPS before repeating for the other three services in the table.
After all pass, run `mv sites.yaml docker-compose.yaml` in the same server
directory. To undo migration, restore the saved Compose file and run
`docker compose up --wait --no-deps the_issing_link` for each migrated service,
substituting the service name. Verify the old pages before resuming automation.

### www.nesono.com

The [Hugo project](sites/www.nesono.com) was imported from
[nesono/hugo.www.nesono.com](https://github.com/nesono/hugo.www.nesono.com/tree/86b3f252c22480169a6bdb28d11b46453982b855).
Edit the source here. Commit `public/` with the source so reviewers can
inspect the output and CI can compare it against a clean build. Deployment
uses the current local source, including uncommitted changes. Review
`git status --short sites/www.nesono.com` before deploying. Ansible runs `build.sh` on the controller before every sync,
including `--check`. This replaces local `public/` even in check mode.
The server needs no Hugo installation.
The site uses [one SVG favicon](sites/www.nesono.com/static/favicon.svg)
for browser tabs and the web manifest. Devices requiring a PNG touch icon
may show a default icon instead.

From the repository root, use Hugo 0.170.0 and Go 1.25.4 or newer
with access to the PaperMod module on the first build. The build cleans
obsolete output, so keep hand-written files outside `public/`.

```sh
sites/www.nesono.com/build.sh
git status --short sites/www.nesono.com
git diff --stat sites/www.nesono.com
```

To preview at http://localhost:1313/ without overwriting the deployable
files in `public/`, run this from the repository root and stop with Ctrl+C.

```sh
hugo server --source sites/www.nesono.com --renderToMemory
```

Routine `hot_compose` runs skip the Hugo build and require an existing
release. Stop any disk-based preview before deploying. Follow the
[static site procedure](#static-sites) with `--tags www_nesono_com` and verify
the production output from the repository root.

```sh
curl -fsS https://www.nesono.com/ | cmp - sites/www.nesono.com/public/index.html
curl -fsS https://www.nesono.com/favicon.svg | cmp - sites/www.nesono.com/public/favicon.svg
```

### Secrets

Keep the required `secret_*.txt` files in the controller's `secrets/` directory.
The copy tasks in
[roles/compose/tasks/main.yaml](roles/compose/tasks/main.yaml) define the required
files and their ownership. The Compose file defines their container mounts.

Provisioning copies secrets to `/var/docker_compose_secrets`. Routine
`hot_compose` deployment does not refresh all secret files. Coordinate secret
changes with the relevant configuration and container recreation. Never commit
the secret files or generated SQL configuration containing passwords.

## Operate on the server

The server-side commands below assume you are logged in as root.

For the interactive commands below, define this shell helper on the server:

```sh
dc() {
  docker compose -f /svc/volumes/docker-compose/docker-compose.yaml "$@"
}
```

Use service names rather than generated container IDs:

```sh
dc ps -a
dc logs --tail 100 postfixadmin
dc exec dovecot doveconf -n
dc exec postfix postqueue -p
```

Postfix, Dovecot, Grafana, and Gitea send logs to the host's syslog. Check
`/var/log/syslog` for those services; container logs alone may not show the
relevant errors. Avoid sharing startup logs or generated configuration without
checking for credentials.

To pull and apply images from the deployed Compose file:

```sh
dc up -d --pull always
```

To restart just one existing service:

```sh
dc restart grafana
```

A restart does not apply a changed image, environment, or mount definition.
Use Compose `up` after deploying those changes. An `up --wait` failure can mean
a startup health check failed; inspect `dc ps -a` and the affected service's
health-check output before assuming the whole deployment failed.

## Host crontab

Inspect and edit the installed schedule on the server:

```sh
crontab -l
crontab -e
timedatectl
```

The host runs in `Europe/Berlin`. Root's crontab was checked on 2026-11-15.
The reference schedules nightly maintenance at 03:00, including the cold
backup and Compose image updates.
The installed Nextcloud commands now use `-T` and run as `www-data`. The installed Sunday mail jobs restart the
containers rather than reload certificates.

The corrected reference is [production/root.crontab](production/root.crontab).
It preserves the installed schedules and mail-container restarts, adds `-T`
and uses `www-data` with absolute Nextcloud script paths. Service commands take
shared nonblocking locks on the same file as the nightly maintenance script. It
waits for an exclusive lock until running jobs finish, then stops services;
lock contention does not make it skip the backup. It may start after 03:00.
Service jobs skip a run while maintenance holds the lock. A skipped Sunday index
job waits until its next scheduled run unless run manually.
The Borgmatic config file on disk is commented out, but its active container
crontab still contained the old live job on 2026-11-15. Restart `borg-backup`
and verify with `dc exec -T borg-backup crontab -l` before relying on the
new schedule alone.

The corrected host crontab and waiting backup script were installed with Ansible
on 2026-11-15. To apply future changes together:

```sh
ansible-playbook -i production/hosts host_crontab.yml
```

This dedicated playbook replaces root's entire crontab with the reference file
and preserves the previous contents at `/root/crontab.before-ansible` (with
Ansible backups on subsequent replacements). Keep additional host-specific jobs
in the reference before deploying.

The temporary [spam comparison job](#optional-hourly-collection) is an exception.
Its dedicated playbook manages `/etc/cron.d/rspamd-comparison` so enabling or
removing a time-limited evaluation never replaces the permanent root crontab.
Check this file separately when auditing host jobs.

The reference includes the following nightly maintenance entry:

```cron
0 3 * * * /usr/local/sbin/nightly-maintenance.sh >> /var/log/compose-backup.log 2>&1
```

These lines belong in root's user crontab, so they have no separate username
field. They are installed by `host_crontab.yml`. The interactive `dc` helper is not
available to cron.

The former Borgmatic in-container schedule is disabled in this checkout, as
described below. Avoid running deployments or manual service-management commands
during nightly maintenance.

## Backups

[Borgmatic configuration](roles/compose/files/borgmatic/config.yaml) backs up
`/svc/volumes`, mounted read-only at `/mnt/source`, to a Hetzner Storage Box over
SSH port 23. The configuration specifies retention and repository checks.
The passphrase and notification credentials come from Docker secrets.

The backup covers the mounted volume tree, subject to its configured
`one_file_system` boundary. It does not include the controller checkout, root's
crontab, or `/var/docker_compose_secrets`. Keep separate recoverable copies of
those settings and credentials.

### Disabled live-backup schedule

[Borgmatic's crontab](roles/compose/files/borgmatic/crontab.txt) has its former
daily 03:00 UTC live-backup job commented out. Deploy the updated file with
Ansible and restart `borg-backup` to reload its schedule. Until that change is
deployed, the server may still run the live backup, which does not stop
applications or databases.

From the server shell, list archives or run the configured backup:

```sh
dc exec -T borg-backup sh -ec 'export BORG_PASSPHRASE="$(cat "$BORG_PASSPHRASE_FILE")"; exec borgmatic list'
dc exec -T borg-backup sh -ec 'export BORG_PASSPHRASE="$(cat "$BORG_PASSPHRASE_FILE")"; exec borgmatic'
```

For an interactive backup-container shell:

```sh
dc exec borg-backup sh
export BORG_PASSPHRASE="$(cat "$BORG_PASSPHRASE_FILE")"
```

### Nightly maintenance

Install or update the script from the controller:

```sh
ansible-playbook -i production/hosts host_crontab.yml
```

Run it as root on the server, keeping the SSH connection open until it finishes:

```sh
/usr/local/sbin/nightly-maintenance.sh
```

The script stops currently running services except Borg, stopping applications
before databases. It aborts if a database was forcibly killed. Compose pulls all
images while Borg creates the archive. The pull writes to Docker's image store
while the stopped applications and databases leave their volumes idle. After
both operations succeed, Compose applies the images as it brings previously
running services back up. If the backup or pull fails, the script attempts to
start the existing containers. Websites, cloud services, and mail remain offline
until services restart.
After the restart attempt, the script emails the Borgmatic output, one-line
Docker stop and start results, and an image update table using the `borg-backup`
container's configured mail relay and recipient. The table uses short local image
IDs so it can show changes even when a tag stays the same. An empty new ID means
the image stayed the same. Failed Docker commands include their diagnostics. The subject
reports success or failure, and scheduled runs also write their output to
`/var/log/compose-backup.log`.

The host playbook installs the nightly schedule and removes the old Sunday image
update entry and retired backup script. Disable the old Borgmatic container
schedule before enabling the host job.

Schedule Borg pruning, compaction, and checks separately from nightly
maintenance. To run them manually after services have restarted:

```sh
dc exec -T borg-backup sh -ec 'export BORG_PASSPHRASE="$(cat "$BORG_PASSPHRASE_FILE")"; exec borgmatic prune compact check'
```

Restore database files with compatible database image versions and test the
restore procedure.

If a host crash or SIGKILL prevents cleanup, inspect service state and restart
the intended services with `dc start`. That command also starts services that
were deliberately stopped before the backup, so check before running it.

Storage Box connection details and retention live in the Borgmatic config.
Its SSH key is under `/svc/volumes/borgmatic/keys/`; access to a replacement
Storage Box must be authorized before relying on backups.

## Mail administration

- PostfixAdmin: `https://postfixadmin.nesono.com`
- Roundcube: `https://roundcube.nesono.com`
- IMAP: `imap.nesono.com:993` with TLS, or port 143 with STARTTLS.
- SMTP submission: `smtp.nesono.com:465` with TLS, or port 587 with STARTTLS.
- ManageSieve: `sieve.nesono.com:4190` with STARTTLS.
- Port 25 is also exposed for incoming server-to-server SMTP.

Postfix uses Dovecot's shared UNIX sockets for authentication and LMTP delivery.
Basic container health checks do not prove that mailbox authentication works.

New and changed PostfixAdmin passwords use Argon2id. Legacy MD5-CRYPT hashes
remain supported by `auth_allow_weak_schemes = yes` until the remaining accounts
are migrated. Keep the explicit scheme prefixes on stored hashes; changing the
default does not rehash existing passwords. Disable weak schemes only when no
accounts still require them.

For an initial PostfixAdmin administrator, use its `setup.php` page and the
setup-password hash from `secrets/secret_postfixadmin_setup_password.txt`.
Existing installations do not need to repeat setup on every deployment.

### Check Rspamd

Postfix sends inbound SMTP mail to Rspamd before its local milters. Rspamd
adds `X-Spamd-Result` with the score and matching rules to external mail, plus
`X-Rspamd-Server`, `X-Rspamd-Queue-Id`, and `X-Rspamd-Action`. These headers are
independent of score-based rejection, greylisting, and spam tagging, which
remain disabled. In `[6.00 / nan]`, 6.00 is the score and `nan` means there is
no rejection threshold. Local and authenticated mail skip extended headers by default.
GTUBE handling is disabled in Rspamd so the existing SpamAssassin policy
still handles that test. Postfix accepts mail for further processing if the
Rspamd connection fails. No Rspamd ports are published on the host.

Run the provision tasks before first startup to create `/svc/volumes/rspamd_data`
with the image user’s UID and GID (11333). Borgmatic includes this directory in
its existing backup of `/svc/volumes`.

```sh
dc exec rspamd rspamadm configtest
dc exec postfix postconf smtpd_milters milter_default_action
dc logs --tail 100 rspamd
```

Look for `inet:rspamd:11332` followed by the three local sockets. After an
inbound delivery, match the message ID in the Rspamd logs to confirm scanning.
To roll back, revert the Compose changes and recreate Postfix before removing
the Rspamd service.

### Compare Rspamd and SpamAssassin

Run from the repository root with administrator SSH access. The default preview
streams the script to green, reads the previous 24 hours ending ten minutes ago,
and prints aggregate JSON. It installs nothing and never submits mail.
Use `--hours 6` for a shorter window (1–24 hours).

```sh
ssh green 'python3 -B - --hours 6' < roles/compose/files/rspamd/compare.py
```

Check `traffic.inbound`, `traffic.matched`, `matched_percent` and `gaps` first.
If traffic is expected but missing, or coverage is poor, investigate the log
sources before drawing conclusions. A Docker container replacement can remove
earlier Rspamd logs. The first observed scan hour includes the matching margin.
The host needs Python 3.10+, Docker Compose, the current and optionally previous
uncompressed syslog, and the same local timezone as rsyslog. Traditional
syslog timestamps lack a year and UTC offset. Avoid interpreting the repeated
hour at the autumn clock change.

The collector starts with Postfix SMTP queue assignments, excludes authenticated
submissions, and uses the queue ID and Message-ID to match Rspamd and Postfix
cleanup. It joins native spamd verdicts by Message-ID, ignoring duplicate
container forwarding. The five-minute tolerance either side of the assignment
allows for scan latency. Missing, ambiguous or reused identifiers can prevent
matching. Orphan events are counted separately from unmatched queue assignments.
End-of-message milter rejections include messages never delivered. The report
separates explicit DMARC rejections and leaves other causes unattributed.
Rejections before a queue ID exists are outside this comparison.

- For each candidate Rspamd cutoff (5, 10, 15), compare scores at or above the
  cutoff with spamd's spam verdict. These cutoffs do not change delivery.
  `both`, `neither`, `sa_only` and `rspamd_only` count matched messages.
  Absent counts are zero. Disagreement needs independent labels before it
  can establish a false positive or missed spam. A spam verdict alone does
  not establish SMTP rejection.
- Scores stay separate. SpamAssassin's result log uses rounded scores.
  Scan durations are engine timings in milliseconds. Hourly files contain
  percentiles. The summary weights means by sample count. `resources_now`
  samples Docker CPU and memory at collection time. Postfix includes spamd
  and other processes. A missing resource sample is unavailable, not zero.
- Compare periods before and from the first retained hour with a matched,
  nonzero Bayes contribution. This is an observed boundary. Neural counts
  describe zero-weight predictions and are independent of Bayes.
- Raw records and identifiers remain in memory on green. Keep aggregate
  reports private. No messages, addresses or queue IDs belong in issue updates.

#### Review disagreements privately

Run this read-only preview from the repository root with administrator SSH
access. It streams the script to green without installing it.

```sh
ssh green 'python3 -B - --disagreements --hours 12 --threshold 10' < roles/compose/files/rspamd/compare.py
```

The [collection playbook](#optional-hourly-collection) also updates the
installed command. On an existing installation, expect only the script to
change. Stop if the dry run shows unexpected cron or directory changes.
To roll back, run the same playbook from the previous deployed revision.

On green, choose an exclusive UTC end from the report you want to review.
For example, to review one twelve-hour window, run the following in a
private administrator terminal.

```sh
rspamd-comparison --disagreements --hours 12 --end-utc 2026-12-28T09:00:00Z --threshold 10
```

The default window covers 24 hours ending ten minutes ago. Choose 1–24
hours and a cutoff of 5, 10 (default) or 15. Use `--direction rspamd_only`
or `--direction sa_only` to restrict the results. Each matched disagreement
appears once at the selected cutoff. Times are Postfix queue assignments in UTC.

Check the time range and traffic counts against the original reports first.
Live syslog and Docker logs may expire much sooner than the 42-day aggregate
archive. Even 100% matching cannot detect missing traffic if both logs rotated.
Missing evidence cannot be recovered from aggregate files.

To search your mail client by Message-ID, repeat the command with
`--show-ids`. This requires terminal output. Avoid recorded sessions and
shared scrollback. Rejected mail may have no mailbox copy. Review messages
privately as spam, ham or uncertain. Share only aggregate counts. Review
never writes the archive, trains a filter or changes delivery.

#### Optional hourly collection

After reviewing the preview, install with the dedicated playbook. It leaves
the Compose deployment and root crontab alone. No service restart is needed.

```sh
ansible-playbook -i production/hosts rspamd_comparison.yml --check --diff
ansible-playbook -i production/hosts rspamd_comparison.yml
```

At minute 15, the cron job records the preceding full UTC hour. It keeps
42 days of root-only hourly JSON files under `/var/lib/rspamd-comparison`.
It never rewrites an existing hour or backfills missed runs. After the first
run, use these commands on green to inspect coverage and the rolling report.

```sh
ls -lt /var/lib/rspamd-comparison | head
/usr/local/sbin/rspamd-comparison --summary
```

Check the last interval end, missing hours and match coverage over four to
six weeks. A gap at either end of the series is outside the missing-hour
counter. Stop scheduling with the following command from the repository
root. It leaves the reader and reports in place for review. Automatic
retention stops with the job.

```sh
ansible-playbook -i production/hosts rspamd_comparison.yml -e comparison_enabled=false
```

### Open the Rspamd administrator interface

Use a trusted single-user workstation with administrator SSH access to
`green`. No DNS, reverse proxy, firewall or Compose changes are needed.
The controller trusts the existing feedback socket. The SSH login and
server-side socket permissions control access. There is no separate browser
login on this path. Anyone able to reach the forwarded port on your workstation
can use the controller, including write operations, while the tunnel is open.
Do not use a shared workstation or forward the port to other hosts.

Run this in a local terminal and keep it open only while using the UI.

```sh
ssh -NT -o ExitOnForwardFailure=yes -L 127.0.0.1:11334:/var/lib/docker/volumes/docker-compose_rspamd_feedback/_data/controller.sock green
```

If SSH reports a bind or authentication error, stop. In a second local
terminal, check that the statistics API returns HTTP 200 without printing its body.

```sh
curl -fsS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:11334/stat
```

Open [the dashboard](http://127.0.0.1:11334/) to inspect statistics. Close
the browser tab and press Ctrl-C in the SSH terminal when done. Repeat the
curl check and expect the connection to fail.

If the Docker data root or project name changes, find the socket path on
`green` and substitute it in the SSH command. Never relax its permissions.

```sh
docker inspect --format '{{range .Mounts}}{{if eq .Destination "/run/feedback"}}{{.Source}}/controller.sock{{end}}{{end}}' "$(dc ps -q rspamd)"
```

The Dovecot mail group retains controller access for IMAP feedback. Protect
access to both containers and Docker itself. From the repository root, run
`python3 tests/rspamd.py` with Docker to verify that the UI is reachable over
the socket, an unrelated UID cannot use it, and no controller port is published.

### Verify Rspamd Bayesian learning

On first deployment, run `--tags provision,hot_compose` to create
`/svc/volumes/redis_rspamd_data` under the Borgmatic backup source before
Compose starts Redis. Provisioning also refreshes other service secrets and
configuration. Subsequent deployments can use `--tags hot_compose` alone.
Only Rspamd shares the dedicated Redis network.
The classifier is shared across mailboxes. It learns from queued external mail
scoring at least 15 with multiple positive signals, or at most -3 for ham.
Balance and duplicate checks can skip eligible samples. Authenticated and local
mail are excluded from automatic scoring-based training.

```sh
dc exec redis_rspamd redis-cli ping
dc exec -T redis_rspamd redis-cli HMGET RS learns_spam learns_ham
dc logs --tail 500 rspamd | grep autolearn
```

Redis reports the spam count first and the ham count second. Look for both
counts to increase over time. Scoring needs at least 200 samples
of each class. The training thresholds do not change delivery actions. To pause
automatic learning, remove the `autolearn` block and redeploy, retaining the Redis data.

Redis snapshots changed data to `dump.rdb` about once a minute. To restore,
stop Rspamd and its dedicated Redis service, preserve the current snapshot,
and restore a known-good `dump.rdb` from backup into the directory above with
owner 999, group 1000 and mode 0600. Start Redis before Rspamd and verify the
counts. An unexpected shutdown can lose samples since the last snapshot.

Run `python3 tests/rspamd.py` from the repository root with Docker to exercise
learning and snapshot recovery on disposable volumes using synthetic mail.

### Observe Rspamd neural classification

Deploy from the repository root with the existing private Redis service running.
This reconciles the whole Compose project. No additional provisioning is needed
on green.

```sh
ansible-playbook -i production/hosts green_nesono.yml --tags hot_compose
```

On green, verify that the configuration is valid and `neural` appears in the
enabled modules. Check both class pools without printing messages or vectors.

```sh
dc exec -T rspamd rspamadm configtest
dc exec -T rspamd rspamadm configdump -m | grep neural
dc exec -T redis_rspamd redis-cli --scan --pattern 'rn_*_set' |
  while read -r key; do
    printf '%s ' "$key"
    dc exec -T redis_rspamd redis-cli SCARD "$key" </dev/null
  done
```

The neural model learns from Rspamd scan features. Only queued external
messages are eligible. Spam needs a score of at least 15 and multiple positive
signals. Ham needs a score of -3 or lower. The module balances the classes and
deduplicates feature vectors. It starts with empty pools, so the scan can return
no keys initially. The first training cycle needs 1,000 distinct vectors per
class. The Bayes counters, IMAP corrections and historical seed are separate.
Do not rerun the seed script.

After training, look for a loaded model and count recent neural predictions.
Keep raw logs private.

```sh
dc logs --tail 2000 rspamd | grep -Ei 'loaded ANN|rejected ANN|saved ANN|trained ANN' | tail -10
dc logs --tail 2000 rspamd | grep -oE 'NEURAL_OBS_(SPAM|HAM)' | sort | uniq -c
```

`NEURAL_OBS_SPAM` and `NEURAL_OBS_HAM` contribute zero points. SpamAssassin
still controls enforcement. A missing prediction before a model is available
is expected. To roll back, revert the neural Compose changes and rerun
`hot_compose`. Preserve the shared Redis volume so Bayes data remains intact.

Run `python3 tests/rspamd.py` locally with Docker to exercise both classifiers.
The neural test uses a small synthetic profile and accelerated training on a
disposable stack. Only that stack publishes a scanner port on loopback.

### Preview historical Rspamd training samples

This one-time inventory reads selected Maildirs and reports aggregate counts.
It has no training mode, makes no Redis calls and does not change messages.
From the repository root, copy only the inventory script to the server.

```sh
ansible -i production/hosts green -m ansible.builtin.copy \
  -a 'src=roles/compose/files/rspamd/inventory.py dest=/root/rspamd-inventory.py mode=0700'
```

On the server, put one exact mailbox address per line in a root-only file
`/root/rspamd-mailboxes` outside the repository. Use mailbox names as stored
under `/svc/volumes/mail`. Aliases and wildcards are not expanded. Start with
one mailbox, then rerun with the selected set to detect overlap across accounts.

```sh
nice -n 15 python3 /root/rspamd-inventory.py < /root/rspamd-mailboxes
```

The scan requires both `.Archive` (potential ham) and `.Junk` (potential spam)
with `cur` and `new` directories. It skips deleted messages, non-files, empty
bodies and messages over 1 MiB. Run off-peak. A missing folder or concurrent
removal can abort the scan.

By default the scan covers all entries in the selected mailboxes. It processes
one mailbox at a time and shares a temporary SQLite index of body hashes and
labels across them. Allow temporary disk space for the index. SQLite removes
it when the connection closes. Rerunning starts a fresh scan. Separate runs
cannot detect conflicting labels across batches.

To set an optional safety limit, add `--max-files 250000` after the script name.
The limit includes skipped entries across all selected mailboxes. Exceeding it
stops the scan without reporting partial counts. Raise or omit the limit to retry.

- `candidates` counts distinct bodies per label after excluding bodies seen
  under both labels. Matching ignores outer headers and normalizes line endings.
- `conflicting_bodies` counts those ambiguous bodies once. Inspect folder quality
  and automatic filing rules privately before trusting either label.
- The proposal uses equal class sizes and reserves 10% of the smaller class
  (rounded up) for validation. It does not select or persist any samples.
  Counts can include mail already learned by Rspamd.

Keep addresses, message contents and the selection file out of Git and issues.
Only share the aggregate report. Training and validation are separate steps.

### Seed the shared Bayes model once

Review Archive and Junk quality and automatic filing rules privately first.
All mailboxes share the result. Use a quiet maintenance window without other
learners (including IMAP moves and automatic learning). The script detects
counter drift but cannot lock other clients. Run as root with Python 3.10+
and Docker Compose on the mail host. Copy both scripts from the same revision.

```sh
ansible -i production/hosts green -m ansible.builtin.copy \
  -a 'src=roles/compose/files/rspamd/inventory.py dest=/root/inventory.py mode=0700'
ansible -i production/hosts green -m ansible.builtin.copy \
  -a 'src=roles/compose/files/rspamd/seed.py dest=/root/seed.py mode=0700'
```

On the server, preview the combined selection. This reads live Redis but
only trains a disposable Docker project on an internal network with container
logging disabled. Allow extra memory for a second scanner and several minutes
for sequential probes. The script reads message bytes locally via stdin to
rspamc. Keep the root-only state directory private and outside Git.

```sh
nice -n 15 python3 /root/seed.py < /root/rspamd-mailboxes
```

The preview samples in SHA-256 order, probing at most 250 candidates per class.
It skips messages without a usable cache ID, repeated IDs and IDs still in
Rspamd's learning cache under either label. Expired cache entries cannot
identify older learns. It reserves 10% of the smaller eligible sample (rounded
up) per class and balances **final** totals. For example, with 32 spam and 8
ham already learned, 95 eligible spam and enough ham, it reserves 10 each
and proposes 85 spam and 109 ham. The resulting 117 per class still falls
short of the 200 required for scoring.

Review the printed counts. The first preview freezes hashes and cache IDs
in `/root/rspamd-seed/plan.json`. Further previews show that same plan.
Only after review, replace PLAN with the printed token to train live.

```sh
nice -n 15 python3 /root/seed.py --apply PLAN < /root/rspamd-mailboxes
dc exec -T redis_rspamd redis-cli HMGET RS learns_spam learns_ham
```

Apply checks the selection, makes a synchronous Redis snapshot in
`/root/rspamd-seed/dump.rdb` (allow disk space and a brief pause), then
checks the cache and counters around each write. Apply starts up to two temporary
Rspamd workers on the internal Redis network, one per class, with container
logging disabled and the controller bound to loopback. Allow memory for both.
They write to the shared Redis model. Each worker treats either cached label
as a duplicate during the actual learning request. Only the temporary workers
override Rspamd 4.3.4's cache lookup script. Verify the guard against both
labels before changing the pinned image. IMAP corrections are unchanged.

Repeat the same command with the same selection
to resume after interruption. Keep the plan, snapshot and progress together.
If counts or labels drift, stop and investigate. To refresh a stale preview
**before any writes**, move the state directory aside and preview again.
Never discard progress to bypass a failed check. For rollback use the Redis
restore instructions above with the saved snapshot. This also loses subsequent
feedback. Preserve the interrupted state separately after a restore.

Older versions could stop after a successful write if the live cache ID
differed from the preview. Check the journal, Redis counters and controller
logs before retrying. Only if the pending write is independently confirmed
and no other learner was active, use the following once. POSITION is the
one-based pending entry (journal `done` plus one).

```sh
python3 /root/seed.py --apply PLAN --acknowledge-pending POSITION < /root/rspamd-mailboxes
```

This checks the pending journal, backup, missing cache ID and exact counters,
records one acknowledgement and exits without submitting mail. Verify the
reported counts before resuming with the original apply command. If uncertain,
preserve all state and investigate. New runs record the controller's explicit
success response and verify the counter change even if the cache ID differs.

If the controller explicitly logged that the pending message was already
learned under the requested label and neither counter advanced, use this
command instead. It records a duplicate and exits without submitting mail.

```sh
python3 /root/seed.py --apply PLAN --skip-duplicate POSITION < /root/rspamd-mailboxes
```

New runs skip explicit duplicate responses only when both counters
stay unchanged. Skipped entries count toward processed entries but add no
learns. The frozen plan never substitutes holdout messages. Final class totals
can therefore differ. The guard protects the ID seen at write time. It cannot
identify a prior learn that used another ID or expired from the cache.
Keep other learners idle because cache lookup and training are separate operations.

Keep the holdout out of the seed batch. Once both classes reach 200, evaluate
the reserved messages separately and report only aggregate Bayes results.
The seed command does not score messages or change filtering thresholds.

### Verify IMAP training feedback

All authenticated mailboxes can correct the shared Bayesian model. Moving or
copying a message into `Junk` from another folder trains spam. Moving or
copying it from `Junk` to `INBOX`, `Archive` or a custom mailbox trains ham
and corrects any prior spam label. Destinations `Trash`, `Drafts`, `Sent`
and `Junk` itself are excluded from ham training. Filing directly from
`INBOX` to `Archive` does not train the model. Direct IMAP uploads, flag changes,
LMTP delivery and server-side Sieve filing do not trigger these hooks. Client
rules issuing the same IMAP commands as a user do trigger them.

Deploy with `hot_compose` once Redis has been provisioned. Dovecot and Rspamd
are recreated to share a temporary controller socket. The socket grants
controller access to Dovecot's mail group. The administrator scripts allow
only the two training operations. The controller TCP listener is loopback-only.

On the server, watch Redis directly because `rspamc stat` can lag behind
mailbox corrections.

```sh
watch -n 2 'docker compose -f /svc/volumes/docker-compose/docker-compose.yaml exec -T redis_rspamd redis-cli HMGET RS learns_spam learns_ham'
```

Move a previously untrained legitimate message from `INBOX` to `Junk`.
The first number (spam) should rise by one. Wait for the next refresh, then
move it back to `INBOX`. The spam count should drop by one and the second
number (ham) should rise by one. Duplicate samples may be skipped. Press
`Ctrl+C` to stop watching.

If neither count changes, check Dovecot logs for pipe errors. Feedback is synchronous
with a three-second HTTP timeout. Failed training does not prevent the move
and is not retried. SpamAssassin's existing training continues independently.

To pause feedback, remove `!include feedback/feedback.conf` from the Dovecot
configuration and redeploy. Existing training data remains in Redis.

### Connect to the mail database

On the server:

```sh
dc exec mysql_mail sh -c 'MYSQL_PWD="$(cat /run/secrets/mysql_mail_root_password)" exec mysql -u root mailserver'
```

This uses the existing secret without printing it. Exit the MySQL shell with
`exit;`. Take a database backup before manual credential or schema changes.

### Check mail TLS

These commands connect without submitting passwords or sending messages:

```sh
openssl s_client -connect imap.nesono.com:993 -servername imap.nesono.com -verify_return_error
openssl s_client -starttls imap -connect imap.nesono.com:143 -servername imap.nesono.com -verify_return_error
openssl s_client -connect smtp.nesono.com:465 -servername smtp.nesono.com -verify_return_error
openssl s_client -starttls smtp -connect smtp.nesono.com:587 -servername smtp.nesono.com -verify_return_error
```

Certificate reloads can normally use `dc exec dovecot doveadm reload` and
`dc exec postfix postfix reload`. Changes to authentication settings may require
a Dovecot restart if old authentication workers retain their previous state.

### Create a DKIM signing key

When rebuilding a server, restore the existing `secret_opendkim_key.txt` and
keep its matching selector and DNS records. Generate a new key only for initial
setup or an intentional key rotation.

On the server, `opendkim-tools` provides `opendkim-genkey`. Choose a new selector
and a signing domain, then generate the private key and public DNS record in a
private working directory:

```sh
selector=2026-11-02
domain=example.com
key_dir=$(mktemp -d /root/dkim.XXXXXX)
umask 077
opendkim-genkey -b 2048 -s "$selector" -d "$domain" -D "$key_dir"
cat "$key_dir/$selector.txt"
```

The files are `$selector.private` and `$selector.txt`. Copy the private key
securely to `secrets/secret_opendkim_key.txt` on the Ansible controller; never
commit it. Provisioning installs it as
`/var/docker_compose_secrets/secret_opendkim_key.txt`, mounted in Postfix at
`/run/secrets/opendkim_key`.

Publish the generated TXT record at `<selector>._domainkey.<domain>`. In a DNS
provider's value field, use the generated `v=DKIM1; ... p=...` value rather than
the surrounding zone-file syntax. This setup shares one signing key across
`DKIM_DOMAINS`, which accepts a comma-separated list such as
`example.com,example.net`. Publish the matching public key at
`<selector>._domainkey` in each domain's DNS zone. The `$domain` variable passed
to `opendkim-genkey -d` above is a single domain; the comma-separated list belongs
in the Postfix service's `DKIM_DOMAINS` setting.

For rotation, publish the new records and allow DNS propagation before deploying
the new secret and matching `DKIM_SELECTOR`. The current selector in Compose is
`2023-01-04`; the date above is an example for a new key. Recreate Postfix after
deploying the updated secret and Compose configuration so its integrated
OpenDKIM process loads the new key. Keep the old public records available while
messages signed with the previous selector are still in transit.

Check each domain's published key with:

```sh
opendkim-testkey -d "$domain" -s "$selector" -k "$key_dir/$selector.private" -vvv
```

### Add a mail domain

Add the domain and mailboxes in PostfixAdmin. Configure its MX, SPF, DKIM, and
DMARC DNS records to match this mail server. The current signing domains,
selector, and key-secret path are defined by `DKIM_DOMAINS`, `DKIM_SELECTOR`,
and `DKIM_KEY_PATH` in the Postfix service. Update the signing configuration
when adding a domain and publish the matching public key; keep the private
key in the secret file.

## Nextcloud

The two services are `cloud_nesono_com` and `cloud_noerpel_net`. Each has separate
database, Redis, application, configuration, and data storage. Use the host
cron jobs above for background processing.

Run `occ` as the container's web-server user:

```sh
dc exec --user www-data cloud_nesono_com php occ status
dc exec --user www-data cloud_noerpel_net php occ status
dc exec --user www-data cloud_nesono_com php occ db:add-missing-indices
```

Follow Nextcloud's supported upgrade sequence when changing image versions.
If an upgrade is incomplete, inspect its logs and `occ status` before deciding
whether `occ upgrade` is needed. Disable maintenance mode only after the upgrade
has completed successfully.

## Monitoring

Grafana uses `http://prometheus:9090` for metrics and `http://loki:3100` for logs
on the private monitoring network. Loki has no published host port. Alloy reads
the host syslog and sends it to Loki.

Prometheus scrapes itself, node_exporter, Dovecot, and postfix_exporter according
to [its configuration](roles/compose/files/prometheus/prometheus.yml).
Grafana's dashboards and data-source definitions are stored in its persistent
volume; they are not provisioned by Ansible. The existing dashboards include
Node Exporter Full, Dovecot, and Postfix.

If a dashboard reports a missing data source, check both the configured UID
and Grafana's plugin status. A `Plugin not registered` error can occur even when
the data-source record exists. Check the host syslog; restarting Grafana resolved
that plugin-loading failure after the recent upgrade without exposing Loki.
