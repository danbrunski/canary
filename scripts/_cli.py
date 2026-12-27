"""Shared CLI preamble for `scripts/*.py`: repo-root bootstrap, config load,
session discovery. Not every script needs every helper here — use what fits,
don't force one onto a script whose CLI genuinely differs (e.g. `retrain.py`
and `refit_behavior_models.py` need the full `resolve_sessions` +
`--days`/`--all` combo; most other scripts only want `--config`).

Importing this module bootstraps the repo root onto `sys.path` as a side
effect (below), so scripts that only need `from src... import ...` to work
when run standalone (`.venv/bin/python scripts/foo.py`) can just import this
module instead of hand-rolling `sys.path.insert(0, str(Path(__file__)...))`.
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

# Python only auto-adds a standalone script's own directory (`scripts/`) to
# sys.path — `from src...` imports need the repo root too. Insert it here,
# once, as an import-time side effect so every caller gets it for free.
_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from src.config import CanaryConfig  # noqa: E402
from src.models.override_reason import require_override_reason  # noqa: E402
from src.paths import BINDINGS_YAML  # noqa: E402
from src.preprocessing import discover_sessions  # noqa: E402
from src.session import LIVE_SESSION_KINDS, iter_sessions  # noqa: E402
from src.storage.sessions import session_started_at  # noqa: E402
from src.timefmt import as_utc, assume_utc  # noqa: E402
from src.vehicle.labelled_events import (  # noqa: E402
    labelled_events_path,
    latest_corpus_boundary,
)
from src.vehicle.profiles import scoped_config_for_tooling  # noqa: E402
from src.vehicle.tune_revisions import session_dated_at  # noqa: E402

log = logging.getLogger(__name__)


def add_common_args(parser: argparse.ArgumentParser, *, help: str = "Path to canary.yaml.") -> None:
    """Add the `--config` flag every script's `CanaryConfig.from_yaml` reads.

    `help` overrides the default text for scripts whose existing wording is
    worth keeping verbatim.
    """
    parser.add_argument("--config", type=Path, default=Path("canary.yaml"), help=help)


def add_profile_arg(parser: argparse.ArgumentParser) -> None:
    """Add the `--profile` flag that `scoped_models_dir` resolves output paths with."""
    parser.add_argument(
        "--profile",
        default=None,
        help="Vehicle profile slug to scope output paths to (see profiles.yaml). "
        "Default: the vehicle: block's profile. No VIN probe is performed.",
    )


#: The log levels every script's ``--log-level`` accepts.
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")


def add_log_level_arg(parser: argparse.ArgumentParser, *, default: str = "INFO") -> None:
    """Add ``--log-level`` (one choice set; the default stays per script)."""
    if default not in LOG_LEVELS:
        raise ValueError(f"--log-level default must be one of {LOG_LEVELS}, got {default!r}")
    parser.add_argument("--log-level", default=default, choices=LOG_LEVELS)


def add_bindings_arg(parser: argparse.ArgumentParser) -> None:
    """Add ``--bindings``, defaulting to the repo-rooted ``data/bindings.yaml`` (R01.2)."""
    parser.add_argument(
        "--bindings",
        type=Path,
        default=BINDINGS_YAML,
        help="Path to bindings.yaml for CAN-signal decode (default data/bindings.yaml).",
    )


def override_reason(value: str) -> str:
    """argparse ``type`` for an ``--accept-*`` override: a stated reason, stripped.

    Blank or whitespace-only is refused at parse time. The IF path checked
    ``if calibration_override:``, so ``"  "`` passed the A04.4 refusal there
    while the sequence path stripped it and refused (R06.2). The rule itself is
    :func:`src.models.override_reason.require_override_reason`, which the
    trainers and gates call too (R27.1); this only re-raises its refusal as the
    error argparse reports verbatim.
    """
    try:
        return require_override_reason(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def add_override_reason_arg(parser: argparse.ArgumentParser, flag: str, *, help: str) -> None:
    """Add an ``--accept-*`` override flag. Every one goes through here, so none
    can be added without :func:`override_reason`'s refusal of a blank reason."""
    if not flag.startswith("--accept-"):
        raise ValueError(f"override flags are named --accept-*, got {flag!r}")
    parser.add_argument(flag, type=override_reason, default=None, metavar="REASON", help=help)


def scoped_models_dir(config: CanaryConfig, profile_slug: str | None) -> Path:
    """The profile-scoped ``daemon.models_dir`` (``models/<slug>``) trainer output
    defaults to — the same tree the daemon's ModelManager watches, so a default
    train run lands where serving actually looks instead of the pre-profile
    unscoped ``models/<model_type>``. Offline resolution, same contract as
    `refit_behavior_models`: no VIN probe — ``--profile`` or the ``vehicle:``
    block's default profile.
    """
    return scoped_config_for_tooling(config, profile_slug).daemon.models_dir


def load_config(args: argparse.Namespace) -> CanaryConfig:
    """`CanaryConfig.from_yaml(args.config)` — the one-liner every script repeats."""
    return CanaryConfig.from_yaml(args.config)


#: ``config`` scoped to the vehicle profile the daemon would serve: the one
#: scoping function every script and tool uses
#: (:func:`src.vehicle.profiles.scoped_config_for_tooling`, R30.3). Offline
#: resolution (no VIN probe): ``--profile`` or the ``vehicle:`` block's default,
#: the same one :func:`scoped_models_dir` writes under. Unchanged with profiles
#: disabled; idempotent on an already-scoped config.
scoped_config = scoped_config_for_tooling


def load_scoped_config(args: argparse.Namespace, profile_slug: str | None) -> CanaryConfig:
    """:func:`load_config`, scoped to ``profile_slug`` (a script's vehicle
    ``--profile``; ``None`` for the ``vehicle:`` block's default profile).
    Explicit rather than read off ``args``: some scripts' ``--profile`` is not
    a vehicle (``benchmark_live_pipeline``'s workload preset).

    Every script that featurizes starts here (P02.11): featurization reads the
    vehicle's ``afr_calibration.yaml``, which only the scoped config names, and
    refuses an unscoped one while profiles are enabled. The trainers and the
    evaluation harness once featurized through the unscoped config, without the
    calibration the daemon applied.
    """
    return scoped_config(load_config(args), profile_slug)


def filter_sessions_by_age(sessions: list[Path], days: int, now: datetime) -> list[Path]:
    """Keep session dirs whose timestamped name falls within `days` of `now`.

    The convention is `YYYY-MM-DDTHHMMSS` (UTC, matches `make_session_dir`).
    Non-conforming names are kept — better to over-include than to silently
    drop something the user explicitly placed under sessions/.
    """
    if days <= 0:
        return sessions
    cutoff = now - timedelta(days=days)
    kept: list[Path] = []
    for session in sessions:
        # The one session-time parser: a `_capture-…` prefix must not read as
        # "unknown format" and slip past the age filter.
        started = session_started_at(session)
        if started is None:
            kept.append(session)  # unknown format → keep
            continue
        if started >= cutoff:
            kept.append(session)
    return kept


def parse_since_argument(value: str) -> datetime:
    """Parse ``--since``'s value (Task 3.1, online-training-strategy.md).

    Accepts a bare date (``YYYY-MM-DD``) or a full ISO-8601 timestamp; a
    timestamp with no timezone is treated as UTC (matching every other
    timestamp convention in this repo — session dir names, manifests,
    ledger records). Raises ``argparse.ArgumentTypeError`` on anything else
    so a typo fails fast at the CLI boundary, not deep inside session
    filtering.
    """
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"invalid --since value {value!r}: expected YYYY-MM-DD or ISO-8601"
        ) from exc
    return assume_utc(parsed)


def filter_sessions_since(sessions: list[Path], since: datetime) -> list[Path]:
    """Keep session dirs timestamped at/after ``since`` (Task 3.1).

    The sliding-window counterpart to ``filter_sessions_by_age``'s
    relative ``--days``: ``since`` is an absolute cutoff (typically
    "now - window_days", recomputed fresh each scheduled tick, hence
    "rolling"), not a fixed lookback from whenever this function happens to
    run. Same non-conforming-name-is-kept posture as ``filter_sessions_by_age``.
    """
    kept: list[Path] = []
    for session in sessions:
        started = session_started_at(session)
        if started is None:
            kept.append(session)  # unknown format → keep
            continue
        if started >= since:
            kept.append(session)
    return kept


def add_since_boundary_arg(parser: argparse.ArgumentParser) -> None:
    """Add ``--since-boundary`` (Task 3.5), the flag :func:`apply_since_boundary`
    reads: every script that trains offers it, because the refusal of a corpus
    across a boundary names it as the way out."""
    parser.add_argument(
        "--since-boundary",
        action="store_true",
        help=(
            "Use only sessions recorded since the latest corpus boundary: a "
            "corpus_boundary event in the vehicle's labelled_events.yaml or in the vehicle "
            "ledger, whichever is later. A corpus with sessions on both sides of a labelled "
            "boundary is refused without it. Says so and keeps every session when neither "
            "file has a boundary."
        ),
    )


def filter_sessions_by_boundary(sessions: list[Path], boundary: datetime) -> list[Path]:
    """Keep session dirs that start at or after ``boundary`` (Task 3.5).

    Dated by :func:`~src.vehicle.tune_revisions.session_dated_at`, the first
    stored sample before the directory's name: the same date the refusal of a
    corpus across a boundary uses, so what this keeps is on one side there too.
    Same undated-session-is-kept posture as ``filter_sessions_by_age``.
    """
    kept: list[Path] = []
    for session in sessions:
        started = session_dated_at(session)
        if started is None or as_utc(started) >= boundary:
            kept.append(session)
    return kept


def apply_since_boundary(
    args: argparse.Namespace, config: CanaryConfig, sessions: list[Path]
) -> list[Path]:
    """``--since-boundary`` (Task 3.5): drop sessions older than the latest
    corpus boundary, in the labelled events or the vehicle ledger
    (:func:`~src.vehicle.labelled_events.latest_corpus_boundary`). ``sessions``
    unchanged without the flag.

    With no boundary in either, every session is already on one side, so all are
    kept and a warning on stderr says the flag selected nothing. It used to do
    that silently.

    ``config`` may be unscoped or already scoped (P02.11: the trainers scope
    at entry); both files are read from the vehicle profile ``args.profile``
    resolves to (no VIN probe), the same one the artifacts are written for.
    """
    if not getattr(args, "since_boundary", False):
        return sessions
    scoped = scoped_config_for_tooling(config, getattr(args, "profile", None))
    boundary = latest_corpus_boundary(scoped)
    if boundary is None:
        print(
            "warning: --since-boundary has no boundary to apply: none in "
            f"{labelled_events_path(scoped)} or {scoped.daemon.vehicle_ledger}. "
            f"Keeping all {len(sessions)} session(s).",
            file=sys.stderr,
        )
        return sessions
    kept = filter_sessions_by_boundary(sessions, boundary.at)
    print(
        f"note: --since-boundary keeps {len(kept)} of {len(sessions)} session(s), "
        f"those since {boundary}",
        file=sys.stderr,
    )
    return kept


def discover_live_session_dirs(root: Path) -> list[Path]:
    """Sorted live-session dirs directly under `root` matching the naming convention.

    Distinct from `src.preprocessing.discover_sessions` (which is for
    training-corpus discovery and has its own underscore-prefix/telemetry
    rules) — this is the simpler "every well-formed live session" scan
    `label_sessions.py`/`fingerprint.py` both do post-hoc.

    Plain live sessions only (`_replay-*` / `_archive` / captures are
    deliberately excluded: these scripts post-process real drives), oldest
    first by parsed start time (`src.session.iter_sessions`, R01.1).
    """
    return iter_sessions(root, kinds=LIVE_SESSION_KINDS)


def resolve_sessions(args: argparse.Namespace, sessions_root: Path) -> list[Path]:
    """Explicit `args.sessions`, else discover under `sessions_root`.

    Age-filters to `--days` unless `--all` (`args.use_all_sessions`) was
    passed — the `retrain.py`/`refit_behavior_models.py` session-resolution
    preamble (both take a `sessions` positional + `--sessions-root` +
    `--days` + `--all`, byte-identical resolution logic).

    `--since` (Task 3.1, `retrain.py` only) is a third, mutually-exclusive
    selection mode: when `args.since` is set (and truthy), it wins over both
    `--days` and `--all` — a genuine sliding window anchored to an absolute
    cutoff rather than a lookback from "now".
    """
    sessions: list[Path] = list(args.sessions)
    if not sessions:
        sessions = discover_sessions(sessions_root)
        since = getattr(args, "since", None)
        if since is not None:
            sessions = filter_sessions_since(sessions, since)
        elif not args.use_all_sessions:
            sessions = filter_sessions_by_age(sessions, args.days, datetime.now(UTC))
    return sessions


__all__ = [
    "LOG_LEVELS",
    "add_bindings_arg",
    "add_common_args",
    "add_log_level_arg",
    "add_override_reason_arg",
    "add_profile_arg",
    "add_since_boundary_arg",
    "apply_since_boundary",
    "override_reason",
    "scoped_models_dir",
    "load_config",
    "load_scoped_config",
    "scoped_config",
    "discover_live_session_dirs",
    "filter_sessions_by_age",
    "filter_sessions_by_boundary",
    "filter_sessions_since",
    "parse_since_argument",
    "resolve_sessions",
]
