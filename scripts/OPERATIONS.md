# Release tools

`release_tools.py plan` and `package` are local operations. `deploy` and
`rollback` explicitly connect to the configured server. No external backup
storage or transport is configured by these tools.

## Dependencies and CI

The production image uses the Python image digest in `Dockerfile`, hashed
`requirements.lock` and `build-requirements.lock`. `uv.lock` is the source for
the runtime/development exports; `scripts/build-requirements.in` pins the build
backend and wheel tooling. To update them intentionally:

```sh
uv lock --upgrade
python scripts/update_locks.py
python -m pytest
```

The image also installs Grok CLI using the version, platform-specific SHA-256
and size in `scripts/grok-cli.lock.json`; no remote installer is executed.
`scripts/install_grok.py` verifies the decompressed binary before installing
it. Update that lock intentionally and verify the new image before release.
The Compose `grok-state` named volume belongs to the existing project, so
credentials survive versioned releases. It is separate from SQLite backups;
never put its `auth.json` in a release archive. See
[`docs/grok-production.md`](../docs/grok-production.md) for initial device login.

CI checks export freshness, Ruff F, pytest, image construction, and offline
SQLite and HTTP API startup. Main protection requires the `test-and-build` context from
GitHub Actions (app ID 15368) and an up-to-date branch, including administrators.
Force pushes and deletion of main are disabled. Use a `codex/...` branch and
a PR with a successful check for further changes. The workflow itself does
not change GitHub protection settings. The acceptance record is in
[`docs/r3-r4-acceptance.md`](../docs/r3-r4-acceptance.md).

## Deployment

The existing `.deploy.json` format is supported: `server`, `port`, `remoteDir`,
`keyPath`; an optional `project` selects the existing Compose project name
(default `schedule-bot`). Keep this file and SSH keys out of Git. The server
must already have Python 3.14+, Docker/Compose, its own `.env`, a writable
`data/` and exactly one existing bot container. `DATABASE_PATH` must resolve
inside `/app/data`. The bot is the sole database writer. The release driver
stops Compose API readers as well as the bot before database maintenance.

```powershell
./deploy.ps1 -Plan
./deploy.ps1 -PackageDirectory ../release-artifact
./deploy.ps1
```

Deployment requires a clean committed working tree. It packages the selected
commit, rejects private files and symlinks, verifies a hash manifest, builds
from a NEW release directory, and labels/tags the image with the full commit.
Deleting a source module therefore also removes it from the next image.

After building, the driver checks `grok --no-auto-update --version` offline
as the image's unprivileged user before touching the running bot. A CLI
preflight failure leaves the existing container running.
The driver then saves the previous image and Compose file, stops
the bot, makes a verified SQLite snapshot, and rehearses initialization on a
copy in a container with no network, a read-only data mount and no production
environment file. It then starts the exact image ID and requires a fresh
`schedule-bot health --json` response for polling, worker and scheduler, with
the expected schema and no container restarts. Failure restores the old image
and snapshot. Snapshots are kept under `data/deployment-snapshots`; release
manifests/state are under `releases/<SHA>-<UTC timestamp>/`.

To include the optional HTTP API in releases, set `COMPOSE_PROFILES=api` in the
server's `.env`. After the bot passes readiness, the driver starts the API from
the same image and waits for its Compose healthcheck. Deploy and rollback report
the API status separately as `ready`, `disabled`, or `unavailable`. An API startup
failure leaves the healthy bot release active. See [API deployment and
HTTPS](../docs/SCHEDULE_API.md) for manual startup and disabling the profile.

The current release pointer is `.current-release.json`. Deployments use the
same Compose project/service as the original installation; the old root
`src/` directory is never used as the new build context. To inspect the running
instance, use the Compose path recorded in this pointer, or `docker ps`.
Do not run the old root `docker compose up --build` after a versioned release:
that would switch back to its old source tree.

The deployment lock `.deployment.lock` blocks simultaneous operations. If a
machine/process dies, first inspect containers, state and the saved database;
remove an abandoned lock only after confirming no deployment is running.

## Rollback and restore drills

```powershell
./deploy.ps1 -RollbackRelease '<SHA>-<UTC timestamp>'
```

An incompatible schema restores the pre-release snapshot together with the
previous image. For the same schema, manual rollback keeps current data;
`-RestoreDatabase` explicitly restores its snapshot too. Automatic rollback
after a failed switch restores the snapshot. A snapshot rollback discards
changes since its creation and can repeat external notifications whose
`sent` state was recorded after that time. Use an isolated database and fake
Telegram API for rehearsal. Never run a second polling bot on a real token.

The driver starts the API after the previous bot passes readiness if the
previous Compose file supports the `api` profile and the profile is active.

The failed database is preserved separately before an in-place restore;
its WAL/SHM are saved under `.original-wal`/`.original-shm` names and are not
attached to the restored database. Old images without the heartbeat command
are checked for a stable container and a polling-start log on rollback.

Before changing the working database, restore verifies both the preserved
original (including committed WAL transactions) and the snapshot candidate,
and prepares an independent original recovery file. If a sidecar move or the
main replacement fails, moved sidecars are copied back, retaining diagnostics.
If verification fails after replacement, the prepared standalone original is
published instead; the old WAL is never attached to that consolidated copy.
The published fingerprint must match the snapshot, and rollback of a valid
original is checked against its original fingerprint.

The initial exception is re-raised with notes for secondary rollback/cleanup
errors and recovery paths. If compensation fails, the preserved original,
available sidecar diagnostics and any remaining `.restore-original-*` recovery
file are kept (a successfully published recovery file becomes the main DB).
Do not restart database users after such an error until the working set has
been inspected and recovered. A filesystem refusal can also leave a candidate
that could not be removed; its cleanup failure is recorded in the same notes.
Corrupt originals retain the existing raw-byte preservation path and cannot
receive integrity/fingerprint guarantees.

This is compensation for reported operation failures while all database users
are stopped, not a crash-atomic transaction across the main file, WAL and SHM.
There is no durable multi-file journal or file/directory fsync protocol here.
Power loss, process termination, concurrent database users and repeated storage
failures can require manual recovery from the retained files. Tests use local
temporary databases and injected failures; they do not qualify network
filesystems, storage hardware or crash/power-loss recovery.

Offline restore drills always create a NEW destination and refuse overwrite:

```sh
python scripts/backup_tools.py verify path/to/backup.db
python scripts/backup_tools.py restore path/to/backup.db isolated/restored.db
```

Both operations verify SQLite integrity and foreign keys. Reports include only
schema, row counts, column names and hashes; they do not include row contents.
The public restore command never replaces a working database. Local copies do
not protect against losing the whole server; external backups remain outside
the scope of this implementation.
