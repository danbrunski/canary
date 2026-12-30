# shellcheck shell=bash
# The Rust acquisition programs (rust/canary_acq, H10) on a Pi: which ones the
# config uses, building them, and running exactly those. Sourced by
# scripts/update_canary.sh. A Pi whose config uses none needs no Rust.

ACQUISITION_BIN_DIR="${CANARY_ACQUISITION_BIN_DIR:-/usr/local/lib/canary}"
ACQUISITION_PROGRAMS=(canary-can-rx canary-adc)
#: What the installed programs were built from.
ACQUISITION_STAMP="${ACQUISITION_BIN_DIR}/acquisition.rev"

# acquisition_wanted <home> <user> <config>: one program per line.
acquisition_wanted() {
  (cd "$1" && runuser -u "$2" -- "$1/.venv/bin/python" -m src.collection.acquisition_programs "$3")
}

# acquisition_source_rev <home> <user>: the last commit that changed them.
acquisition_source_rev() {
  runuser -u "$2" -- git -C "$1" log -1 --format=%H -- \
    rust/canary_acq rust/Cargo.toml rust/Cargo.lock
}

# acquisition_stale_reason <home> <user> <wanted>: why they must be built, or
# nothing when what is installed is current.
acquisition_stale_reason() {
  local program
  for program in $3; do
    if [[ ! -x "${ACQUISITION_BIN_DIR}/${program}" ]]; then
      echo "${program} is not installed"
      return 0
    fi
  done
  if [[ "$(cat "${ACQUISITION_STAMP}" 2>/dev/null)" != "$(acquisition_source_rev "$1" "$2")" ]]; then
    echo "rust/canary_acq changed"
  fi
}

# acquisition_build <home> <user> <wanted>: build as the checkout's owner, then
# install as root, so nothing the daemon's user can write is run by systemd.
acquisition_build() {
  local home="$1" user="$2" program cargo
  cargo="$(runuser -u "${user}" -- bash -lc 'PATH="$HOME/.cargo/bin:$PATH" command -v cargo' || true)"
  if [[ -z "${cargo}" ]]; then
    echo "The config uses $(tr '\n' ' ' <<<"$3")but there is no Rust toolchain to build it with." >&2
    echo "Install one as ${user} (https://rustup.rs), or use none of them:" >&2
    echo "hardware.can_receiver.mode: daemon, hardware.hat_adc.reader: thread." >&2
    return 1
  fi
  runuser -u "${user}" -- "${cargo}" build --release --locked -p canary_acq \
    --manifest-path "${home}/rust/Cargo.toml" || return $?
  install -d -m 0755 "${ACQUISITION_BIN_DIR}"
  for program in $3; do
    # Not over the running file: `install` unlinks it first.
    install -m 0755 "${home}/rust/target/release/${program}" \
      "${ACQUISITION_BIN_DIR}/${program}" || return $?
  done
  acquisition_source_rev "${home}" "${user}" >"${ACQUISITION_STAMP}"
}

#: The programs acquisition_run left on their old build, for acquisition_replace.
ACQUISITION_OLD=""
#: How long acquisition_replace waits for the daemon to catch up.
ACQUISITION_HANDOVER_SECONDS="${CANARY_ACQUISITION_HANDOVER_SECONDS:-60}"

# acquisition_run <wanted> <rebuilt 0|1>: run the wanted ones, stop the others.
# None that is running is restarted here, rebuilt or not: it holds everything
# since the old daemon began to stop, and the new one is about to ask for it. On
# 2026-12-30 that was 25 s of a drive, thrown away by a restart at this point.
acquisition_run() {
  local program
  ACQUISITION_OLD=""
  for program in "${ACQUISITION_PROGRAMS[@]}"; do
    if grep -qx "${program}" <<<"$1"; then
      systemctl enable "${program}.service" || return $?
      if [[ "$2" -eq 1 ]] && systemctl is-active --quiet "${program}.service"; then
        ACQUISITION_OLD+="${program} "
      else
        systemctl start "${program}.service" || return $?
      fi
    elif systemctl is-enabled --quiet "${program}.service" 2>/dev/null; then
      systemctl disable --now "${program}.service" || return $?
    fi
  done
}

# acquisition_caught_up <status url> <program>: whether the daemon is connected
# to it and has taken everything it held.
acquisition_caught_up() {
  curl -fsS --max-time 5 "$1" 2>/dev/null | python3 -c '
import json, sys
name = {"canary-can-rx": "can_receiver", "canary-adc": "hat_adc"}[sys.argv[1]]
try:
    state = (json.load(sys.stdin).get("health") or {}).get(name) or {}
except ValueError:
    sys.exit(1)
sys.exit(not (state.get("connected") and state.get("pending") == 0))
' "$2"
}

# acquisition_replace <status url>: put the new build in place of each program
# acquisition_run left alone. Call it once the new daemon answers. A daemon that
# cannot talk to the old build never catches up, so the wait has an end.
acquisition_replace() {
  local program deadline
  for program in ${ACQUISITION_OLD}; do
    deadline=$((SECONDS + ACQUISITION_HANDOVER_SECONDS))
    until acquisition_caught_up "$1" "${program}"; do
      if ((SECONDS >= deadline)); then
        echo "WARNING: the daemon did not take everything ${program} held; replacing it anyway" >&2
        break
      fi
      sleep 0.5
    done
    systemctl restart "${program}.service" || return $?
    echo "${program}: now running the new build"
  done
  ACQUISITION_OLD=""
}
