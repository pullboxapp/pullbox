# Start a new Pullbox library on PostgreSQL (experimental)

**SQLite is the only officially supported database for Pullbox v2.0.**
PostgreSQL is experimental. Use this guide only for a new, disposable test
library, not for production. For a supported installation, follow the
[SQLite setup](../README.md).

Starting an empty database does not transfer series, files, accounts or import
history. To test a transfer, use the [migration rehearsal](sqlite-postgresql-migration.md)
with an isolated copy.

The [standalone Compose example](../docker/docker-compose.postgres.yml) runs
one Pullbox instance and a private database. PostgreSQL has no published port.
The example creates separate, project-scoped volumes for the database, app
state, comics, downloads and imports; it does not mount your current library.
The database administrator and Pullbox use different credentials.

Use the Compose instructions below for the packaged installation. To run
Pullbox as a process on your host, skip to [Install from source](#install-from-source).

## Prepare the stack

1. Create a **new private directory** outside your existing stack and copy the
   example there as `compose.yaml`. Run the commands below in that directory.
   Choose an unused Compose project name and host port. The example's default
   project name is `pullbox-pg`. Keep the chosen name for subsequent starts:
   changing it selects different volumes.
2. In that directory create a private `.env` file (owner read/write only).
   Set the following values. Choose two **different** random passwords in your
   password manager; long hexadecimal values avoid Compose quoting issues.
   Do not use these placeholders as passwords or commit this file.

   ```dotenv
   COMPOSE_PROJECT_NAME=pullbox-pg
   PULLBOX_IMAGE=<your PostgreSQL-capable Pullbox v2 image tag or digest>
   PULLBOX_PG_HOST_PORT=8585
   PULLBOX_PG_ADMIN_PASSWORD=<random database administrator password>
   PULLBOX_PG_APP_PASSWORD=<different random application role password>
   ```

3. Run `docker compose config --quiet` to check the configuration without
   printing the passwords. Protect the file, its backups and access to Docker:
   someone who can inspect the running containers can read their environment.
   PostgreSQL 18 is the example default. For PostgreSQL 16, set **both**
   `PULLBOX_PG_IMAGE=postgres:16-bookworm` and
   `PULLBOX_PG_VOLUME_ROOT=/var/lib/postgresql/data` before first startup so
   the named volume uses that image's data mount. Do not change the major
   version or mount on an initialized volume as an upgrade.

## Create the database and sign in

Start **only the database**. The next two commands are one-time provisioning;
do not rerun them on restart. If the role or database already exists on what
you thought was a new installation, stop and check the project and volumes.

```sh
docker compose up -d --wait db
docker compose exec db createuser -U postgres --no-superuser --no-createdb --no-createrole --pwprompt pullbox
docker compose exec db createdb -U postgres --owner=pullbox --template=template0 pullbox
docker compose up -d --wait pullbox
```

At the `createuser` prompts enter the **application role** password from
`.env`, not the database administrator password. Pullbox owns only its
application database and can create and migrate its schema without cluster
administrator privileges. A role password mismatch prevents startup; creating a
new database or deleting a volume is not the fix.

On the Docker host, open `http://127.0.0.1:8585` (or your chosen port).
Create your Pullbox administrator account and sign in. This is a **third,
separate credential**. Check **System > About > Database** for PostgreSQL and
its server version. If you are testing from another computer, use an SSH
tunnel or your existing authenticated HTTPS reverse proxy; do not publish the
database port to reach the web UI.

For a fresh-install persistence check, run `docker compose down`, then
`docker compose up -d --wait` in the same project. Sign in with the same
account. You should not be asked to create it again. **Do not add `-v` or
`--volumes`: that removes the database, app state and managed media in this
example.** If setup reappears unexpectedly, stop and check the project name,
database and mounted volumes before creating anything.

## Storage and backups

The `pgdata` volume contains the database; `appdata` contains the application
key and other durable state. Keep both, along with the media volumes. If you
need host-visible folders for imports or a download client, configure those
mounts before using the library and grant Pullbox's UID/GID `65532:65532`
the necessary access. Replacing a populated volume with an empty bind mount
hides its contents; it does not move them. A GCD Local catalog, if used, is
still a separate read-only SQLite file, not part of PostgreSQL.

Set up a [PostgreSQL backup and restore rehearsal](sqlite-postgresql-migration.md#back-up-and-restore-a-postgresql-library).
Pullbox's SQLite backup ZIPs do not back up PostgreSQL.

This example keeps the database on one Docker host. For a separately hosted
server, use a dedicated database owner, private networking, a hostname covered
by the server certificate, and TLS with certificate and hostname verification.
For the asyncpg connection, supply `PGSSLMODE=verify-full` and
`PGSSLROOTCERT` pointing to the trusted CA mounted read-only in Pullbox. Do
not disable verification to work around a hostname or CA mismatch. See
[PostgreSQL TLS verification](https://www.postgresql.org/docs/18/libpq-ssl.html)
and the [asyncpg connection reference](https://magicstack.github.io/asyncpg/current/api/index.html#connection).

## Install from source

Use this path for a **fresh library only**, on a POSIX host with Python 3.14
and PostgreSQL 16 or 18. Docker is not required. The packaged image also
includes helpers for archive and PDF handling; installing the Python package
alone does not install those programs.

1. Have your database administrator provision a **new, empty UTF-8 database**
   owned by a dedicated login without superuser, create-role or create-database
   privileges. The example below uses the role and database name `pullbox`.
   Do not point these commands at an existing library or an offline migration stage.
2. As the unprivileged OS account that will run Pullbox, open a shell in a clean
   copy of the **matching v2 release source**, containing `pyproject.toml` and
   `alembic/alembic.ini`. Keep this tree: the Python wheel alone does not
   contain the migration directory. Create a **new** private state directory
   outside the source tree. If it already exists or any command fails, stop.

   ```sh
   umask 077
   export PB_HOME="$HOME/pullbox-v2"
   mkdir -m 700 "$PB_HOME" &&
     python3.14 -m venv "$PB_HOME/venv" &&
     "$PB_HOME/venv/bin/python" -m pip install '.[postgres]' &&
     "$PB_HOME/venv/bin/python" -m pip check
   ```

3. Using a private editor or your secret manager, create `$PB_HOME/pgpass`
   with mode `600`. Its line is `host:port:database:username:password`;
   the first four fields must match your database URL. Keep the password
   out of the URL, shell history and logs. In that same shell, export the
   settings below, adjusting the database address and unused web port. For
   a remote database use its certificate hostname, append `?ssl=verify-full`
   to the URL and set `PGSSLROOTCERT` to the trusted CA file. Keep this
   environment for the running service as well as the migration commands;
   a source-tree `.env` file alone does not configure Alembic.

   ```sh
   export PGPASSFILE="$PB_HOME/pgpass"
   export PULLBOX_DB_URL='postgresql+asyncpg://pullbox@127.0.0.1:5432/pullbox'
   export PULLBOX_DATA_DIR="$PB_HOME/data" PULLBOX_LIBRARY_ROOT="$PB_HOME/comics"
   export PULLBOX_LOGS_DIR="$PB_HOME/data/logs" PULLBOX_TEMP_DIR="$PB_HOME/data/tmp"
   export PULLBOX_BACKUP_DIR="$PB_HOME/data/backups" PULLBOX_COVERS_DIR="$PB_HOME/comics/.covers"
   export PULLBOX_BIND_ADDRESS=127.0.0.1 PULLBOX_PORT=8585
   export PULLBOX_BASE_URL="http://127.0.0.1:$PULLBOX_PORT"
   mkdir -p "$PULLBOX_LOGS_DIR" "$PULLBOX_TEMP_DIR" "$PULLBOX_BACKUP_DIR" "$PULLBOX_COVERS_DIR"
   ```

4. From the release source directory, check the empty destination **before**
   creating tables. The check reads the URL on standard input. If it refuses
   the target, do not skip it, delete existing data, or stamp the database.

   ```sh
   printf '%s\n' "${PULLBOX_DB_URL:?}" |
     "$PB_HOME/venv/bin/python" -m pullbox.cli migration-check-target --url-stdin &&
     "$PB_HOME/venv/bin/python" -m alembic -c alembic/alembic.ini upgrade head &&
     "$PB_HOME/venv/bin/python" -m alembic -c alembic/alembic.ini current &&
     "$PB_HOME/venv/bin/python" -m alembic -c alembic/alembic.ini heads
   ```

5. Confirm `current` and `heads` report the same single revision. Start the
   app with `"$PB_HOME/venv/bin/python" -m pullbox`, open `PULLBOX_BASE_URL`,
   create your Pullbox account and sign in. **System > About > Database** should
   show PostgreSQL and its version. Restart only the app, with the same account,
   environment and paths; sign in again without repeating setup or the empty-target
   check. If setup reappears, stop and check the connection and state directory.

Back up PostgreSQL **and** the matching state and media, including the key
in `config.xml` or your configured secret. Follow the
[PostgreSQL backup and restore procedure](sqlite-postgresql-migration.md#back-up-and-restore-a-postgresql-library).
