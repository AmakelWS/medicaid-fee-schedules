"""Shared configuration, normalization, validation, and diff utilities."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
SOURCES_PATH = REPO_ROOT / "config" / "sources.json"
DOCS_DIR = REPO_ROOT / "docs"
INDEX_PATH = DOCS_DIR / "index.json"

SCHEMA_VERSION = 1
USER_AGENT = "medicaid-fee-schedules-bot/1.0 (+https://github.com/medicaid-fee-schedules)"

_DATE_RE = re.compile(r"^\d{2}/\d{2}/\d{4}$")
_CODE_RE = re.compile(r"^[A-Z0-9]{5}$")
_MOD_RE = re.compile(r"^[A-Z0-9]{2}$")
_CONCAT_CODE_RE = re.compile(r"^([A-Z0-9]{5})([A-Z0-9]{2,})$")
_NUMERIC_RATE_RE = re.compile(r"^\$?\s*([0-9]+(?:,[0-9]{3})*(?:\.[0-9]+)?)\s*$")

_UNIT_MAP = {
    "15 minutes": "15 min",
    "15 minute": "15 min",
    "15 mins": "15 min",
    "15 min": "15 min",
    "30 minutes": "30 min",
    "30 minute": "30 min",
    "30 mins": "30 min",
    "30 min": "30 min",
    "per visit/15 minutes": "Per Visit/15 min",
    "one day": "Daily",
    "daily": "Daily",
    "per day": "Daily",
    "one service": "One Service",
    "one assessment": "One Assessment",
    "one assessment/mo": "One Assessment/Mo",
    "one installation": "One Installation",
    "monthly": "Monthly",
}

_MONTH_NAMES = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}


def load_sources(path: Path = SOURCES_PATH) -> dict[str, Any]:
    """Load the single-source-of-truth state configuration."""
    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict) or "states" not in data:
        raise ValueError(f"Invalid sources config at {path}: missing 'states' key")
    return data


def get_state_config(state_code: str, path: Path = SOURCES_PATH) -> dict[str, Any]:
    """Return configuration for a specific state (case-insensitive)."""
    sources = load_sources(path)
    key = state_code.strip().upper()
    if key not in sources["states"]:
        raise KeyError(f"State '{key}' not found in {path}")
    return sources["states"][key]


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format with trailing Z."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_whitespace(value: Any) -> str:
    """Collapse all whitespace (including NBSP and newlines) to single spaces."""
    if value is None:
        return ""
    text = str(value).replace("\xa0", " ")
    return " ".join(text.split())


def parse_procedure_code_and_modifiers(raw: Any) -> tuple[str, str] | None:
    """Parse a raw procedure code cell into (code, modifiers).

    Handles:
    - Standard space-separated codes and modifiers (e.g., 'T2033 U1 TE')
    - Non-breaking spaces and extra whitespace
    - Concatenated 5-char code + 2-char modifier(s) (e.g., 'G0152U1' -> ('G0152', 'U1'))
    - Hyphenated modifiers (e.g., 'G0153 U2-UP GT' -> ('G0153', 'U2 UP GT'))

    Returns None if the cell does not contain a valid 5-character HCPCS/CPT code.
    """
    cleaned = normalize_whitespace(raw).upper()
    if not cleaned:
        return None

    # Replace hyphens separating modifier tokens (e.g., 'U2-UP') with spaces.
    cleaned = re.sub(r"\s*-\s*", " ", cleaned)
    tokens = cleaned.split()
    if not tokens:
        return None

    first = tokens[0]
    rest = tokens[1:]

    if not _CODE_RE.match(first):
        m = _CONCAT_CODE_RE.match(first)
        if m and len(m.group(2)) % 2 == 0:
            first = m.group(1)
            extra_mods = [m.group(2)[i : i + 2] for i in range(0, len(m.group(2)), 2)]
            rest = extra_mods + rest
        else:
            return None

    # Validate modifiers (every modifier must be a 2-char alphanumeric code).
    if any(not _MOD_RE.match(mod) for mod in rest):
        return None

    return first, " ".join(rest)


def normalize_unit_type(raw: Any) -> str:
    """Normalize billable unit strings into concise, consistent labels."""
    cleaned = normalize_whitespace(raw)
    if not cleaned:
        return ""
    return _UNIT_MAP.get(cleaned.lower(), cleaned)


def normalize_rate(raw: Any) -> float | None:
    """Parse and round a rate to a positive 2-decimal float, or return None."""
    if raw is None or isinstance(raw, bool):
        return None

    if isinstance(raw, (int, float)):
        val = float(raw)
    else:
        text = normalize_whitespace(raw)
        if not text:
            return None
        m = _NUMERIC_RATE_RE.match(text)
        if not m:
            return None
        val = float(m.group(1).replace(",", ""))

    if math.isnan(val) or math.isinf(val) or val <= 0:
        return None

    rounded = round(val, 2)
    return rounded if rounded > 0 else None


def format_mmddyyyy(dt: date | datetime) -> str:
    """Format a date as MM/DD/YYYY."""
    return dt.strftime("%m/%d/%Y")


def parse_date_from_header(header: Any) -> date | None:
    """Extract an effective date from a column header string.

    Supports formats such as:
    - 'Effective Jan 1, 2026' / 'Effective July 1, 2026'
    - 'Rates effective 01/01/2026' / '7/1/2026'
    - '2026-07-01'
    """
    text = normalize_whitespace(header)
    if not text:
        return None

    # MM/DD/YYYY or M/D/YYYY
    m = re.search(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b", text)
    if m:
        return date(int(m.group(3)), int(m.group(1)), int(m.group(2)))

    # YYYY-MM-DD
    m = re.search(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", text)
    if m:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))

    # Month Name D, YYYY (e.g., Jan 1, 2026 or July 1 2026)
    m = re.search(r"\b([A-Za-z]{3,9})\.?\s+(\d{1,2}),?\s+(\d{4})\b", text)
    if m:
        month = _MONTH_NAMES.get(m.group(1).lower())
        if month:
            return date(int(m.group(3)), month, int(m.group(2)))

    return None


def sort_rates(rates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deterministically sort rate rows by (code, modifiers, effectiveStart)."""
    return sorted(
        rates,
        key=lambda r: (
            str(r.get("code", "")),
            str(r.get("modifiers", "")),
            str(r.get("effectiveStart", "")),
        ),
    )


def validate_schedule(payload: dict[str, Any]) -> None:
    """Validate a fee schedule payload against schema v1. Raises ValueError on error."""
    if not isinstance(payload, dict):
        raise ValueError("Payload must be a JSON object")

    if payload.get("schemaVersion") != SCHEMA_VERSION:
        raise ValueError(f"schemaVersion must be {SCHEMA_VERSION}")

    for field in ("state", "program", "sourceUrl", "sourceFile", "updatedAt"):
        val = payload.get(field)
        if not isinstance(val, str) or not val.strip():
            raise ValueError(f"Missing or empty top-level field: '{field}'")

    rates = payload.get("rates")
    if not isinstance(rates, list) or len(rates) == 0:
        raise ValueError("Parsed 'rates' array must be a non-empty list")

    required_keys = {
        "code",
        "modifiers",
        "description",
        "rate",
        "unitType",
        "effectiveStart",
        "effectiveEnd",
    }

    for idx, row in enumerate(rates):
        if not isinstance(row, dict):
            raise ValueError(f"Rate row {idx} is not an object")

        missing = required_keys - set(row.keys())
        if missing:
            raise ValueError(f"Rate row {idx} missing fields: {sorted(missing)}")

        code = row["code"]
        if not isinstance(code, str) or not code or code != code.strip().upper():
            raise ValueError(f"Rate row {idx} has invalid code: {code!r}")

        modifiers = row["modifiers"]
        if not isinstance(modifiers, str) or modifiers != modifiers.strip().upper():
            raise ValueError(f"Rate row {idx} has invalid modifiers: {modifiers!r}")

        description = row["description"]
        if not isinstance(description, str) or not description.strip():
            raise ValueError(f"Rate row {idx} has empty description")

        rate = row["rate"]
        if isinstance(rate, bool) or not isinstance(rate, (int, float)):
            raise ValueError(f"Rate row {idx} has non-numeric rate: {rate!r}")
        if math.isnan(rate) or math.isinf(rate) or rate <= 0:
            raise ValueError(f"Rate row {idx} has non-positive rate: {rate!r}")
        if round(float(rate), 2) != float(rate):
            raise ValueError(f"Rate row {idx} rate is not rounded to 2 decimals: {rate!r}")

        unit_type = row["unitType"]
        if not isinstance(unit_type, str) or not unit_type.strip():
            raise ValueError(f"Rate row {idx} has empty unitType")

        eff_start = row["effectiveStart"]
        if not isinstance(eff_start, str) or not _DATE_RE.match(eff_start):
            raise ValueError(f"Rate row {idx} has invalid effectiveStart: {eff_start!r}")

        eff_end = row["effectiveEnd"]
        if not isinstance(eff_end, str) or (eff_end != "" and not _DATE_RE.match(eff_end)):
            raise ValueError(f"Rate row {idx} has invalid effectiveEnd: {eff_end!r}")


@dataclass(frozen=True)
class DiffResult:
    """Comparison result between an existing and newly parsed fee schedule."""

    changed: bool
    added: int
    removed: int
    modified: int
    source_file_changed: bool

    @property
    def total_rate_changes(self) -> int:
        return self.added + self.removed + self.modified


def _rate_key(row: dict[str, Any]) -> tuple[str, str, str]:
    return (row["code"], row["modifiers"], row["effectiveStart"])


def compute_schedule_diff(
    existing: dict[str, Any] | None,
    candidate: dict[str, Any],
) -> DiffResult:
    """Compare existing and candidate schedules, ignoring updatedAt.

    A schedule is considered changed only if `rates` or `sourceFile` changed.
    """
    if existing is None:
        return DiffResult(
            changed=True,
            added=len(candidate.get("rates", [])),
            removed=0,
            modified=0,
            source_file_changed=True,
        )

    old_rates = existing.get("rates", [])
    new_rates = candidate.get("rates", [])
    source_file_changed = existing.get("sourceFile") != candidate.get("sourceFile")

    if old_rates == new_rates and not source_file_changed:
        return DiffResult(
            changed=False,
            added=0,
            removed=0,
            modified=0,
            source_file_changed=False,
        )

    old_map = {_rate_key(r): r for r in old_rates}
    new_map = {_rate_key(r): r for r in new_rates}

    added = sum(1 for k in new_map if k not in old_map)
    removed = sum(1 for k in old_map if k not in new_map)
    modified = sum(1 for k in new_map if k in old_map and new_map[k] != old_map[k])

    return DiffResult(
        changed=True,
        added=added,
        removed=removed,
        modified=modified,
        source_file_changed=source_file_changed,
    )


def load_json_if_exists(path: Path) -> dict[str, Any] | None:
    """Load a JSON file if it exists, otherwise return None."""
    if not path.exists():
        return None
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def write_json(path: Path, data: dict[str, Any]) -> None:
    """Write formatted, deterministic JSON with trailing newline."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
