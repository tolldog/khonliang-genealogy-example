# Deploy genealogy on tolltop-ai

The production bus at `http://localhost:8788` supervises `genealogy-primary` as
`khonliang`. The laptop's MCP client starts a separate SSH stdio process as the
same user. Neither process writes to Ancestry, the master tree.

| Path on tolltop-ai | Purpose |
| --- | --- |
| `/opt/khonliang/src/khonliang-genealogy-example` | Git clone of `origin`, detached at the deployed `main` commit; no personal data |
| `/opt/khonliang/agents/genealogy/.venv` | Shared Python environment |
| `/opt/khonliang/agents/genealogy/config.yaml` | Host config, seeded once |
| `/opt/khonliang/agents/genealogy/data/snapshots/current.ged` | Symlink to the active GEDCOM |
| `/opt/khonliang/agents/genealogy/data/{knowledge.db,evidence.db}` | Shared SQLite overlay |
| `/opt/khonliang/agents/genealogy/data/cache` | External lookup cache |
| `/opt/khonliang/backups/genealogy` | Private SQLite backups |

## Code updates (git mode)

Production deploys merged `main` with `khonliang-deploy`, run on `tolltop-ai`
as `ttoll` (its GitHub key is lent to `khonliang` through an ephemeral
ssh-agent). Back up the overlay first, then:

```sh
cd ~/dev/khonliang-deploy
m=/opt/khonliang/src/khonliang-genealogy-example/deploy/genealogy.deploy.yaml
PYTHONPATH=src python3 -m khonliang_deploy --manifest "$m" --dry-run
PYTHONPATH=src python3 -m khonliang_deploy --manifest "$m"
```

It fetches `origin main`, checks out the commit detached, reinstalls the
package without dependencies, smoke-tests the imports, and restarts
`genealogy-primary` on the bus. Use `--ref <sha>` to deploy or roll back to a
specific commit. Don't pass `--sync-deps` (see the dependency note below).
Reconnect laptop SSH MCP sessions afterwards; the bus restart does not restart
them.

## Host bootstrap

`scripts/deploy-tolltop.sh` provisions a host: agent directories, venv,
host-local libraries, config, and the first snapshot. When the source path is
already a Git clone it skips mirroring and only re-provisions; before cutover
it mirrors the laptop worktree. From the laptop's engine worktree, using
non-interactive SSH and sudo access:

```sh
bash -n scripts/deploy-tolltop.sh
bash scripts/deploy-tolltop.sh --dry-run --first-install
bash scripts/deploy-tolltop.sh --first-install
```

Without a Git clone at the source path, the script mirrors the current
worktree, including uncommitted changes, without contacting GitHub. It installs host-local sibling libraries and pins MCP to
`>=1.26,<2`. It seeds `config.yaml` from `deploy/config.tolltop.yaml` only if
absent. `--first-install` copies `/home/ttoll/genealogy/data/Toll Family Tree.ged`
to `data/snapshots/initial.ged` if needed, without modifying the original or
changing any existing `current.ged` selection. The script checks both imports
and the configured GEDCOM's person count, updates the bus install record from
the agent directory, and restarts the agent. The restart route also starts a
new install. A healthy registration from the new process is printed before the
script exits. Reconnect the laptop MCP client and run `tree_summary` on both
interfaces. Use `snapshot_register` to record the active export in the overlay.

### Converting a mirror to a Git clone

Back up the overlay, clone the SSH origin as `ttoll` into a temporary
directory, move the mirror to `/opt/khonliang/backups/genealogy/`, move the
clone to the source path, and `chown -R khonliang:khonliang` it. Agent data,
config, and venv paths don't change. Then run `khonliang-deploy` as above.

### Dependencies

The manifest's `entrypoint` and `sibling_libs` are bootstrap metadata; regular
`khonliang-deploy` does not use `sibling_libs`. Preserve the local dependency
installs in the existing venv: don't pass `--sync-deps`. The current engine
package declares two Git URLs, so if `pyproject.toml` changes, generic deploy
would automatically try to install from GitHub. Review and update the venv
from approved local sources before deploying such a change; use the manual
`--no-deps` install and restart sequence below if those URLs are still present.

## Import a new Ancestry snapshot

From the laptop, set `export_file` to the downloaded GEDCOM and `snapshot` to
the export date (`YYYY-MM-DD.ged`). Upload to a private staging file outside
any source checkout. The host command refuses to replace an existing export
with that name; use a different name for another export on the same day.

```bash
export_file=/path/to/download.ged
snapshot=$(date +%F).ged
upload=$(ssh -o BatchMode=yes tolltop-ai 'mktemp /home/ttoll/genealogy-upload.XXXXXXXX')
scp -o BatchMode=yes "$export_file" "tolltop-ai:$upload"
ssh -o BatchMode=yes tolltop-ai bash -s -- "$upload" "$snapshot" <<'REMOTE'
set -euo pipefail
snapshots=/opt/khonliang/agents/genealogy/data/snapshots
sudo -n test ! -e "$snapshots/$2"
sudo -n install -o khonliang -g khonliang -m 640 "$1" "$snapshots/$2"
sudo -n -u khonliang ln -s "$2" "$snapshots/.current-$$"
sudo -n -u khonliang mv -Tf "$snapshots/.current-$$" "$snapshots/current.ged"
rm -- "$1"
REMOTE
```

On `genealogy-primary`, call `reload` with no arguments (or restart it via
`POST /v1/install/genealogy-primary/restart`). Close and reconnect the laptop
MCP session so it loads the new snapshot. Run `tree_summary` on both interfaces
and `snapshot_register` on either one. Retain earlier exports for rollback.

## Back up the overlay

On `tolltop-ai`, use SQLite's `.backup` (requires the `sqlite3` CLI) rather than
copying a live database or its WAL files. Pause research writes if the two
backups must reflect the same point in the workflow. Once both databases exist:

```sh
set -eu
agent=/opt/khonliang/agents/genealogy
backup=/opt/khonliang/backups/genealogy/$(date -u +%Y%m%dT%H%M%SZ)
sudo -n install -d -o khonliang -g khonliang -m 750 "${backup%/*}" "$backup"
for db in knowledge.db evidence.db; do
    sudo -n -u khonliang sqlite3 -readonly "$agent/data/$db" \
        '.timeout 5000' ".backup '$backup/$db'"
    sudo -n -u khonliang chmod 640 "$backup/$db"
done
sudo -n -u khonliang readlink "$agent/data/snapshots/current.ged"
printf 'Backup: %s\n' "$backup"
```

Record the printed snapshot filename and deployed revision with the backup.
GEDCOMs and database backups are private; do not put them in Git.

## Rollback

- **Snapshot only:** Make a temporary relative symlink to the previous retained
  GEDCOM and replace `current.ged` with `mv -Tf` as in the import procedure.
  Reload the bus agent, reconnect SSH MCP, and check `tree_summary`.
- **Code:** Run `khonliang-deploy --manifest ... --ref <last-good-sha>`. If the automatic dependency sync would pull the Git URL
  dependencies, check out the known-good commit on the host clone as the source
  owner and reinstall manually with the existing host-local dependencies:

  ```sh
  src=/opt/khonliang/src/khonliang-genealogy-example
  py=/opt/khonliang/agents/genealogy/.venv/bin/python
  sudo -n -H -u khonliang "$py" -m pip install --no-deps --force-reinstall "$src"
  sudo -n -H -u khonliang "$py" -c 'import genealogy_agent.bus_agent; import genealogy_agent.mcp_server'
  curl -fsS -X POST http://localhost:8788/v1/install/genealogy-primary/restart
  ```

  Reconnect MCP and verify the agent through `GET /v1/services` and both
  `tree_summary` calls.
- **Overlay if needed:** Stop all MCP sessions and the bus agent (`POST
  /v1/install/genealogy-primary/stop`) before restoring. Back up the current
  overlay separately. With both writers stopped, remove the obsolete `-wal`,
  `-shm`, and `-journal` sidecars for the databases being restored, and install
  the matching backup pair over the live databases with `sudo install -o
  khonliang -g khonliang -m 640`. Restore the matching GEDCOM selection if needed,
  start the bus agent (`POST /v1/install/genealogy-primary/start`), reconnect MCP,
  and verify the tree and overlay.

## SSH MCP and optional NARA credentials

The workspace `.mcp.json` uses this command; the absolute config paths allow
startup from the SSH login directory:

```sh
ssh -o BatchMode=yes tolltop-ai 'sudo -n -u khonliang /opt/khonliang/agents/genealogy/.venv/bin/python -m genealogy_agent.mcp_server --config /opt/khonliang/agents/genealogy/config.yaml'
```

NARA is disabled by default. To enable it, set `external.nara_enabled` in the
host config and provide `NARA_API_KEY` to the launch environment using protected
host configuration only. For the bus, use a `khonliang-bus.service` systemd
drop-in with an `EnvironmentFile` path such as
`/opt/khonliang/etc/genealogy/nara.env`; coordinate the bus restart, then restart
`genealogy-primary` so it inherits the environment. SSH stdio does not inherit
systemd's environment. If NARA is needed there too, configure the host-side
MCP launcher to inject that variable from a protected environment file as
`khonliang`; never put values in `.mcp.json`, YAML, Git, or shell command lines.
