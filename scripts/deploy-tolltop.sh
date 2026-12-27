#!/usr/bin/env bash
set -euo pipefail

usage() {
    printf 'Usage: %s [--dry-run] [--first-install]\n' "${0##*/}"
}

dry_run=false
first_install=false
while (($#)); do
    case "$1" in
        --dry-run) dry_run=true ;;
        --first-install) first_install=true ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; exit 2 ;;
    esac
    shift
done

repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
source=/opt/khonliang/src/khonliang-genealogy-example
agent=/opt/khonliang/agents/genealogy
ssh_cmd=(ssh -o BatchMode=yes tolltop-ai)
exclude=(
    --exclude='.git' --exclude='data/' --exclude='*.db*' --exclude='*.ged'
    --exclude='__pycache__/' --exclude='.venv/' --exclude='venv/'
    --exclude='.env*' --exclude='*.egg-info/' --exclude='.pytest_cache/'
    --exclude='.ruff_cache/' --exclude='build/' --exclude='dist/'
)

if "$dry_run"; then
    printf 'Would stage %s on tolltop-ai, then sudo rsync it into %s.\n' "$repo" "$source"
    printf 'Would create %s/{.venv,data/snapshots,data/cache} as needed.\n' "$agent"
    printf 'Would install host-local libraries, pinned MCP, and the genealogy package.\n'
    printf 'Would install %s/config.yaml only if absent.\n' "$agent"
    if "$first_install"; then
        printf 'Would seed data/snapshots/initial.ged from the legacy GEDCOM and link current.ged if absent.\n'
    fi
    printf 'Would smoke-test imports and person count, register and restart genealogy-primary, then print bus status.\n'
    exit 0
fi

staging=$("${ssh_cmd[@]}" 'mktemp -d /tmp/genealogy-deploy.XXXXXXXX')
cleanup() {
    "${ssh_cmd[@]}" "rm -rf -- '$staging'" || true
}
trap cleanup EXIT
rsync -a "${exclude[@]}" -e 'ssh -o BatchMode=yes' "$repo/" "tolltop-ai:$staging/"

printf -v remote_args ' %q' "$staging" "$source" "$agent" "$first_install" "${exclude[@]}"
"${ssh_cmd[@]}" "bash -s --$remote_args" <<'REMOTE'
set -euo pipefail
umask 027
staging=$1
source=$2
agent=$3
first_install=$4
shift 4
owner=(sudo -n -H -u khonliang)
python=$agent/.venv/bin/python
config=$agent/config.yaml
snapshots=$agent/data/snapshots
bus=http://localhost:8788
id=genealogy-primary

sudo -n install -d -o khonliang -g khonliang -m 750 \
    "$source" "$agent" "$agent/data" "$snapshots" "$agent/data/cache"
if sudo -n test -d "$source/.git"; then
    # Git mode: code comes from khonliang-deploy; never mirror a worktree over the clone.
    printf 'Git checkout at %s: skipping mirror (deploy code with khonliang-deploy).\n' "$source"
else
    sudo -n rsync -a --delete --chown=khonliang:khonliang --chmod=D750 \
        "$@" "$staging/" "$source/"
fi

if [[ ! -x "$python" ]]; then
    "${owner[@]}" python3 -m venv "$agent/.venv"
fi
"${owner[@]}" "$python" -m pip install \
    -e /opt/khonliang/src/khonliang-bus-lib \
    '/opt/khonliang/src/ollama-khonliang[mcp,reporting]' 'mcp>=1.26,<2' \
    'websockets>=12.0' 'ddgs>=9.0' 'beautifulsoup4>=4.12' 'requests>=2.31' 'pyyaml>=6.0'
"${owner[@]}" "$python" -m pip install --no-deps -e "$source"

if [[ ! -e "$config" && ! -L "$config" ]]; then
    sudo -n install -o khonliang -g khonliang -m 640 "$source/deploy/config.tolltop.yaml" "$config"
fi
if "$first_install" && [[ ! -e "$snapshots/current.ged" && ! -L "$snapshots/current.ged" ]]; then
    if [[ ! -e "$snapshots/initial.ged" ]]; then
        sudo -n install -o khonliang -g khonliang -m 640 \
            '/home/ttoll/genealogy/data/Toll Family Tree.ged' "$snapshots/initial.ged"
    fi
    "${owner[@]}" ln -s initial.ged "$snapshots/current.ged"
fi

cd /tmp
verify_import=$("${owner[@]}" "$python" -c \
    'import sys, yaml; print(yaml.safe_load(open(sys.argv[1]))["verify_import"])' \
    "$source/deploy/genealogy.deploy.yaml")
"${owner[@]}" "$python" -c "$verify_import"
"${owner[@]}" "$python" -c '
import sys
from genealogy_agent.config import load_config
from genealogy_agent.forest import load_forest_from_config

tree = load_forest_from_config(load_config(sys.argv[1])).default_tree
if tree is None or not tree.persons:
    raise SystemExit("Configured GEDCOM did not load any people; see the first-install instructions.")
print(f"Configured GEDCOM: {len(tree.persons)} people")
' "$config"

cd "$agent"
"${owner[@]}" "$python" -m genealogy_agent.bus_agent install --id "$id" --bus "$bus" --config "$config"
# On the bus restart is stop + start, including for a new install. HTTP 200 may carry an error.
launch=$(curl -fsS --max-time 15 -X POST "$bus/v1/install/$id/restart")
"$python" - "$bus" "$id" "$launch" <<'PY'
import json
import subprocess
import sys
import time

bus, agent_id, launch = sys.argv[1:]
launched = json.loads(launch)
if launched.get("status") != "started":
    raise SystemExit(f"Bus restart failed: {launch}")

# A successful spawn precedes the agent's asynchronous bus registration.
deadline = time.monotonic() + 20
while True:
    services = json.loads(subprocess.check_output([
        "curl", "-fsS", "--max-time", "3", f"{bus}/v1/services",
    ]))
    service = next((row for row in services if row["id"] == agent_id), {})
    if service.get("pid") == launched["pid"] and service.get("status") == "healthy":
        print(json.dumps(service, indent=2))
        break
    if time.monotonic() >= deadline:
        raise SystemExit(f"Agent did not register healthy on the bus: {service or launch}")
    time.sleep(1)
PY
REMOTE
