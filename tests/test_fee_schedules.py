"""Unit tests for normalization, DC Excel parsing, validation, and no-op diffs."""

from __future__ import annotations

import io
from datetime import date

import openpyxl
import pytest

from scripts.common import (
    DiffResult,
    compute_schedule_diff,
    load_sources,
    normalize_rate,
    normalize_unit_type,
    parse_date_from_header,
    parse_procedure_code_and_modifiers,
    sort_rates,
    validate_schedule,
)
from scripts.run_all import build_commit_message
from scripts.states.dc import find_latest_excel_link, parse_dc_workbook


def _make_sample_payload(rates=None, source_file="sample.xlsx", updated_at="2026-12-04T12:00:00Z"):
    return {
        "schemaVersion": 1,
        "state": "DC",
        "program": "DDS IDD Waiver",
        "sourceUrl": "https://dds.dc.gov/publication/idd-waiver-rates",
        "sourceFile": source_file,
        "updatedAt": updated_at,
        "rates": rates
        if rates is not None
        else [
            {
                "code": "T2021",
                "modifiers": "U4",
                "description": "Day Habilitation",
                "rate": 7.46,
                "unitType": "15 min",
                "effectiveStart": "07/01/2026",
                "effectiveEnd": "",
            }
        ],
    }


class TestNormalization:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("T2033 U1\xa0", ("T2033", "U1")),
            ("  t2016   gt   u1  hi  v1 ", ("T2016", "GT U1 HI V1")),
            ("S9977", ("S9977", "")),
            ("G0152U1", ("G0152", "U1")),
            ("G0153 U2-UP GT", ("G0153", "U2 UP GT")),
            ("99509 U4 22", ("99509", "U4 22")),
            ("T2017 V3 \xa0TG", ("T2017", "V3 TG")),
            ("Includes delivery", None),
            ("", None),
            (None, None),
        ],
    )
    def test_parse_procedure_code_and_modifiers(self, raw, expected):
        assert parse_procedure_code_and_modifiers(raw) == expected

    @pytest.mark.parametrize(
        "raw,expected",
        [
            (31.0, 31.0),
            (7.4639945, 7.46),
            ("389.26079", 389.26),
            ("$1,129.09", 1129.09),
            ("N/A", None),
            ("Up to $2,500.00", None),
            ("$10,000 over 5 year period", None),
            ("Cap of $2,500", None),
            (0, None),
            (-5.0, None),
            (True, None),
            (None, None),
        ],
    )
    def test_normalize_rate(self, raw, expected):
        assert normalize_rate(raw) == expected

    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("15 minutes", "15 min"),
            ("30 minutes", "30 min"),
            ("One Day", "Daily"),
            ("One day", "Daily"),
            ("Daily", "Daily"),
            ("Per Visit/15 minutes", "Per Visit/15 min"),
            ("One Assessment", "One Assessment"),
        ],
    )
    def test_normalize_unit_type(self, raw, expected):
        assert normalize_unit_type(raw) == expected

    @pytest.mark.parametrize(
        "header,expected",
        [
            ("Effective Jan 1, 2026", date(2026, 1, 1)),
            ("Effective Jul 1, 2026", date(2026, 7, 1)),
            ("Effective July 1, 2026", date(2026, 7, 1)),
            ("Rates effective 01/01/2026", date(2026, 1, 1)),
            ("Effective 2026-10-01", date(2026, 10, 1)),
            ("Service Description", None),
        ],
    )
    def test_parse_date_from_header(self, header, expected):
        assert parse_date_from_header(header) == expected

    def test_sort_rates_deterministic(self):
        unsorted = [
            {"code": "T2033", "modifiers": "U2", "effectiveStart": "07/01/2026"},
            {"code": "T2021", "modifiers": "U4", "effectiveStart": "07/01/2026"},
            {"code": "T2021", "modifiers": "U4", "effectiveStart": "01/01/2026"},
            {"code": "T2021", "modifiers": "", "effectiveStart": "01/01/2026"},
        ]
        result = sort_rates(unsorted)
        assert [(r["code"], r["modifiers"], r["effectiveStart"]) for r in result] == [
            ("T2021", "", "01/01/2026"),
            ("T2021", "U4", "01/01/2026"),
            ("T2021", "U4", "07/01/2026"),
            ("T2033", "U2", "07/01/2026"),
        ]


class TestValidationAndDiff:
    def test_validate_schedule_accepts_valid_payload(self):
        validate_schedule(_make_sample_payload())

    def test_validate_schedule_rejects_empty_rates(self):
        with pytest.raises(ValueError, match="non-empty"):
            validate_schedule(_make_sample_payload(rates=[]))

    def test_validate_schedule_rejects_bad_rate(self):
        bad = _make_sample_payload()
        bad["rates"][0]["rate"] = -1.0
        with pytest.raises(ValueError, match="non-positive"):
            validate_schedule(bad)

    def test_validate_schedule_rejects_bad_date(self):
        bad = _make_sample_payload()
        bad["rates"][0]["effectiveStart"] = "2026-07-01"
        with pytest.raises(ValueError, match="effectiveStart"):
            validate_schedule(bad)

    def test_noop_diff_ignores_updated_at(self):
        old = _make_sample_payload(updated_at="2026-12-01T12:00:00Z")
        new = _make_sample_payload(updated_at="2026-12-07T12:00:00Z")
        diff = compute_schedule_diff(old, new)
        assert diff.changed is False
        assert diff.total_rate_changes == 0

    def test_diff_detects_rate_change(self):
        old = _make_sample_payload()
        new = _make_sample_payload()
        new["rates"][0]["rate"] = 8.00
        diff = compute_schedule_diff(old, new)
        assert diff.changed is True
        assert diff.modified == 1
        assert diff.added == 0
        assert diff.removed == 0

    def test_diff_detects_source_file_change_only(self):
        old = _make_sample_payload(source_file="old.xlsx")
        new = _make_sample_payload(source_file="new.xlsx")
        diff = compute_schedule_diff(old, new)
        assert diff.changed is True
        assert diff.source_file_changed is True
        assert diff.total_rate_changes == 0

    def test_commit_message_variants(self):
        assert (
            build_commit_message([("DC", DiffResult(True, 5, 0, 0, True), True)])
            == "Add DC fee schedule (5 rates)"
        )
        assert (
            build_commit_message([("DC", DiffResult(True, 1, 0, 2, True), False)])
            == "Update DC fee schedule (3 rate changes)"
        )
        assert (
            build_commit_message([("DC", DiffResult(True, 0, 0, 0, True), False)])
            == "Update DC fee schedule (source file updated)"
        )


class TestDCParser:
    def test_find_latest_excel_link(self):
        html = """
        <html><body>
          <a href="/files/2025%20IDD%20Waiver%20Rates.xlsx">2025 IDD Waiver Rates</a>
          <a href="/sites/default/files/2026%20IDD%20and%20IFS%20Waiver%20Rates.xlsx">
            2026 IDD and IFS Waiver Rates.xlsx
          </a>
        </body></html>
        """
        url, filename = find_latest_excel_link(html, "https://dds.dc.gov/publication/idd-waiver-rates")
        assert url == "https://dds.dc.gov/sites/default/files/2026%20IDD%20and%20IFS%20Waiver%20Rates.xlsx"
        assert filename == "2026 IDD and IFS Waiver Rates.xlsx"

    def test_find_latest_excel_link_raises_when_missing(self):
        with pytest.raises(ValueError, match="No Excel"):
            find_latest_excel_link("<html><body>No links</body></html>", "https://dds.dc.gov/")

    def test_parse_dc_workbook_handles_periods_and_quirks(self):
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Proposed Rates"
        ws.append(["IDD/IFS Waiver Service Rates"])
        ws.append(["A) Section Header"])
        ws.append([
            "Service Description",
            "Procedure Codes",
            "Billable Unit",
            "Effective Jan 1, 2026",
            "Effective Jul 1, 2026",
        ])
        # Changed rate -> two effective spans
        ws.append(["Day Habilitation", "T2021 U4", "15 minutes", 7.2814, 7.4639])
        # Unchanged rate -> collapsed to one open-ended span
        ws.append(["In-Home Supports", "99509 U4", "15 minutes", 8.9704, 8.9704])
        # N/A in Jan -> only Jul span
        ws.append(["Bereavement Counseling", "96158 HI", "30 minutes", "N/A", 41.32])
        # Concatenated code + hyphenated modifiers
        ws.append(["OT Assessment", "G0152U1", "15 minutes", 31.01, 31.78])
        ws.append(["Speech Group", "G0153 U2-UP GT", "15 minutes", 15.11, 15.49])
        # Non-code and cap rows should be skipped
        ws.append(["Day Hab Meal Modifier", "Includes delivery", "Flat rate", 15.58, 15.97])
        ws.append(["Specialized Rate", "T2016 XU", "One day", "Up to $2,500.00", "Up to $2,500.00"])

        buf = io.BytesIO()
        wb.save(buf)

        payload, stats = parse_dc_workbook(
            excel_bytes=buf.getvalue(),
            source_url="https://dds.dc.gov/publication/idd-waiver-rates",
            source_file="test.xlsx",
            updated_at="2026-12-04T12:00:00Z",
        )

        assert stats["skippedNonCode"] == 1
        assert stats["skippedNonNumeric"] == 1
        by_key = {(r["code"], r["modifiers"], r["effectiveStart"]): r for r in payload["rates"]}

        # Changed rate split into Jan-Jun and Jul+
        assert by_key[("T2021", "U4", "01/01/2026")]["rate"] == 7.28
        assert by_key[("T2021", "U4", "01/01/2026")]["effectiveEnd"] == "06/30/2026"
        assert by_key[("T2021", "U4", "07/01/2026")]["rate"] == 7.46
        assert by_key[("T2021", "U4", "07/01/2026")]["effectiveEnd"] == ""

        # Unchanged rate collapsed
        assert by_key[("99509", "U4", "01/01/2026")]["rate"] == 8.97
        assert by_key[("99509", "U4", "01/01/2026")]["effectiveEnd"] == ""
        assert ("99509", "U4", "07/01/2026") not in by_key

        # N/A in Jan -> only Jul
        assert by_key[("96158", "HI", "07/01/2026")]["rate"] == 41.32
        assert by_key[("96158", "HI", "07/01/2026")]["unitType"] == "30 min"

        # Concatenated + hyphenated normalized
        assert ("G0152", "U1", "07/01/2026") in by_key
        assert ("G0153", "U2 UP GT", "07/01/2026") in by_key

    def test_parse_dc_workbook_fails_loudly_on_bad_layout(self):
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["Unrelated", "Columns"])
        buf = io.BytesIO()
        wb.save(buf)
        with pytest.raises(ValueError, match="Could not locate master rates table"):
            parse_dc_workbook(buf.getvalue(), "https://example.com", "bad.xlsx")

    def test_sources_config_has_dc(self):
        sources = load_sources()
        assert "DC" in sources["states"]
        assert sources["states"]["DC"]["sourceUrl"] == "https://dds.dc.gov/publication/idd-waiver-rates"
