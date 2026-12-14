# Private DRIFT adapter (Docker Compose)

This configuration runs the actual read-only HTTP adapter, not the general-purpose MCP bridge or a public inference service. It binds port 8000 to loopback only and keeps application state in the named `drift-state` Docker volume. No Google Cloud, SQL proxy, or removable-drive paths are needed.

Before starting, supply `DRIFT_PLUGIN_TOKEN` and `DRIFT_VAULT_SECRET` via a private environment or an untracked, access-restricted environment file. Generate strong values locally and keep the vault secret stable across restarts. Never put either value into the browser, frontend bundle, or Git.

<!-- coderabbit-ai-generated:v1 -->

<!-- coderabbit-ai-generated-section:v1:56573331f5d5c2bce87dc6fa4988a22f0cf0497dc62c6138f6d2d4a14b63aaac -->

## Upgrade from a host directory

The old Compose file mounted `~/.drift_os` at `/root/.drift_os`. The new service
uses `/var/lib/drift` as its state root. Docker does not copy the old bind mount
into the named volume.

Before starting the new service, stop the old container and any host processes
that write to `~/.drift_os`. Back up that directory, including SQLite sidecar
files. Keep the same vault secret. If your storage configuration refers to
external mounts, back those up too and configure equivalent paths before starting
the new service.

From the new checkout, run this once with the same Compose project name and
environment you will use to start the service:

```sh
test -d "$HOME/.drift_os" &&
docker compose build drift-core &&
docker compose run --rm --no-deps --entrypoint /bin/sh \
  --volume "$HOME/.drift_os:/legacy-drift:ro" drift-core -ec '
    test -n "$(ls -A /legacy-drift)" || { echo "Legacy state is empty" >&2; exit 1; }
    test -z "$(ls -A /var/lib/drift)" || { echo "Destination already contains state" >&2; exit 1; }
    cp -a /legacy-drift/. /var/lib/drift/
  '
```

Start the service only after the copy succeeds. If the volume already contains
state or the copy fails partway through, preserve both copies and use a fresh
Compose project or reconcile the data offline before starting. Keep the backup
until you confirm the adapter can recall existing memory. If both the legacy and
canonical SQLite files already exist, the upgrade keeps the canonical file and
does not merge the two. Preserve both copies and reconcile any divergent writes
offline before retiring the legacy file.

## Start the adapter

```sh
docker compose config --quiet
docker compose up -d --build
docker compose ps
```

The adapter provides authenticated `GET /health` and `POST /memory/search`. It does not provide live chat or telemetry yet. Keep the token server-side; a future authenticated proxy can connect a reviewed UI to it.

`docker compose down` stops the service while retaining the named volume. Do not use `down --volumes` on a real installation. Do not expose port 8000 to the public Internet.

<!-- /coderabbit-ai-generated:v1 -->

CI uses a disposable Compose project with fresh credentials and a separate volume to test real HTTP authentication and memory recall after container recreation. Its cleanup deletes only that disposable volume. The standard image entrypoint remains unchanged.
