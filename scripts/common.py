"""Shared configuration, normalization, historical merge, hashing, validation, and diff utilities."""

from __future__ import annotations

import base64
import calendar
import hashlib
import json
import math
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import (
    decode_dss_signature,
    encode_dss_signature,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SOURCES_PATH = REPO_ROOT / "config" / "sources.json"
DOCS_DIR = REPO_ROOT / "docs"
INDEX_PATH = DOCS_DIR / "index.json"

SCHEMA_VERSION = 1
RETENTION_MONTHS = 24
USER_AGENT = "medicaid-fee-schedules-bot/1.0 (+https://github.com/medicaid-fee-schedules)"

_DATE_RE = re.compile(r"^\d{2}/\d{2}/\d{4}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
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
    "1 hour": "hour",
    "one hour": "hour",
    "hour": "hour",
    "hourly": "hour",
    "per hour": "hour",
    "one day": "day",
    "1 day": "day",
    "daily": "day",
    "per day": "day",
    "day": "day",
    "monthly": "month",
    "per month": "month",
    "one month": "month",
    "1 month": "month",
    "month": "month",
    "1 unit": "unit",
    "one unit": "unit",
    "per unit": "unit",
    "unit": "unit",
    "one service": "One Service",
    "one assessment": "One Assessment",
    "one assessment/mo": "One Assessment/Mo",
    "one installation": "One Installation",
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


def utc_today() -> date:
    """Return current UTC date."""
    return datetime.now(timezone.utc).date()


def normalize_whitespace(value: Any) -> str:
    """Collapse all whitespace (including NBSP and newlines) to single spaces."""
    if value is None:
        return ""
    text = str(value).replace("\xa0", " ")
    return " ".join(text.split())


def normalize_modifiers(raw: Any) -> str:
    """Normalize modifiers: uppercase, split on commas/spaces/slashes/hyphens, join with single space."""
    text = normalize_whitespace(raw).upper()
    if not text:
        return ""
    tokens = [tok.strip() for tok in re.split(r"[,/\s\-]+", text) if tok.strip()]
    return " ".join(tokens)


def parse_procedure_code_and_modifiers(raw: Any) -> tuple[str, str] | None:
    """Parse a raw procedure code cell into (code, modifiers).

    Handles:
    - Standard space/comma/slash/hyphen-separated codes and modifiers (e.g., 'T2033 U1, TE')
    - Non-breaking spaces and extra whitespace
    - Concatenated 5-char code + 2-char modifier(s) (e.g., 'G0152U1' -> ('G0152', 'U1'))
    - Hyphenated/slashed modifiers (e.g., 'G0153 U2-UP/GT' -> ('G0153', 'U2 UP GT'))

    Returns None if the cell does not contain a valid 5-character HCPCS/CPT code.
    """
    cleaned = normalize_modifiers(raw)
    if not cleaned:
        return None

    tokens = cleaned.split()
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
    """Normalize billable unit strings into concise, consistent labels (or '' if unspecified)."""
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


def parse_mmddyyyy(value: str) -> date:
    """Parse a strict MM/DD/YYYY string into a date object."""
    if not isinstance(value, str) or not _DATE_RE.match(value):
        raise ValueError(f"Invalid MM/DD/YYYY date: {value!r}")
    month, day, year = (int(part) for part in value.split("/"))
    return date(year, month, day)


def subtract_months(dt: date, months: int) -> date:
    """Subtract a number of calendar months from a date, clamping day to month end."""
    total_months = dt.year * 12 + (dt.month - 1) - months
    year = total_months // 12
    month = (total_months % 12) + 1
    day = min(dt.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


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


def _effective_start_sort_key(value: Any) -> tuple[int, int, int, str]:
    text = str(value or "")
    if _DATE_RE.match(text):
        dt = parse_mmddyyyy(text)
        return (dt.year, dt.month, dt.day, text)
    return (9999, 12, 31, text)


def sort_rates(rates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deterministically sort rate rows by (code, modifiers, chronological effectiveStart, description, rate)."""
    return sorted(
        rates,
        key=lambda r: (
            str(r.get("code", "")),
            str(r.get("modifiers", "")),
            _effective_start_sort_key(r.get("effectiveStart", "")),
            str(r.get("description", "")),
            float(r.get("rate", 0.0)),
        ),
    )


def compute_content_hash(rates: list[dict[str, Any]]) -> str:
    """Compute a deterministic SHA-256 hex digest of the canonically sorted rates array."""
    canonical = sort_rates(rates)
    encoded = json.dumps(
        canonical,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _js_json_number(value: Any) -> Any:
    """Format whole-number floats as ints to match JavaScript's JSON.stringify."""
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def build_signing_message(payload: dict[str, Any]) -> str:
    """Build the canonical signing string matching the Chrome Extension verifier.

    Format:
      fee-schedule-v1|<schemaVersion>|<STATE>|<updatedAt>|<JSON.stringify(normalizedRates)>
    """
    normalized_rates = []
    for r in payload.get("rates") or []:
        normalized_rates.append(
            {
                "code": str(r.get("code") or "").strip().upper(),
                "modifiers": r["modifiers"].strip() if isinstance(r.get("modifiers"), str) else "",
                "description": (
                    r["description"].strip()[:500]
                    if isinstance(r.get("description"), str)
                    else ""
                ),
                "rate": _js_json_number(r.get("rate")),
                "unitType": (
                    r["unitType"].strip()[:64]
                    if isinstance(r.get("unitType"), str)
                    else ""
                ),
                "effectiveStart": (
                    r["effectiveStart"].strip()
                    if isinstance(r.get("effectiveStart"), str)
                    else ""
                ),
                "effectiveEnd": (
                    r["effectiveEnd"].strip()
                    if isinstance(r.get("effectiveEnd"), str)
                    else ""
                ),
            }
        )

    schema_version = int(payload.get("schemaVersion") or 0)
    state = str(payload.get("state") or "").strip().upper()
    updated_at = str(payload.get("updatedAt") or "").strip()
    rates_json = json.dumps(normalized_rates, separators=(",", ":"), ensure_ascii=False)
    return f"fee-schedule-v1|{schema_version}|{state}|{updated_at}|{rates_json}"


def sign_schedule_payload(payload: dict[str, Any], private_key_pem: str) -> str:
    """Sign a fee schedule payload with ECDSA-SHA256 in IEEE P1363 format (base64)."""
    private_key = serialization.load_pem_private_key(
        private_key_pem.encode("utf-8"),
        password=None,
    )
    if not isinstance(private_key, ec.EllipticCurvePrivateKey):
        raise ValueError("Signing key must be an ECDSA private key")

    msg = build_signing_message(payload).encode("utf-8")
    der_sig = private_key.sign(msg, ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der_sig)
    key_bytes = (private_key.curve.key_size + 7) // 8
    p1363_sig = r.to_bytes(key_bytes, "big") + s.to_bytes(key_bytes, "big")
    return base64.b64encode(p1363_sig).decode("ascii")


def verify_schedule_signature(payload: dict[str, Any], key_pem: str) -> bool:
    """Verify payload['signature'] using either a PEM public key or PEM private key."""
    sig_b64 = payload.get("signature")
    if not isinstance(sig_b64, str) or not sig_b64.strip():
        return False

    pem_bytes = key_pem.encode("utf-8")
    try:
        if b"PRIVATE KEY" in pem_bytes:
            priv = serialization.load_pem_private_key(pem_bytes, password=None)
            pub = priv.public_key()
        else:
            pub = serialization.load_pem_public_key(pem_bytes)
    except Exception:
        return False

    if not isinstance(pub, ec.EllipticCurvePublicKey):
        return False

    try:
        p1363_sig = base64.b64decode(sig_b64, validate=True)
    except Exception:
        return False

    key_bytes = (pub.curve.key_size + 7) // 8
    if len(p1363_sig) != key_bytes * 2:
        return False

    r = int.from_bytes(p1363_sig[:key_bytes], "big")
    s = int.from_bytes(p1363_sig[key_bytes:], "big")
    der_sig = encode_dss_signature(r, s)
    msg = build_signing_message(payload).encode("utf-8")
    try:
        pub.verify(der_sig, msg, ec.ECDSA(hashes.SHA256()))
        return True
    except InvalidSignature:
        return False


def merge_historical_rates(
    existing_rates: list[dict[str, Any]] | None,
    new_rates: list[dict[str, Any]],
    as_of: date | None = None,
    retention_months: int = RETENTION_MONTHS,
) -> list[dict[str, Any]]:
    """Merge newly parsed rates with existing rates while preserving historical periods.

    Rules:
    - Groups rows by tier identity: (code, modifiers, description).
    - Keeps prior historical periods instead of erasing them.
    - If an existing open-ended row (effectiveEnd == "") is superseded by a newer
      effectiveStart with a different rate, automatically closes the old row's
      effectiveEnd to 1 day before the new row's effectiveStart (MM/DD/YYYY).
    - If a newer row has the exact same rate as an existing open-ended row, keeps
      the earlier effectiveStart open-ended to preserve continuous coverage.
    - Prunes closed historical rows whose effectiveEnd is older than `retention_months`
      (default 24 months) before `as_of` (default today UTC).
    """
    ref_date = as_of or utc_today()
    cutoff = subtract_months(ref_date, retention_months)

    if not existing_rates:
        merged_all = [dict(r) for r in new_rates]
    else:
        existing_by_tier: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
        for row in existing_rates:
            tier_key = (row["code"], row["modifiers"], row["description"])
            existing_by_tier.setdefault(tier_key, []).append(dict(row))

        new_by_tier: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
        for row in new_rates:
            tier_key = (row["code"], row["modifiers"], row["description"])
            new_by_tier.setdefault(tier_key, []).append(dict(row))

        merged_all = []
        all_tiers = set(existing_by_tier.keys()) | set(new_by_tier.keys())

        for tier_key in all_tiers:
            old_rows = existing_by_tier.get(tier_key, [])
            fresh_rows = new_by_tier.get(tier_key, [])

            if not old_rows:
                merged_all.extend(fresh_rows)
                continue
            if not fresh_rows:
                merged_all.extend(old_rows)
                continue

            # Index by effectiveStart; fresh rows update matching start dates.
            by_start: dict[date, dict[str, Any]] = {}
            for r in old_rows:
                by_start[parse_mmddyyyy(r["effectiveStart"])] = dict(r)

            for r in sorted(fresh_rows, key=lambda x: parse_mmddyyyy(x["effectiveStart"])):
                new_start = parse_mmddyyyy(r["effectiveStart"])
                if new_start in by_start:
                    by_start[new_start] = dict(r)
                    continue

                # Check if an earlier open-ended row is superseded by this newer start date.
                earlier_open = [
                    (dt, row)
                    for dt, row in by_start.items()
                    if dt < new_start and row.get("effectiveEnd", "") == ""
                ]
                if earlier_open:
                    prev_start, prev_row = max(earlier_open, key=lambda item: item[0])
                    if prev_row["rate"] != r["rate"]:
                        prev_row["effectiveEnd"] = format_mmddyyyy(new_start - timedelta(days=1))
                        by_start[prev_start] = prev_row
                        by_start[new_start] = dict(r)
                    else:
                        # Same rate continues uninterrupted from earlier start; keep open-ended
                        # (or adopt new effectiveEnd if the new row itself is closed).
                        if r.get("effectiveEnd", ""):
                            prev_row["effectiveEnd"] = r["effectiveEnd"]
                        prev_row["unitType"] = r["unitType"]
                        by_start[prev_start] = prev_row
                else:
                    by_start[new_start] = dict(r)

            merged_all.extend(by_start.values())

    # Prune closed historical rows older than the 24-month retention cutoff.
    retained: list[dict[str, Any]] = []
    for row in merged_all:
        eff_end = row.get("effectiveEnd", "")
        if not eff_end:
            retained.append(row)
        else:
            if parse_mmddyyyy(eff_end) >= cutoff:
                retained.append(row)

    return sort_rates(retained)


def validate_https_url(
    url: Any,
    allowed_hosts: tuple[str, ...] | None = None,
) -> str:
    """Validate that a URL is HTTPS and optionally matches an allowed host suffix.

    An entry like 'dc.gov' matches 'dc.gov' and '*.dc.gov' (but not 'evil-dc.gov').
    Raises ValueError if invalid.
    """
    if not isinstance(url, str) or not url.strip():
        raise ValueError(f"Invalid URL: {url!r}")

    parsed = urlparse(url.strip())
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise ValueError(f"URL must use https:// with a valid host: {url!r}")

    host = parsed.hostname.lower().rstrip(".")
    if allowed_hosts is not None:
        normalized_allowed = [h.lower().lstrip(".") for h in allowed_hosts]
        if not any(host == a or host.endswith(f".{a}") for a in normalized_allowed):
            raise ValueError(
                f"URL host '{host}' is not in allowed hosts {list(allowed_hosts)}: {url!r}"
            )

    return url.strip()


MAX_REASONABLE_RATE = 100_000.0


def check_schedule_sanity(
    existing: dict[str, Any] | None,
    candidate: dict[str, Any],
    max_drop_ratio: float = 0.25,
    max_rate: float = MAX_REASONABLE_RATE,
) -> None:
    """Fail loudly if a candidate schedule drops an anomalous fraction of rates
    or contains an implausibly large rate value.
    """
    for idx, row in enumerate(candidate.get("rates", [])):
        if float(row.get("rate", 0.0)) > max_rate:
            raise ValueError(
                f"Anomalous rate value in row {idx} ({row.get('code')}): "
                f"{row.get('rate')} exceeds sanity cap {max_rate}"
            )

    if not existing:
        return
    old_count = len(existing.get("rates", []))
    new_count = len(candidate.get("rates", []))
    if old_count >= 10 and new_count < old_count * (1.0 - max_drop_ratio):
        raise ValueError(
            f"Anomalous rate count drop detected ({old_count} -> {new_count}, "
            f"exceeds {int(max_drop_ratio * 100)}% threshold); refusing to overwrite"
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

    validate_https_url(payload["sourceUrl"])

    rates = payload.get("rates")
    if not isinstance(rates, list) or len(rates) == 0:
        raise ValueError("Parsed 'rates' array must be a non-empty list")

    content_hash = payload.get("contentHash")
    if not isinstance(content_hash, str) or not _SHA256_RE.match(content_hash):
        raise ValueError(f"Missing or invalid SHA-256 contentHash: {content_hash!r}")

    expected_hash = compute_content_hash(rates)
    if content_hash != expected_hash:
        raise ValueError(
            f"contentHash mismatch: expected {expected_hash}, got {content_hash}"
        )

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
        if not isinstance(modifiers, str) or modifiers != normalize_modifiers(modifiers):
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
        if not isinstance(unit_type, str):
            raise ValueError(f"Rate row {idx} has non-string unitType: {unit_type!r}")

        eff_start = row["effectiveStart"]
        try:
            start_dt = parse_mmddyyyy(eff_start)
        except ValueError as exc:
            raise ValueError(f"Rate row {idx} has invalid effectiveStart: {eff_start!r}") from exc

        eff_end = row["effectiveEnd"]
        if not isinstance(eff_end, str):
            raise ValueError(f"Rate row {idx} has invalid effectiveEnd: {eff_end!r}")
        if eff_end != "":
            try:
                end_dt = parse_mmddyyyy(eff_end)
            except ValueError as exc:
                raise ValueError(
                    f"Rate row {idx} has invalid effectiveEnd: {eff_end!r}"
                ) from exc
            if end_dt < start_dt:
                raise ValueError(
                    f"Rate row {idx} effectiveEnd ({eff_end}) precedes effectiveStart ({eff_start})"
                )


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


def _rate_key(row: dict[str, Any]) -> tuple[str, str, str, str]:
    return (row["code"], row["modifiers"], row["description"], row["effectiveStart"])


def compute_schedule_diff(
    existing: dict[str, Any] | None,
    candidate: dict[str, Any],
) -> DiffResult:
    """Compare existing and candidate schedules using contentHash and sourceFile.

    Ignores updatedAt. A schedule is considered changed only if `contentHash`
    (or rates if legacy file lacks contentHash) or `sourceFile` changed.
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
    old_hash = existing.get("contentHash")
    new_hash = candidate.get("contentHash") or compute_content_hash(new_rates)
    source_file_changed = existing.get("sourceFile") != candidate.get("sourceFile")
    hash_changed = (old_hash != new_hash) if old_hash else True

    if not hash_changed and not source_file_changed:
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
