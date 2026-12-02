#!/bin/bash
# backup.sh — hot backup of CardFactory (app database + Anki sync collections), e.g. nightly.
#
# 1. optional "start" ping to a monitoring URL (HC_URL, e.g. Healthchecks.io);
# 2. stops the `sync` service: anki.syncserver keeps its collections exclusively locked,
#    nobody else can read them while it runs (a few seconds of downtime);
# 3. runs the `backup` service (Compose profile) → ${CARDFACTORY_DATA}/backups, 7 kept,
#    each SQLite copy integrity-checked, with a MANIFEST.json (sizes, SHA-256);
# 4. always restarts `sync` (trap), even if the backup failed;
#    without a sync account in .env (SYNC_USER1 empty), `sync` is not used: steps 2 and 4 are skipped;
# 5. success or "/fail" ping, and an exit code for systemd's OnFailure=.
# The monitoring URL is a secret: it is never printed.
#   STACK=/path/to/cardfactory  COMPOSE="docker compose"  HC_URL=…  deploy/backup.sh
set -uo pipefail

STACK=${STACK:-$(cd "$(dirname "$0")/.." && pwd)}
COMPOSE=${COMPOSE:-docker compose}
cd "$STACK" || { echo "stack not found: $STACK" >&2; exit 1; }

ping_hc() {   # $1 = "" (success), "/start" or "/fail"
  [ -n "${HC_URL:-}" ] || return 0
  curl -fsS -m 15 --retry 3 -o /dev/null "${HC_URL}$1" 2>/dev/null || echo "warning: monitoring ping$1 not sent" >&2
}

restart_sync() {
  $COMPOSE start sync >/dev/null 2>&1 || echo "FAILED: restarting the sync service" >&2
}

ping_hc /start
if grep -qE "^SYNC_USER1=[\"']?[^\"'[:space:]]" .env; then   # only tested, never printed
  $COMPOSE stop sync >/dev/null 2>&1 || { echo "FAILED: stopping the sync service" >&2; ping_hc /fail; exit 1; }
  trap restart_sync EXIT
fi

if $COMPOSE --profile backup run --rm backup; then
  ping_hc ""
  exit 0
fi
echo "FAILED: CardFactory backup" >&2
ping_hc /fail
exit 1
