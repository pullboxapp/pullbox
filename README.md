# Pullbox

Modern comic book management and acquisition for self-hosted libraries.

Pullbox helps discover, download, organize, and catalog digital comic
collections. It follows the familiar self-hosted media-app model: connect
metadata, indexers, download clients, and a library path, then let the app keep
wanted issues moving through search, download, post-processing, and library
organization.


## Quick Start With Docker

Pullbox listens on port `8585` and uses four main container paths:

| Path | Purpose |
| --- | --- |
| `/data` | Pullbox state: database, config, logs, backups, temp files |
| `/comics` | Comic library |
| `/downloads` | Completed downloads shared with download clients |
| `/imports` | Manual import/drop-folder sources, including Mylar3 databases |
| `/imports/remote-drop` | Recommended folder for manual folder-import staging |


### Pre-Run Setup

Pullbox was created with maximum application / image security in mind and
is implemented using a Docker Hardened Image. Based on this, there are a few
requirements that must be met prior to spinning up the container.

First, you must create or choose host folders for Pullbox data, your comics library, completed
downloads, and import sources. The `/data` folder should be durable local
storage because it contains SQLite, `config.xml`, logs, and backups.

If the above folders do not exist create them:

```bash
sudo mkdir -p /path/to/pullbox-appdata /path/to/comics /path/to/shared-downloads /path/to/imports/remote-drop
```

Pullbox-created files and folders are owned by the hardened-image runtime
UID/GID `65532:65532`. On Linux hosts, create a matching host group and add
your user to it before first startup so you can browse Pullbox-created files
from the host:

```bash
if ! getent group 65532 >/dev/null; then
  sudo groupadd --gid 65532 pullbox-runtime
fi
sudo usermod -aG "$(getent group 65532 | cut -d: -f1)" "$USER"
```

Log out and back in after `usermod` so the new group membership is active.

Once created or chosen, make each folder writable by the runtime UID/GID
`65532:65532`. On Linux hosts with ACL support, this avoids changing ownership
of existing media:

```bash
sudo setfacl -m u:65532:rwx -m d:u:65532:rwx /path/to/pullbox-appdata
sudo setfacl -m u:65532:rwx -m d:u:65532:rwx /path/to/comics
sudo setfacl -m u:65532:rwx -m d:u:65532:rwx /path/to/shared-downloads
sudo setfacl -m u:65532:rwx -m d:u:65532:rwx /path/to/imports
sudo setfacl -m u:65532:rwx -m d:u:65532:rwx /path/to/imports/remote-drop
```

For dedicated Pullbox-only folders, ownership is also acceptable:

```bash
sudo chown -R 65532:65532 /path/to/pullbox-appdata /path/to/comics /path/to/shared-downloads /path/to/imports
```


### Docker Run

```bash
docker run -d \
  --name pullbox \
  --restart unless-stopped \
  -p 8585:8585 \
  -e TZ=America/New_York \
  -e PULLBOX_DB_URL=sqlite+aiosqlite:////data/pullbox.db \
  -e PULLBOX_SQLITE_JOURNAL_MODE=WAL \
  -e PULLBOX_LIBRARY_ROOT=/comics \
  -e PULLBOX_COVERS_DIR=/comics/.covers \
  -v /path/to/pullbox-appdata:/data \
  -v /path/to/comics:/comics \
  -v /path/to/shared-downloads:/downloads \
  -v /path/to/imports:/imports \
  ghcr.io/pullboxapp/pullbox:latest
```

Open `http://localhost:8585` and complete first-run setup.

For manual folder imports, place files under your host import staging folder
such as `/path/to/imports/remote-drop`, then select `/imports/remote-drop`
inside Pullbox.


### Docker Compose

**SQLite is the only officially supported database for Pullbox v2.0.** It is
the default and needs no separate database server.

PostgreSQL is experimental. Use the [test installation](docs/postgresql-fresh-install.md)
or [migration rehearsal](docs/sqlite-postgresql-migration.md) only with disposable
libraries, not production data. If you already run PostgreSQL, keep your current
database and [back it up](docs/sqlite-postgresql-migration.md#back-up-and-restore-a-postgresql-library).
Changing the database URL does not transfer data.

If you do not have a shared Docker Compose `.env` file, copy the production
.env example and edit the paths:

```bash
cp docker/.env.example .env
```

If you already have a shared Docker Compose `.env` file, add these variables to
that existing file instead of creating a new one:

```env
TZ=America/New_York
PULLBOX_HOST_PORT=8585
PULLBOX_DATA_PATH=/path/to/pullbox-appdata
COMICS_PATH=/path/to/comics
DOWNLOADS_PATH=/path/to/shared-downloads
IMPORTS_PATH=/path/to/imports
IMPORTS_DROP_PATH=/path/to/imports/remote-drop
```

Use the [supplied Compose file](docker/docker-compose.yml). In a stack editor
such as Portainer, paste its contents and set the same variables for the stack.
From the command line, start Pullbox with:

```bash
docker compose -f docker/docker-compose.yml --env-file .env up -d
```

Open `http://localhost:8585` and complete first-run setup.


### Docker Environment Variables

The Docker run and compose examples above are intentionally minimal. For most
installs, configure the rest of Pullbox in the web UI. If you want a setting to
be managed by the container environment, add the value to your `.env` file and
pass it through under the service `environment:` block. For `docker run`, add
the same value with `-e`.

Environment-managed values can override UI/database settings and may appear
read-only or runtime-managed inside Pullbox.

| Variable | Default | Purpose |
| --- | --- | --- |
| `TZ` | host/system default | Container timezone used for logs and displayed times. |
| `PULLBOX_IMAGE` | `ghcr.io/pullboxapp/pullbox:latest` | Compose helper for selecting the image tag. |
| `PULLBOX_HOST_PORT` | `8585` | Compose helper for the host-side published port. |
| `PULLBOX_DATA_PATH` | none | Compose helper for the host appdata folder mounted at `/data`. |
| `COMICS_PATH` | none | Compose helper for the host comic library mounted at `/comics`. |
| `DOWNLOADS_PATH` | none | Compose helper for completed downloads mounted at `/downloads`. |
| `IMPORTS_PATH` | none | Compose helper for manual import/drop folders mounted at `/imports`. |
| `IMPORTS_DROP_PATH` | none | Documentation helper for the recommended folder-import staging path `/imports/remote-drop`; not read by Pullbox. |
| `PULLBOX_RUNTIME_UID` | `65532` | Documentation helper for host ACL/permission commands; not read by Pullbox. |
| `PULLBOX_RUNTIME_GID` | `65532` | Documentation helper for host ACL/permission commands; not read by Pullbox. |
| `PULLBOX_DB_URL` | `sqlite+aiosqlite:////data/pullbox.db` | Database URL. Use SQLite for v2.0. PostgreSQL is experimental. |
| `PULLBOX_SQLITE_JOURNAL_MODE` | `WAL` | SQLite journal mode. Keep `WAL` for normal Docker installs. |
| `PULLBOX_DATA_DIR` | `/data` | Runtime data directory containing `config.xml` and app state. |
| `PULLBOX_LIBRARY_ROOT` | `/comics` | Default library root used during first-run/runtime resolution. |
| `PULLBOX_COVERS_DIR` | `/comics/.covers` | Cover cache directory. |
| `PULLBOX_LOGS_DIR` | `/data/logs` | Log directory. |
| `PULLBOX_TEMP_DIR` | `/data/tmp` | Temporary working directory. |
| `PULLBOX_BACKUP_DIR` | `/data/backups` | Database backup directory. |
| `PULLBOX_BIND_ADDRESS` | `0.0.0.0` | Interface Pullbox binds inside the container. |
| `PULLBOX_AIRDCPP_ENABLED` | `false` | Enables the experimental AirDC++ settings, search, queue, and import integration. |
| `PULLBOX_STORY_ARC_MANUAL_CREATE_ENABLED` | `false` | Enables manual creation of empty Story Arcs in the UI and API. Metadata-provider and import creation remain available when disabled. |
| `PULLBOX_PORT` | `8585` | Internal listener port. If changed, update the container-side port mapping too. |
| `PULLBOX_BASE_URL` | `http://localhost:8585` | Public URL used in generated app links and startup output. |
| `PULLBOX_INSTANCE_NAME` | `Pullbox` | Display name for the instance. |
| `PULLBOX_SECRET_KEY` | unset | Optional secret override. Leave unset unless you intentionally manage the secret outside `/data/config.xml`. |
| `PULLBOX_SESSION_LIFETIME_HOURS` | `24` | Login session lifetime. |
| `PULLBOX_TRUSTED_PROXIES` | unset | Comma-separated trusted reverse-proxy IPs. |
| `PULLBOX_LOCAL_ADDRESSES` | unset | Legacy bootstrap value; prefer the Security settings UI. |
| `PULLBOX_HTTPS_ENABLED` | `false` | Enables native HTTPS on the normal Pullbox port. |
| `PULLBOX_HTTPS_CERT_PATH` | unset | Container path to the TLS certificate file. |
| `PULLBOX_HTTPS_KEY_PATH` | unset | Container path to the TLS private key file. |
| `PULLBOX_HTTPS_CERT_ROOT` | `/config/certs` | Directory allowed for HTTPS cert/key browsing and validation. |
| `PULLBOX_LOG_LEVEL` | `INFO` | Runtime log level. |
| `PULLBOX_LOG_SIZE_LIMIT_MB` | `1` | Startup log rotation size in MB. |
| `PULLBOX_LOG_BACKUP_COUNT` | `5` | Number of rotated startup logs to keep. |
| `PULLBOX_DEBUG` | `false` | Enables debug behavior and more detailed error output. |
| `PULLBOX_STARTUP_UPDATE_CHECK_ENABLED` | `true` | Enables the startup update check. |
| `PULLBOX_READER_ENABLED` | `true` | Default-on emergency gate for the embedded comic reader. `false` hides Read and disables its private APIs without deleting comics or resume state. |
| `PULLBOX_READER_CACHE_MAX_MB` | `512` | Maximum generated reader-page cache size. |
| `PULLBOX_READER_OPEN_SOURCE_CACHE_SIZE` | `8` | Maximum in-process archive indexes retained for reuse. |
| `PULLBOX_READER_WORKER_COUNT` | `2` | Maximum concurrent archive/image/PDF worker operations. |
| `PULLBOX_READER_WORKER_WAIT_SECONDS` | `2.0` | Maximum wait for a reader worker before returning a retryable busy response. |
| `PULLBOX_READER_MAX_RENDITION_WIDTH` | `2560` | Maximum delivered image width used to bound browser decode memory. |
| `PULLBOX_READER_MAX_RENDITION_HEIGHT` | `4096` | Maximum delivered image height used to bound browser decode memory. |
| `PULLBOX_RATE_LIMIT_ENABLED` | `true` | Enables request rate limiting. |
| `PULLBOX_RATE_LIMIT_TIER1` | `60` | Expensive-operation requests per minute per IP. |
| `PULLBOX_RATE_LIMIT_TIER2` | `120` | Write-operation requests per minute per IP. |
| `PULLBOX_RATE_LIMIT_TIER3` | `300` | Read-operation requests per minute per IP. |
| `PULLBOX_COMICVINE_API_KEY` | unset | Optional ComicVine API key bootstrap value. The UI is preferred after setup. |
| `PULLBOX_COMICVINE_RATE_LIMIT` | `200` | ComicVine request budget per hour. |
| `PULLBOX_METADATA_WHATS_NEW_ACTIONS_ENABLED` | Stable v2: `true`; edge/prerelease: `false` | Show Find & Add, Watch and eligible Grab actions in What's New. Does not enable automatic file metadata writing. |
| `PULLBOX_METADATA_PAIRED_IMPORT_WRITER_ENABLED` | `false` | Write reconciled ComicInfo.xml and MetronInfo.xml on eligible managed import copies when the import policy calls for embedded metadata. |
| `PULLBOX_METADATA_PAIRED_CONVERSION_WRITER_ENABLED` | `false` | Use both XML formats when converting a matched library file to CBZ. In Mass Convert to CBZ, select the metadata step. |
| `PULLBOX_METADATA_PAIRED_DOWNLOAD_WRITER_ENABLED` | `false` | Use both XML formats when eligible download-client jobs finish and the ingest policy calls for embedded metadata. |
| `PULLBOX_METADATA_PAIRED_DIRECT_WRITER_ENABLED` | `false` | Use both XML formats for eligible direct downloads, including supported packs. Separate from download-client jobs. |
| `PULLBOX_METADATA_GCD_API_V2_ENABLED` | Stable v2: `true`; edge/prerelease: `false` | Show production GCD API setup in Settings > Metadata. This does not enable the provider. Set `false` to hide setup and prevent GCD API use, even with a saved token. GCD Local is independent. |
| `PULLBOX_DATA_API_BASE_URL` | `https://api.pullbox.app` | Pullbox Data API base URL. Leave default unless testing a private deployment. |
| `PULLBOX_METADATA_REFRESH_DAYS` | `30` | Metadata refresh age threshold. |
| `PULLBOX_SEARCH_INTERVAL_HOURS` | `6` | Automatic wanted-search scheduler cadence. |
| `PULLBOX_SCAN_INTERVAL_HOURS` | `24` | Library scan scheduler cadence. |
| `PULLBOX_DOWNLOAD_POLL_SECONDS` | `3` | Active download polling cadence. |
| `PULLBOX_PROCESS_COMPLETED_INTERVAL_SECONDS` | `300` | Completed download post-processing cadence. |
| `PULLBOX_BACKUP_INTERVAL_DAYS` | `7` | Automatic database backup cadence. |
| `PULLBOX_BACKUP_RETENTION_DAYS` | `28` | Automatic database backup retention. |
| `PULLBOX_HISTORY_RETENTION_DAYS` | `90` | General history cleanup retention. |
| `PULLBOX_HEALTH_CHECK_INTERVAL_MINUTES` | `5` | Main health check scheduler cadence. |
| `PULLBOX_HEALTH_SCHEDULER_INTERVAL_MINUTES` | `30` | Scheduler health check cadence. |
| `PULLBOX_HEALTH_DATABASE_INTERVAL_MINUTES` | `15` | Database health check cadence. |
| `PULLBOX_HEALTH_FILESYSTEM_INTERVAL_MINUTES` | `15` | Filesystem health check cadence. |
| `PULLBOX_HEALTH_SYSTEM_INTERVAL_MINUTES` | `15` | System resource health check cadence. |
| `PULLBOX_HEALTH_DOWNLOAD_CLIENTS_INTERVAL_HOURS` | `4` | Download-client health check cadence. |
| `PULLBOX_HEALTH_INDEXERS_INTERVAL_HOURS` | `8` | Indexer health check cadence. |
| `PULLBOX_HEALTH_COMICVINE_INTERVAL_HOURS` | `8` | ComicVine health check cadence. |
| `PULLBOX_HEALTH_HISTORY_RETENTION_DAYS` | `1` | Health history retention. |
| `PULLBOX_NAMING_SERIES_FORMAT` | `{series} ({year})` | Bootstrap default for series folder naming. UI settings are preferred after setup. |
| `PULLBOX_NAMING_ISSUE_FORMAT` | `{series} ({year}) #{issue:03d}` | Bootstrap default for issue file naming. UI settings are preferred after setup. |
| `PULLBOX_IMPORT_FILE_WORKER_COUNT` | `2` | Number of files processed concurrently during Step 4 imports. Use `1` for fully serial imports on slow or fragile storage. |
| `PULLBOX_IMPORT_DEBUG_SLOW_MODE` | `false` | Troubleshooting-only import slow mode. |
| `PULLBOX_IMPORT_DEBUG_PHASE_DELAY_SECONDS` | `1.25` | Troubleshooting-only import phase delay. |
| `PULLBOX_IMPORT_DEBUG_ITEM_DELAY_SECONDS` | `0.4` | Troubleshooting-only import item delay. |


## Features

- Comic series and issue management.
- ComicVine, Metron, GCD Local, and opt-in GCD API metadata sources.
- Newznab, Torznab, Prowlarr, and Jackett indexer support.
- SABnzbd, NZBGet, qBittorrent, Transmission, and Deluge download clients.
- Manual and automated wanted-issue search.
- Search history, rejected results, and blocklist support.
- Post-processing for completed downloads.
- Library scanning, matching, renaming, conversion, and integrity utilities.
- Responsive single-page comic reader for CBZ, CBR, CB7, CBT, and PDF files.
- Intervention queue for ambiguous matches.
- Health checks, diagnostics, logs, backups, and audit trail.
- Server-rendered UI with HTMX, Alpine.js, and Tailwind CSS.

### Change the GCD Local catalog

On a v2 build, mount the old and new GCD SQLite dumps **read-only at different
paths**. In **Settings > Metadata > GCD local database**, enter the new path
and choose **Validate and enable GCD**. A failed validation leaves the saved
catalog unchanged.

You can keep searching in **Add Series** during validation. Searches use the
current catalog until the replacement is accepted. If you cancel or lose the
connection, use **Load saved GCD settings** to confirm which path is active.

After fixing a mount, choose **Refresh catalog status** to recheck the saved
files without switching catalogs or discarding a replacement path you've typed.
This checks file attributes; it does not recompute the saved SHA-256.

To switch back, find the old filename under **Previous catalog** and select
**Restore previous catalog**. This changes which dump GCD Local searches; it
doesn't rewrite either dump, your library metadata, or any comics. If the
previous file is missing or changed, restore its mount or validate the
replacement explicitly. Pullbox does not keep a backup copy of the dump.

### Read in series or Story Arc order

On a v2 build, choose **Read series** on the series page or **Read story arc**
on the arc page. **Continue series** and **Continue story arc** keep separate
bookmarks. Your page within an issue is shared between the two.
To change order without losing your page, use **Reading order** in the reader.

If the next arc chapter is unavailable, the reader stops rather than marking
it read. Choose **Continue to next available** if offered, or **Back to story
arc**. With keyboard focus on a button, Space or Enter activates it. With
focus on the comic, Space turns to the next page and Shift+Space goes back.

### Finish interrupted Story Arc file cleanup

If a job stops while removing a library comic from a Story Arc, reopen that
arc and choose **Delete Story Arc** to see its preview.

After a server restart, the original job may be **Paused**. If the dialog
shows **View cleanup job**, follow that link to **Utilities**. To stop the
batch and recover only the interrupted file, choose **Cancel job** on that
cleanup job, then reopen **Delete Story Arc**. Cancelling the job does not
undo removals it already finished.

If a file needs recovery, the dialog shows its original path and offers
**Finish interrupted cleanup**. This finishes only that file, not the arc
or the rest of the job.

If the removal was not committed, Pullbox keeps or restores the original.
Otherwise, it finishes the Trash or permanent-delete action you already
approved, even if you have changed the Trash setting since. You can cancel
the dialog without doing either. After submitting, check the job in
**Utilities**; deleting the arc still requires a new review.

### Optional metadata proxy

In **Settings > General > Metadata proxy**, enable the proxy, choose HTTP,
HTTPS or SOCKS5, and enter its host and port. Select one or more providers
(Comic Vine, Metron, GCD API or experimental LOCG if available).
**Test connection** checks the draft against
`https://pullbox.app/` without provider tokens. Choose **Save proxy** to
apply it. Test provider credentials separately in **Settings > Metadata**.

The proxy is off by default. Selected providers use it for API requests
and artwork, including search thumbnails. A failed connection does not
fall back to direct access. Local catalogs, cached files and download
clients are unaffected. Provider rate limits and authentication holds still
apply. Only use HTTP or SOCKS5 on a trusted network. Use HTTPS to encrypt
the connection to the proxy.

Leave both credentials blank to keep the stored pair. Enter both again
or remove them before changing the proxy address, port or type.

LOCG is experimental and off by default. On an instance with the optional
reader and `PULLBOX_METADATA_LOCG_EXPERIMENTAL_ENABLED=true`, select **LOCG
(experimental)** to allow on-demand lookups and cover images. Unlike the
other providers, LOCG never connects directly. Turning off its switch or
the proxy stops live requests but keeps saved values available. Check
**Settings > Metadata > LOCG** for separate metadata and artwork request
counts, cache hits and pauses. Queued covers retry automatically after
temporary errors. After an artwork access denial, verify that access is
restored, then choose **Resume artwork**. Changing the proxy does not reset
the request limit or clear an access hold.

### Metadata cache

**Fetch provider values** uses fresh, matching details first. **Refresh
metadata** asks eligible providers for updates, subject to their current
limits and access pauses. Neither action resets a provider's quota.
Comic Vine, Metron, GCD API and experimental LOCG share a persistent
response budget. Local databases stay offline. Searches and issue lists
last 24 hours, empty searches 15 minutes, series and Story Arc profiles
7 days and issue details 30 days. LOCG series profiles come from search
results, so they use the 24-hour window.

**Settings > Metadata** shows cache storage, hits and outgoing metadata
requests. Activity counters restart with the server. **Utilities > Manage
metadata cache** can clear expired responses or one provider's cache.
This leaves saved comparisons, library data, provider links, covers and
access holds alone. The default response budget is 256 MiB; set
`PULLBOX_METADATA_CACHE_MAX_MB` to change it. Expired and least recently
used responses are removed as new entries are saved.

### Try v2 metadata without rewriting comics

On a v2 build, open **Settings > Metadata**. Enable Metron with your token, or
mount an official GCD SQLite dump read-only, enter its **container** path and
choose **Validate and enable GCD**. Set the source priority, then use **Add
Series** to search the enabled sources and preview a result. Searching and
previewing do not add a series or rewrite files. No writer flags are required.

In **Metron access**, choose **Test token**, then **Save token**. Leave the
field blank to test the saved token. If Pullbox cannot confirm a save, choose
**Load saved Metron settings** before entering the token again.

**API usage** shows the remaining minute and daily requests and reset times
when Metron reports them. Opening Settings does not use a request. Pullbox
spaces requests for the same token at least four seconds apart (15 per
minute), and honors lower limits and longer waits from Metron. Other apps
or Pullbox installations using the same account can also use its quota.
Repeated connection failures normally delay retries by 5, 10, 20, 40, then
60 minutes. A successful check resets that delay. Other providers can keep
working while Metron waits.

If Metron rejects the saved token, Pullbox stops queued and automatic
requests for that token, even after a restart. Check the token in Metron
before using **Test token**. If you need a replacement, enter it, test it,
then choose **Save token**. A failed retest does not restart background work.

With **All enabled sources** selected, you can open a local match while online
sources are still searching, whether you type for a quick preview, press Enter,
or select **Search all results**. The combined results update the
list without changing an open preview. If Metron times out, you can still add
the GCD Local edition, or search again after the wait shown next to Metron.
A matching title alone doesn't link the two editions.

On stable v2, open **Settings > Metadata > GCD API access**. The API
doesn't require a local dump. It starts disabled, and opening Settings does
not contact GCD. On edge, first set `PULLBOX_METADATA_GCD_API_V2_ENABLED=true`
and recreate the Pullbox container. Choose **Sign in with GCD
instead**, or select **Enable GCD API**, enter your token, choose **Test token**,
then **Save token**. Leave the field blank to test a saved token. Turning off
the toggle and saving keeps the token; confirming **Remove token** deletes it
and disables the API. Signing in verifies the token without storing your GCD
password. Visible GCD API results in
**Add Series** show a representative issue cover when available. No extra flag
is needed. GCD Local remains offline and does not request these thumbnails.

The [Grand Comics Database](https://www.comics.org/) licenses its metadata
under [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) unless
otherwise noted. That license does not cover the thumbnails: rights to the
cover images remain with their respective copyright holders.

In **Add Story Arc**, search **All enabled sources** to see matches from
GCD Local while online sources are still searching. You can open **Preview
members** on a local match immediately. That preview keeps the local issue
list and your reading-order choices even if another source finds the same title.

GCD API can find an arc even when it cannot return its
issue list. Choose **Preview with GCD Local** to review the issues in your
local dump, or **Set up GCD Local** if you don't have one configured. The
reading order comes from that dump, not the API. Previewing does not add
anything; choose **Add Story Arc** only after reviewing the members.

Stable v2 shows **Find & Add**, **Watch** and **Grab** for eligible releases in
**What's New** without any setup. To try them on edge, set
`PULLBOX_METADATA_WHATS_NEW_ACTIONS_ENABLED=true` in your Compose `.env`.
Set it to `false` to keep What's New read-only on either build.

**Upgrading an existing stack:** older Compose examples supply `false` even
if your `.env` has no setting. To follow the installed version's defaults,
use the What's New and GCD setup entries from the current example (a bare
`- PULLBOX_METADATA_WHATS_NEW_ACTIONS_ENABLED` in list form, or
`PULLBOX_METADATA_WHATS_NEW_ACTIONS_ENABLED:` in mapping form; use the same
form for `PULLBOX_METADATA_GCD_API_V2_ENABLED`). If you chose
`false` deliberately, keep that value. Apply Compose changes by recreating
the service, for example with
`docker compose -f docker/docker-compose.yml --env-file .env up -d pullbox`.
Restarting the existing container does not change its environment.

The four paired-writer flags above are independent. They do not start a bulk
rewrite, change source priority, or override import safety checks. For managed
imports, also check **Settings > Media Management > Update Embedded ComicInfo.xml
on Import**. Writing `series.json` on manual refresh has its own switch in
**Settings > Metadata**, separate from comic archive writing. To turn a flag
off, set it to `false` and recreate Pullbox; this does not undo previous writes.

### Apply a series correction to selected comics

On the series page, choose **Edit metadata**. Choose **Library only** to
change the library record, or **Library and eligible series.json files** to
update the listed managed folders as well. **Update preview** shows which
sidecars will be created, updated, or left alone. **Apply selected changes**
does not rewrite any comic.

To copy the correction into comics, open **Update comic metadata** on the
same series. Choose a field and **Preview comic files**. Uncheck any ready
files you want to keep as they are, then update the selected files. A
protected issue-level correction is not overwritten. If the comic has a
publisher, language, start year, or volume that the series lacks, leave the
field unchecked to keep it. To remove it intentionally, choose **Clear
value** for that field in the series editor, then preview the comics again.

### Watching an upcoming series

With What's New actions enabled, choose **Watch** on an upcoming release.
Pullbox remembers the selected library. A refresh can add the monitored series
when publication and an exact provider match are confirmed. If it needs your
choice, open **Pull List > Watching > Find & Add** and review the provider result.

If a provider asks Pullbox to wait, leave the Watch in place. Other Watches
with confirmed matches can still be added during the same refresh. A later
refresh can add the waiting series once its catalog is available. If you used
**Add Series** yourself, retry that button after the displayed wait or choose
**Find & Add** to review another source.

If the saved library is offline, restore the mount and use **Recheck library**.
Changing the default does not redirect an existing Watch. If you removed its
library, close the finder, choose **Cancel Watch**, then use **Find & Add** in
What's New. Cancelling a Watch does not delete a series or files.

To pause all Watches without cancelling them, set
`PULLBOX_METADATA_WHATS_NEW_ACTIONS_ENABLED=false` and recreate Pullbox.
You can still browse and refresh releases. Find & Add, Watch and Grab are
hidden, and a refresh will not add a watched series. When you turn actions
back on, your Watches reappear with their original library destinations.
Opening the page does not start a download. A subsequent refresh can add a
series that now meets its Watch rules.

## Development

Contributor setup, validation commands, coding standards, and workflow details
live in the repo docs:

- `CONTRIBUTING.md`
- `docs/development/ARCHITECTURE_OVERVIEW.md`
- `docs/development/CODE_STANDARDS.md`
- `docs/development/DATABASE_STANDARDS.md`
- `docs/development/SECURITY_STANDARDS.md`
- `docs/development/INFRASTRUCTURE.md`
- `docs/development/DESIGN_SYSTEM.md`


## Security

Private vulnerability reporting and deployment security guidance are covered in
`SECURITY.md`.


## License

Pullbox is licensed under GPL-3.0-or-later. See `LICENSE` for details.
