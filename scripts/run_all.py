"""Run all configured state Medicaid fee schedule converters.

- Reads enabled states from config/sources.json (single source of truth).
- Dynamically loads scripts/states/<converter>.py for each state.
- Validates every parsed schedule before writing.
- Skips writing unchanged schedules (ignoring updatedAt) for clean no-op runs.
- Updates docs/index.json only when state metadata changes.
"""

from __future__ import annotations

import argparse
import importlib
import os
import sys
from pathlib import Path
from typing import Any

# Ensure repo root is on sys.path when invoked as `python3 scripts/run_all.py`.
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.common import (
    DOCS_DIR,
    INDEX_PATH,
    SCHEMA_VERSION,
    DiffResult,
    check_schedule_sanity,
    compute_content_hash,
    compute_schedule_diff,
    load_json_if_exists,
    load_sources,
    merge_historical_rates,
    sign_schedule_payload,
    utc_now_iso,
    validate_schedule,
    verify_schedule_signature,
    write_json,
)


def build_commit_message(changes: list[tuple[str, DiffResult, bool]]) -> str:
    """Build a clear git commit message from per-state change results.

    Each item is (state_code, diff_result, is_initial).
    """
    if not changes:
        return "No fee schedule changes"

    if len(changes) == 1:
        state, diff, is_initial = changes[0]
        if is_initial:
            return f"Add {state} fee schedule ({diff.added} rates)"
        if diff.total_rate_changes > 0:
            noun = "rate change" if diff.total_rate_changes == 1 else "rate changes"
            return f"Update {state} fee schedule ({diff.total_rate_changes} {noun})"
        if diff.source_file_changed:
            return f"Update {state} fee schedule (source file updated)"
        return f"Sign {state} fee schedule"

    state_list = ", ".join(state for state, _, _ in changes)
    total = sum(diff.total_rate_changes for _, diff, _ in changes)
    if total > 0:
        noun = "rate change" if total == 1 else "rate changes"
        return f"Update {state_list} fee schedules ({total} {noun})"
    if any(diff.source_file_changed for _, diff, _ in changes):
        return f"Update {state_list} fee schedules (source files updated)"
    return f"Sign {state_list} fee schedules"


def build_index_payload(
    state_entries: dict[str, dict[str, Any]],
    updated_at: str,
) -> dict[str, Any]:
    """Construct docs/index.json payload with deterministic state ordering."""
    ordered = {k: state_entries[k] for k in sorted(state_entries)}
    return {
        "schemaVersion": SCHEMA_VERSION,
        "updatedAt": updated_at,
        "states": ordered,
    }


def _relative_docs_path(output_path: Path) -> str:
    try:
        return output_path.relative_to(DOCS_DIR).as_posix()
    except ValueError:
        return output_path.name


def run_all(
    selected_states: list[str] | None = None,
    dry_run: bool = False,
    commit_message_file: Path | None = None,
    allow_large_drop: bool = False,
    signing_key: str | None = None,
) -> int:
    effective_signing_key = (
        signing_key
        if signing_key is not None
        else os.environ.get("FEE_SCHEDULE_SIGNING_KEY", "")
    ).strip() or None
    sources = load_sources()
    all_states: dict[str, dict[str, Any]] = sources["states"]

    if selected_states:
        wanted = {s.strip().upper() for s in selected_states}
        unknown = wanted - set(all_states.keys())
        if unknown:
            print(f"ERROR: Unknown state(s): {sorted(unknown)}", file=sys.stderr)
            return 1
        target_states = {k: v for k, v in all_states.items() if k in wanted}
    else:
        target_states = {k: v for k, v in all_states.items() if v.get("enabled", True)}

    if not target_states:
        print("ERROR: No enabled states configured in config/sources.json", file=sys.stderr)
        return 1

    existing_index = load_json_if_exists(INDEX_PATH) or {}
    index_states: dict[str, dict[str, Any]] = dict(existing_index.get("states", {}))
    changed_states: list[tuple[str, DiffResult, bool]] = []

    for state_code in sorted(target_states):
        cfg = target_states[state_code]
        converter_name = cfg["converter"]
        output_path = REPO_ROOT / cfg["outputFile"]

        print(f"=== {state_code}: {cfg['program']} ===")
        print(f"  Source URL : {cfg['sourceUrl']}")

        module = importlib.import_module(f"scripts.states.{converter_name}")
        candidate, stats = module.fetch_and_parse(cfg)

        existing = load_json_if_exists(output_path)
        merged_rates = merge_historical_rates(
            existing.get("rates") if existing else None,
            candidate["rates"],
        )
        candidate["rates"] = merged_rates
        candidate["contentHash"] = compute_content_hash(merged_rates)
        validate_schedule(candidate)
        if not allow_large_drop:
            check_schedule_sanity(existing, candidate)

        diff = compute_schedule_diff(existing, candidate)
        is_initial = existing is None

        print(f"  Source File: {candidate['sourceFile']}")
        print(
            f"  Parsed     : {len(merged_rates)} total rate entries "
            f"({stats['uniqueCodes']} unique codes, "
            f"{stats['uniqueCodeModifierPairs']} code+modifier pairs)"
        )
        print(f"  Effective  : {', '.join(sorted({r['effectiveStart'] for r in merged_rates}))}")
        print(f"  ContentHash: {candidate['contentHash'][:12]}...")
        print(
            f"  Skipped    : {stats['skippedNonCode']} non-code rows, "
            f"{stats['skippedNonNumeric']} non-numeric/cap rows, "
            f"{stats['skippedDuplicates']} exact duplicate rows"
        )

        if diff.changed:
            if effective_signing_key:
                candidate["signature"] = sign_schedule_payload(candidate, effective_signing_key)
            changed_states.append((state_code, diff, is_initial))
            action = "WOULD WRITE (dry-run)" if dry_run else "UPDATED"
            signed_note = ", signed" if effective_signing_key else ""
            print(
                f"  Status     : {action} "
                f"(+{diff.added} / -{diff.removed} / ~{diff.modified}, "
                f"sourceFileChanged={diff.source_file_changed}{signed_note})"
            )
            if not dry_run:
                write_json(output_path, candidate)
            effective_payload = candidate
        elif effective_signing_key and existing is not None and not verify_schedule_signature(
            existing, effective_signing_key
        ):
            signed_existing = dict(existing)
            signed_existing["signature"] = sign_schedule_payload(
                signed_existing, effective_signing_key
            )
            changed_states.append((state_code, DiffResult(True, 0, 0, 0, False), False))
            action = "WOULD SIGN (dry-run)" if dry_run else "SIGNED"
            print(f"  Status     : {action} (rates unchanged; signature added/refreshed)")
            if not dry_run:
                write_json(output_path, signed_existing)
            effective_payload = signed_existing
        else:
            print("  Status     : UNCHANGED (no-op)")
            effective_payload = existing

        index_states[state_code] = {
            "state": state_code,
            "program": effective_payload["program"],
            "schemaVersion": effective_payload["schemaVersion"],
            "path": _relative_docs_path(output_path),
            "sourceUrl": effective_payload["sourceUrl"],
            "sourceFile": effective_payload["sourceFile"],
            "rateCount": len(effective_payload["rates"]),
            "contentHash": effective_payload["contentHash"],
            "updatedAt": effective_payload["updatedAt"],
            "lastUpdated": effective_payload["updatedAt"],
        }

    # Update docs/index.json only if state metadata changed or index is missing.
    existing_index_states = existing_index.get("states") if existing_index else None
    index_changed = existing_index_states != index_states or not INDEX_PATH.exists()
    if index_changed:
        new_index = build_index_payload(index_states, utc_now_iso())
        if dry_run:
            print("\nIndex: WOULD WRITE docs/index.json (dry-run)")
        else:
            write_json(INDEX_PATH, new_index)
            print("\nIndex: UPDATED docs/index.json")
    else:
        print("\nIndex: UNCHANGED (no-op)")

    commit_msg = build_commit_message(changed_states)
    print(f"Commit message: {commit_msg}")
    if commit_message_file is not None and not dry_run:
        commit_message_file.parent.mkdir(parents=True, exist_ok=True)
        commit_message_file.write_text(commit_msg + "\n", encoding="utf-8")

    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fetch, normalize, validate, and publish Medicaid fee schedules."
    )
    parser.add_argument(
        "--state",
        action="append",
        dest="states",
        help="Run only the specified state code(s), e.g. --state DC",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch and validate without writing output JSON files.",
    )
    parser.add_argument(
        "--commit-message-file",
        type=Path,
        default=None,
        help="Optional file path to write the generated git commit message.",
    )
    parser.add_argument(
        "--allow-large-drop",
        action="store_true",
        help="Bypass the anomalous rate count drop guardrail.",
    )
    args = parser.parse_args(argv)
    return run_all(
        selected_states=args.states,
        dry_run=args.dry_run,
        commit_message_file=args.commit_message_file,
        allow_large_drop=args.allow_large_drop,
    )


if __name__ == "__main__":
    raise SystemExit(main())
