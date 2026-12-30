#!/usr/bin/env bash
# Ask the Pi to update itself the next time the vehicle is parked.
#
#   scripts/queue_pi_update.sh                    # queue it
#   scripts/queue_pi_update.sh --remind-if-flash A B  # only say so, when A..B
#                                                 # changed a flash history
#
# scripts/push.sh runs the second form after every push: a flash record the Pi
# does not have leaves it unable to name the new tune (2026-12-28: for 28 hours it
# used the old one's name). A push never updates a vehicle by itself; a person runs
# the first form. The Pi then files the update ten minutes after the ECM goes
# silent (src/control/queued_update.py), so a drive in progress and its capture are
# never touched. Always exits 0: a Pi that is switched off is ordinary, and this
# says so.
set -uo pipefail
if [[ "${1:-}" == "--remind-if-flash" ]]; then
  git diff --quiet "$2" "$3" -- ':(glob)data/*/tune_revisions.yaml' ||
    echo "push: this changes a flash history. The Pi cannot name that tune until it updates:" \
      "scripts/queue_pi_update.sh has it update the next time the vehicle is parked."
  exit 0
fi
env_file="${CANARY_ENV_FILE:-$HOME/.canary/env}"
if [[ -z "${CANARY_HOST:-}" || -z "${CANARY_CONTROL_TOKEN:-}" ]] && [[ -f "$env_file" ]]; then
  # shellcheck source=/dev/null
  source "$env_file"
fi
again="Run scripts/queue_pi_update.sh when it is on; until then its /status keeps the old tune."
if [[ -z "${CANARY_HOST:-}" || -z "${CANARY_CONTROL_TOKEN:-}" ]]; then
  echo "queue_pi_update: NOT QUEUED: no CANARY_HOST and CANARY_CONTROL_TOKEN here. $again" >&2
  exit 0
fi
[[ "$CANARY_HOST" == http* ]] || CANARY_HOST="http://$CANARY_HOST"
# The token goes in on stdin, so it is on no command line another user can list.
code="$(curl -sS -m 10 -o /dev/null -w '%{http_code}' -X POST -K - \
  -H 'Content-Type: application/json' -d '{"action":"update","when":"parked"}' \
  "${CANARY_HOST%/}/control/update" <<<"header = \"Authorization: Bearer $CANARY_CONTROL_TOKEN\"")" || code="no answer"
if [[ "$code" == 202 ]]; then
  echo "queue_pi_update: queued; the Pi updates ten minutes after the vehicle is parked."
else
  echo "queue_pi_update: NOT QUEUED ($CANARY_HOST: $code). $again" >&2
fi
exit 0
