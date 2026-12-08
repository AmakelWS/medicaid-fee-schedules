"""DC DDS IDD Waiver fee schedule fetcher and parser.

Reads source configuration from config/sources.json, discovers the latest
official IDD Waiver Rates Excel link on the DC DDS publication page, parses
all valid service rate rows, and returns a validated schema v1 payload.
"""

from __future__ import annotations

import io
import re
import zipfile
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urljoin, urlparse

import openpyxl
import requests
from bs4 import BeautifulSoup

from scripts.common import (
    SCHEMA_VERSION,
    USER_AGENT,
    compute_content_hash,
    format_mmddyyyy,
    get_state_config,
    normalize_rate,
    normalize_unit_type,
    normalize_whitespace,
    parse_date_from_header,
    parse_procedure_code_and_modifiers,
    sort_rates,
    utc_now_iso,
    validate_https_url,
    validate_schedule,
)

REQUEST_TIMEOUT_SECONDS = 30
MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024  # 20 MB cap on compressed download
MAX_XLSX_UNCOMPRESSED_BYTES = 100 * 1024 * 1024  # 100 MB cap on decompressed ZIP members
MAX_XLSX_ZIP_ENTRIES = 1000
ALLOWED_DC_HOSTS = ("dc.gov",)
_EXCEL_EXT_RE = re.compile(r"\.xlsx?(?:$|\?)", re.IGNORECASE)


def _validate_xlsx_zip(
    excel_bytes: bytes,
    max_uncompressed_bytes: int = MAX_XLSX_UNCOMPRESSED_BYTES,
    max_entries: int = MAX_XLSX_ZIP_ENTRIES,
) -> None:
    """Guard against ZIP bombs in .xlsx archives before passing to openpyxl."""
    try:
        with zipfile.ZipFile(io.BytesIO(excel_bytes)) as zf:
            infos = zf.infolist()
            if len(infos) > max_entries:
                raise ValueError(
                    f"XLSX archive has too many entries ({len(infos)} > {max_entries})"
                )
            total_uncompressed = sum(info.file_size for info in infos)
            if total_uncompressed > max_uncompressed_bytes:
                raise ValueError(
                    f"XLSX uncompressed size ({total_uncompressed} bytes) exceeds "
                    f"limit ({max_uncompressed_bytes} bytes)"
                )
    except zipfile.BadZipFile as exc:
        raise ValueError("Invalid XLSX archive (not a valid ZIP file)") from exc


def _safe_download(
    url: str,
    headers: dict[str, str],
    allowed_hosts: tuple[str, ...] = ALLOWED_DC_HOSTS,
    max_bytes: int = MAX_DOWNLOAD_BYTES,
) -> bytes:
    """Download a URL over HTTPS while enforcing host allowlists (including redirects) and size cap."""
    validate_https_url(url, allowed_hosts=allowed_hosts)
    with requests.get(
        url,
        headers=headers,
        timeout=REQUEST_TIMEOUT_SECONDS,
        stream=True,
    ) as resp:
        resp.raise_for_status()
        # Re-verify final URL after any HTTP redirects.
        validate_https_url(resp.url, allowed_hosts=allowed_hosts)

        chunks: list[bytes] = []
        total = 0
        for chunk in resp.iter_content(chunk_size=65536):
            if not chunk:
                continue
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(
                    f"Downloaded file from {resp.url} exceeds {max_bytes} byte limit"
                )
            chunks.append(chunk)
        return b"".join(chunks)


def find_latest_excel_link(
    html: str,
    base_url: str,
    allowed_hosts: tuple[str, ...] = ALLOWED_DC_HOSTS,
) -> tuple[str, str]:
    """Find the latest official IDD Waiver Rates Excel link on the DDS page.

    Only considers HTTPS links whose host matches `allowed_hosts`.
    Returns (absolute_url, decoded_filename).
    Raises ValueError if no valid Excel link can be found.
    """
    soup = BeautifulSoup(html, "html.parser")
    candidates: list[tuple[int, str, str]] = []

    for anchor in soup.find_all("a", href=True):
        href = anchor["href"].strip()
        if not _EXCEL_EXT_RE.search(href):
            continue

        abs_url = urljoin(base_url, href)
        try:
            validate_https_url(abs_url, allowed_hosts=allowed_hosts)
        except ValueError:
            continue

        filename = unquote(Path(urlparse(abs_url).path).name)
        label = normalize_whitespace(anchor.get_text(" "))
        haystack = f"{filename} {label}".lower()

        score = 0
        if "idd" in haystack:
            score += 4
        if "waiver" in haystack:
            score += 3
        if "rate" in haystack:
            score += 3
        if filename.lower().endswith(".xlsx"):
            score += 1

        # Prefer newer year if multiple Excel links appear on the page.
        years = [int(y) for y in re.findall(r"\b(20\d{2})\b", haystack)]
        max_year = max(years) if years else 0
        candidates.append((score * 10000 + max_year, abs_url, filename))

    if not candidates:
        raise ValueError(f"No Excel (.xlsx/.xls) link found on {base_url}")

    candidates.sort(key=lambda item: item[0], reverse=True)
    _, best_url, best_filename = candidates[0]
    return best_url, best_filename


def _read_excel_sheets(excel_bytes: bytes, filename: str) -> list[tuple[str, list[list[Any]]]]:
    """Read sheets from .xlsx (openpyxl) or .xls (xlrd) into lists of row values."""
    if filename.lower().endswith(".xls") and not filename.lower().endswith(".xlsx"):
        import xlrd  # lazy import so .xlsx works without xlrd if needed

        book = xlrd.open_workbook(file_contents=excel_bytes)
        sheets: list[tuple[str, list[list[Any]]]] = []
        for sheet in book.sheets():
            rows = [sheet.row_values(r) for r in range(sheet.nrows)]
            sheets.append((sheet.name, rows))
        return sheets

    _validate_xlsx_zip(excel_bytes)
    wb = openpyxl.load_workbook(io.BytesIO(excel_bytes), data_only=True, read_only=True)
    try:
        sheets = []
        for name in wb.sheetnames:
            ws = wb[name]
            rows = [list(row) for row in ws.iter_rows(values_only=True)]
            sheets.append((name, rows))
        return sheets
    finally:
        wb.close()


def _locate_rates_table(
    sheets: list[tuple[str, list[list[Any]]]],
) -> tuple[str, list[list[Any]], int, dict[str, Any]]:
    """Locate the master rates sheet and map its header columns dynamically."""
    for sheet_name, rows in sheets:
        for row_idx, row in enumerate(rows[:20]):
            normalized = [normalize_whitespace(cell).lower() for cell in row]
            desc_col = next(
                (i for i, h in enumerate(normalized) if "service description" in h),
                None,
            )
            code_col = next(
                (i for i, h in enumerate(normalized) if "procedure code" in h),
                None,
            )
            if desc_col is None or code_col is None:
                continue

            unit_col = next(
                (i for i, h in enumerate(normalized) if "unit" in h),
                None,
            )

            # Discover all effective-date rate columns (e.g. 'Effective Jan 1, 2026').
            rate_cols: list[tuple[date, int, str]] = []
            for col_idx, cell in enumerate(row):
                if col_idx in (desc_col, code_col, unit_col):
                    continue
                header_text = normalize_whitespace(cell)
                if "effective" not in header_text.lower():
                    continue
                eff_date = parse_date_from_header(header_text)
                if eff_date is not None:
                    rate_cols.append((eff_date, col_idx, header_text))

            if not rate_cols:
                continue

            rate_cols.sort(key=lambda item: item[0])
            col_map = {
                "desc_col": desc_col,
                "code_col": code_col,
                "unit_col": unit_col,
                "rate_cols": rate_cols,
            }
            return sheet_name, rows, row_idx, col_map

    raise ValueError(
        "Could not locate master rates table with 'Service Description', "
        "'Procedure Codes', and 'Effective <date>' columns"
    )


def _collapse_rate_periods(
    dated_rates: list[tuple[date, float]],
) -> list[tuple[str, str, float]]:
    """Convert chronological (effective_date, rate) pairs into (start, end, rate) spans.

    Consecutive periods with the exact same rounded rate are merged into one
    continuous span. The latest period has an empty string for effectiveEnd.
    """
    if not dated_rates:
        return []

    merged: list[tuple[date, float]] = [dated_rates[0]]
    for eff_date, rate_val in dated_rates[1:]:
        if rate_val != merged[-1][1]:
            merged.append((eff_date, rate_val))

    spans: list[tuple[str, str, float]] = []
    for idx, (start_dt, rate_val) in enumerate(merged):
        if idx + 1 < len(merged):
            end_dt = merged[idx + 1][0] - timedelta(days=1)
            end_str = format_mmddyyyy(end_dt)
        else:
            end_str = ""
        spans.append((format_mmddyyyy(start_dt), end_str, rate_val))
    return spans


def parse_dc_workbook(
    excel_bytes: bytes,
    source_url: str,
    source_file: str,
    program: str = "DDS IDD Waiver",
    updated_at: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Parse a DC DDS IDD Waiver Excel workbook into schema v1 payload + stats."""
    sheets = _read_excel_sheets(excel_bytes, source_file)
    sheet_name, rows, header_idx, col_map = _locate_rates_table(sheets)

    desc_col: int = col_map["desc_col"]
    code_col: int = col_map["code_col"]
    unit_col: int | None = col_map["unit_col"]
    rate_cols: list[tuple[date, int, str]] = col_map["rate_cols"]

    rates: list[dict[str, Any]] = []
    seen_exact: set[tuple[str, str, str, str, float]] = set()
    skipped_non_code = 0
    skipped_non_numeric = 0
    skipped_duplicates = 0

    for row in rows[header_idx + 1 :]:
        if not row or len(row) <= max(desc_col, code_col):
            continue

        raw_code = row[code_col] if code_col < len(row) else None
        parsed_code = parse_procedure_code_and_modifiers(raw_code)
        if parsed_code is None:
            if normalize_whitespace(raw_code):
                skipped_non_code += 1
            continue

        code, modifiers = parsed_code
        description = normalize_whitespace(row[desc_col] if desc_col < len(row) else "")
        unit_type = (
            normalize_unit_type(row[unit_col])
            if unit_col is not None and unit_col < len(row)
            else ""
        )
        if not description:
            continue

        dated_rates: list[tuple[date, float]] = []
        for eff_date, col_idx, _ in rate_cols:
            raw_val = row[col_idx] if col_idx < len(row) else None
            rate_val = normalize_rate(raw_val)
            if rate_val is not None:
                dated_rates.append((eff_date, rate_val))

        if not dated_rates:
            skipped_non_numeric += 1
            continue

        for eff_start, eff_end, rate_val in _collapse_rate_periods(dated_rates):
            # Preserve distinct tiers/acuity levels sharing (code, modifiers, effectiveStart)
            # when description or rate differs; only skip exact duplicates.
            exact_key = (code, modifiers, description, eff_start, rate_val)
            if exact_key in seen_exact:
                skipped_duplicates += 1
                continue
            seen_exact.add(exact_key)
            rates.append(
                {
                    "code": code,
                    "modifiers": modifiers,
                    "description": description,
                    "rate": rate_val,
                    "unitType": unit_type,
                    "effectiveStart": eff_start,
                    "effectiveEnd": eff_end,
                }
            )

    sorted_rates = sort_rates(rates)
    payload: dict[str, Any] = {
        "schemaVersion": SCHEMA_VERSION,
        "contentHash": compute_content_hash(sorted_rates),
        "state": "DC",
        "program": program,
        "sourceUrl": source_url,
        "sourceFile": source_file,
        "updatedAt": updated_at or utc_now_iso(),
        "rates": sorted_rates,
    }
    validate_schedule(payload)

    effective_dates = sorted({r["effectiveStart"] for r in sorted_rates})
    stats = {
        "sheet": sheet_name,
        "rateColumns": [hdr for _, _, hdr in rate_cols],
        "totalRows": len(sorted_rates),
        "uniqueCodes": len({r["code"] for r in sorted_rates}),
        "uniqueCodeModifierPairs": len({(r["code"], r["modifiers"]) for r in sorted_rates}),
        "effectiveDates": effective_dates,
        "skippedNonCode": skipped_non_code,
        "skippedNonNumeric": skipped_non_numeric,
        "skippedDuplicates": skipped_duplicates,
    }
    return payload, stats


def fetch_and_parse(state_config: dict[str, Any] | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """Fetch the live DC DDS page, download the latest Excel sheet, and parse it."""
    cfg = state_config or get_state_config("DC")
    source_url = cfg["sourceUrl"]
    program = cfg["program"]

    headers = {"User-Agent": USER_AGENT}
    page_bytes = _safe_download(source_url, headers=headers, allowed_hosts=ALLOWED_DC_HOSTS)
    page_html = page_bytes.decode("utf-8", errors="replace")

    excel_url, filename = find_latest_excel_link(
        page_html, source_url, allowed_hosts=ALLOWED_DC_HOSTS
    )
    excel_bytes = _safe_download(excel_url, headers=headers, allowed_hosts=ALLOWED_DC_HOSTS)

    return parse_dc_workbook(
        excel_bytes=excel_bytes,
        source_url=source_url,
        source_file=filename,
        program=program,
    )


if __name__ == "__main__":
    schedule, summary = fetch_and_parse()
    print(f"Parsed DC schedule from {schedule['sourceFile']}")
    print(f"Summary: {summary}")
    print("Sample rows:")
    for sample in schedule["rates"][:5]:
        print(" ", sample)
