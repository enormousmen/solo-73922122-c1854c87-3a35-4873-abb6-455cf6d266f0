#!/usr/bin/env bash
# End-to-end demo on Docker Compose.
#
#   ./scripts/demo.sh          # build + start, run the scripted scenario
#   ./scripts/demo.sh --keep   # same, but leave the stack running afterwards
#   ./scripts/demo.sh --down   # remove the stack and its local state
#
# Requires Docker with the Compose plugin.
set -euo pipefail

cd "$(dirname "$0")/.."

BASE="${BASE:-http://127.0.0.1:8000}"
MODE="stop"

case "${1:-}" in
  --keep) MODE="keep" ;;
  --down) MODE="down" ;;
  "") ;;
  *) echo "usage: $0 [--keep|--down]" >&2; exit 2 ;;
esac

if ! command -v docker >/dev/null 2>&1; then
  echo "docker not found; cannot run the Compose demo in this environment." >&2
  echo "Run the app directly instead:" >&2
  echo "  pip install -r requirements.txt" >&2
  echo "  CONFIG_ROOT=./runtime uvicorn app.main:app --host 127.0.0.1 --port 8000" >&2
  echo "  BASE=http://127.0.0.1:8000 python3 scripts/scenario.py" >&2
  exit 1
fi

# Make container-written files land as the invoking user, so ./runtime is
# readable/cleanable from the host.
export HOST_UID="${HOST_UID:-$(id -u)}"
export HOST_GID="${HOST_GID:-$(id -g)}"

cleanup() {
  if [[ "$MODE" == "stop" ]]; then
    docker compose down --remove-orphans >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

docker compose down --remove-orphans >/dev/null 2>&1 || true
reset_runtime() {
  rm -rf ./runtime
  mkdir -p ./runtime
  touch ./runtime/.gitkeep
}

if [[ "$MODE" == "down" ]]; then
  reset_runtime
  echo "stack removed and ./runtime cleared"
  exit 0
fi

# Start from a known generation 1. The gateway initialises the volume and
# takes the initial subPath pin on startup.
reset_runtime

echo "== building and starting gateway =="
docker compose up -d --build gateway

echo "== waiting for health =="
for _ in $(seq 1 90); do
  if curl -fsS "$BASE/api/health" >/dev/null 2>&1; then
    echo "gateway healthy at $BASE"
    break
  fi
  sleep 1
done
curl -fsS "$BASE/api/health" >/dev/null || {
  docker compose logs --no-color gateway || true
  echo "gateway did not become healthy" >&2
  exit 1
}

echo
echo "== running scenario inside the Compose network =="
docker compose --profile demo run --rm scenario

echo
echo "== compose status =="
docker compose ps

echo
echo "Page: $BASE/"
echo "Host-visible files: ./runtime/volume (directory mount), ./runtime/pinned (subPath pin)"
echo "Combined mount:    readlink runtime/combined && find runtime/combined -type f"
echo "Inspect:  ls -l runtime/volume && readlink runtime/volume/..data"
echo "Logs:     docker compose logs -f gateway"

if [[ "$MODE" == "keep" ]]; then
  echo "Stack left running. Stop with: docker compose down"
fi
