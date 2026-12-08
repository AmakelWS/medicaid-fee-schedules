"""Unit tests for normalization, historical merge, hashing, DC parsing, validation, and diffs."""

from __future__ import annotations

import io
import json
import shutil
import subprocess
import zipfile
from datetime import date

import openpyxl
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from scripts.common import (
    DOCS_DIR,
    DiffResult,
    build_signing_message,
    check_schedule_sanity,
    compute_content_hash,
    compute_schedule_diff,
    load_sources,
    merge_historical_rates,
    normalize_modifiers,
    normalize_rate,
    normalize_unit_type,
    parse_date_from_header,
    parse_procedure_code_and_modifiers,
    sign_schedule_payload,
    sort_rates,
    validate_https_url,
    validate_schedule,
    verify_schedule_signature,
)
from scripts.run_all import build_commit_message
from scripts.states.dc import _validate_xlsx_zip, find_latest_excel_link, parse_dc_workbook


def _make_sample_payload(rates=None, source_file="sample.xlsx", updated_at="2026-12-04T12:00:00Z"):
    rate_list = (
        rates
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
        ]
    )
    return {
        "schemaVersion": 1,
        "contentHash": compute_content_hash(rate_list),
        "state": "DC",
        "program": "DDS IDD Waiver",
        "sourceUrl": "https://dds.dc.gov/publication/idd-waiver-rates",
        "sourceFile": source_file,
        "updatedAt": updated_at,
        "rates": rate_list,
    }


class TestNormalization:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("u1, u2", "U1 U2"),
            ("  u1 / u2 / gt ", "U1 U2 GT"),
            ("U1-U2,  GT", "U1 U2 GT"),
            ("u4\xa0gt", "U4 GT"),
            ("", ""),
            (None, ""),
        ],
    )
    def test_normalize_modifiers(self, raw, expected):
        assert normalize_modifiers(raw) == expected

    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("T2033 U1\xa0", ("T2033", "U1")),
            ("  t2016   gt   u1  hi  v1 ", ("T2016", "GT U1 HI V1")),
            ("T2021, U1/U2", ("T2021", "U1 U2")),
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
            ("1 hour", "hour"),
            ("Hourly", "hour"),
            ("One Day", "day"),
            ("One day", "day"),
            ("Daily", "day"),
            ("Monthly", "month"),
            ("1 Unit", "unit"),
            ("Per Visit/15 minutes", "Per Visit/15 min"),
            ("One Assessment", "One Assessment"),
            ("", ""),
            (None, ""),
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

    def test_sort_rates_deterministic_with_tiers(self):
        unsorted = [
            {"code": "T2033", "modifiers": "U2", "effectiveStart": "07/01/2026", "description": "B", "rate": 20.0},
            {"code": "T2021", "modifiers": "U4", "effectiveStart": "07/01/2026", "description": "Tier 2 (1:3)", "rate": 10.0},
            {"code": "T2021", "modifiers": "U4", "effectiveStart": "07/01/2026", "description": "Tier 1 (1:1)", "rate": 15.0},
            {"code": "T2021", "modifiers": "U4", "effectiveStart": "01/01/2026", "description": "Tier 1 (1:1)", "rate": 14.0},
            {"code": "T2021", "modifiers": "", "effectiveStart": "01/01/2026", "description": "Base", "rate": 9.0},
        ]
        result = sort_rates(unsorted)
        assert [(r["code"], r["modifiers"], r["effectiveStart"], r["description"]) for r in result] == [
            ("T2021", "", "01/01/2026", "Base"),
            ("T2021", "U4", "01/01/2026", "Tier 1 (1:1)"),
            ("T2021", "U4", "07/01/2026", "Tier 1 (1:1)"),
            ("T2021", "U4", "07/01/2026", "Tier 2 (1:3)"),
            ("T2033", "U2", "07/01/2026", "B"),
        ]


class TestHistoricalMerge:
    def test_merge_auto_closes_prior_open_ended_rate(self):
        existing = [
            {
                "code": "T2021",
                "modifiers": "U4",
                "description": "Day Habilitation",
                "rate": 7.46,
                "unitType": "15 min",
                "effectiveStart": "07/01/2026",
                "effectiveEnd": "",
            }
        ]
        incoming = [
            {
                "code": "T2021",
                "modifiers": "U4",
                "description": "Day Habilitation",
                "rate": 7.85,
                "unitType": "15 min",
                "effectiveStart": "01/01/2027",
                "effectiveEnd": "",
            }
        ]
        merged = merge_historical_rates(existing, incoming, as_of=date(2027, 1, 15))
        assert len(merged) == 2
        assert merged[0]["effectiveStart"] == "07/01/2026"
        assert merged[0]["effectiveEnd"] == "12/31/2026"
        assert merged[0]["rate"] == 7.46
        assert merged[1]["effectiveStart"] == "01/01/2027"
        assert merged[1]["effectiveEnd"] == ""
        assert merged[1]["rate"] == 7.85

    def test_merge_keeps_continuous_period_when_rate_unchanged(self):
        existing = [
            {
                "code": "99509",
                "modifiers": "U4",
                "description": "In-Home Supports",
                "rate": 8.97,
                "unitType": "15 min",
                "effectiveStart": "01/01/2026",
                "effectiveEnd": "",
            }
        ]
        incoming = [
            {
                "code": "99509",
                "modifiers": "U4",
                "description": "In-Home Supports",
                "rate": 8.97,
                "unitType": "15 min",
                "effectiveStart": "01/01/2027",
                "effectiveEnd": "",
            }
        ]
        merged = merge_historical_rates(existing, incoming, as_of=date(2027, 1, 15))
        assert len(merged) == 1
        assert merged[0]["effectiveStart"] == "01/01/2026"
        assert merged[0]["effectiveEnd"] == ""
        assert merged[0]["rate"] == 8.97

    def test_merge_prunes_rows_older_than_24_months_and_keeps_recent(self):
        existing = [
            # Ended > 24 months before 2027-07-01 (cutoff 2025-07-01) -> should be pruned
            {
                "code": "T2021",
                "modifiers": "U4",
                "description": "Day Habilitation",
                "rate": 6.50,
                "unitType": "15 min",
                "effectiveStart": "01/01/2025",
                "effectiveEnd": "06/30/2025",
            },
            # Ended within 24 months -> must be kept
            {
                "code": "T2021",
                "modifiers": "U4",
                "description": "Day Habilitation",
                "rate": 7.28,
                "unitType": "15 min",
                "effectiveStart": "07/01/2025",
                "effectiveEnd": "06/30/2026",
            },
            # Open-ended -> always kept
            {
                "code": "T2021",
                "modifiers": "U4",
                "description": "Day Habilitation",
                "rate": 7.46,
                "unitType": "15 min",
                "effectiveStart": "07/01/2026",
                "effectiveEnd": "",
            },
        ]
        merged = merge_historical_rates(existing, [existing[2]], as_of=date(2027, 7, 1))
        assert [r["effectiveStart"] for r in merged] == ["07/01/2025", "07/01/2026"]


class TestContentHashValidationAndDiff:
    def test_content_hash_is_stable_and_order_independent(self):
        row_a = {
            "code": "T2021",
            "modifiers": "U4",
            "description": "Day Habilitation",
            "rate": 7.46,
            "unitType": "15 min",
            "effectiveStart": "07/01/2026",
            "effectiveEnd": "",
        }
        row_b = {
            "code": "99509",
            "modifiers": "U4",
            "description": "In-Home Supports",
            "rate": 8.97,
            "unitType": "15 min",
            "effectiveStart": "01/01/2026",
            "effectiveEnd": "",
        }
        h1 = compute_content_hash([row_a, row_b])
        h2 = compute_content_hash([row_b, row_a])
        assert h1 == h2
        assert len(h1) == 64

    def test_validate_schedule_accepts_valid_payload_with_empty_unit(self):
        payload = _make_sample_payload(
            rates=[
                {
                    "code": "T2021",
                    "modifiers": "U4",
                    "description": "Day Habilitation",
                    "rate": 7.46,
                    "unitType": "",
                    "effectiveStart": "07/01/2026",
                    "effectiveEnd": "",
                }
            ]
        )
        validate_schedule(payload)

    def test_validate_schedule_rejects_empty_rates(self):
        with pytest.raises(ValueError, match="non-empty"):
            validate_schedule(_make_sample_payload(rates=[]))

    def test_validate_schedule_rejects_bad_rate(self):
        bad = _make_sample_payload()
        bad["rates"][0]["rate"] = -1.0
        bad["contentHash"] = compute_content_hash(bad["rates"])
        with pytest.raises(ValueError, match="non-positive"):
            validate_schedule(bad)

    def test_validate_schedule_rejects_bad_date(self):
        bad = _make_sample_payload()
        bad["rates"][0]["effectiveStart"] = "2026-07-01"
        bad["contentHash"] = compute_content_hash(bad["rates"])
        with pytest.raises(ValueError, match="effectiveStart"):
            validate_schedule(bad)

    def test_validate_schedule_rejects_mismatched_content_hash(self):
        bad = _make_sample_payload()
        bad["contentHash"] = "0" * 64
        with pytest.raises(ValueError, match="contentHash mismatch"):
            validate_schedule(bad)

    def test_noop_diff_uses_content_hash_and_ignores_updated_at(self):
        old = _make_sample_payload(updated_at="2026-12-01T12:00:00Z")
        new = _make_sample_payload(updated_at="2026-12-07T12:00:00Z")
        assert old["contentHash"] == new["contentHash"]
        diff = compute_schedule_diff(old, new)
        assert diff.changed is False
        assert diff.total_rate_changes == 0

    def test_diff_detects_rate_change(self):
        old = _make_sample_payload()
        new = _make_sample_payload()
        new["rates"][0]["rate"] = 8.00
        new["contentHash"] = compute_content_hash(new["rates"])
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

    def test_parse_dc_workbook_preserves_distinct_acuity_tiers_and_periods(self):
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
        # Distinct tiers under the exact same code + modifiers -> BOTH must be preserved
        ws.append(["Day Hab with Meals (1:4)", "S9977 U4", "Daily", 9.23, 9.46])
        ws.append(["Individualized Day Supports with Meals (1:2)", "S9977 U4", "Daily", 9.24, 9.46])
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
        assert len(payload["contentHash"]) == 64

        # Both distinct tiers for S9977 U4 are preserved
        s9977_rows = [r for r in payload["rates"] if r["code"] == "S9977" and r["modifiers"] == "U4"]
        assert {r["description"] for r in s9977_rows} == {
            "Day Hab with Meals (1:4)",
            "Individualized Day Supports with Meals (1:2)",
        }
        assert all(r["unitType"] == "day" for r in s9977_rows)

        by_key = {
            (r["code"], r["modifiers"], r["description"], r["effectiveStart"]): r
            for r in payload["rates"]
        }

        # Changed rate split into Jan-Jun and Jul+
        assert by_key[("T2021", "U4", "Day Habilitation", "01/01/2026")]["rate"] == 7.28
        assert by_key[("T2021", "U4", "Day Habilitation", "01/01/2026")]["effectiveEnd"] == "06/30/2026"
        assert by_key[("T2021", "U4", "Day Habilitation", "07/01/2026")]["rate"] == 7.46
        assert by_key[("T2021", "U4", "Day Habilitation", "07/01/2026")]["effectiveEnd"] == ""

        # Unchanged rate collapsed
        assert by_key[("99509", "U4", "In-Home Supports", "01/01/2026")]["rate"] == 8.97
        assert by_key[("99509", "U4", "In-Home Supports", "01/01/2026")]["effectiveEnd"] == ""

        # N/A in Jan -> only Jul
        assert by_key[("96158", "HI", "Bereavement Counseling", "07/01/2026")]["rate"] == 41.32
        assert by_key[("96158", "HI", "Bereavement Counseling", "07/01/2026")]["unitType"] == "30 min"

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


class TestSecurityGuardrails:
    @pytest.mark.parametrize(
        "url",
        [
            "https://dds.dc.gov/publication/idd-waiver-rates",
            "https://dc.gov/file.xlsx",
            "https://sub.dds.dc.gov/path/file.xlsx",
        ],
    )
    def test_validate_https_url_accepts_allowed_hosts(self, url):
        assert validate_https_url(url, allowed_hosts=("dc.gov",)) == url

    @pytest.mark.parametrize(
        "url",
        [
            "http://dds.dc.gov/file.xlsx",
            "javascript:alert(1)",
            "data:text/html,<script>alert(1)</script>",
            "https://evil-dc.gov/file.xlsx",
            "https://dc.gov.evil.com/file.xlsx",
            "",
        ],
    )
    def test_validate_https_url_rejects_unsafe_or_off_domain(self, url):
        with pytest.raises(ValueError):
            validate_https_url(url, allowed_hosts=("dc.gov",))

    def test_validate_schedule_rejects_non_https_source_url(self):
        bad = _make_sample_payload()
        bad["sourceUrl"] = "javascript:alert(1)"
        with pytest.raises(ValueError, match="https://"):
            validate_schedule(bad)

    def test_find_latest_excel_link_ignores_off_domain_and_http(self):
        html = """
        <html><body>
          <a href="https://evil.com/2029%20IDD%20Waiver%20Rates.xlsx">2029 IDD Waiver Rates</a>
          <a href="http://dds.dc.gov/2028%20IDD%20Waiver%20Rates.xlsx">2028 IDD Waiver Rates</a>
          <a href="/files/2026%20IDD%20Waiver%20Rates.xlsx">2026 IDD Waiver Rates</a>
        </body></html>
        """
        url, filename = find_latest_excel_link(html, "https://dds.dc.gov/publication/idd-waiver-rates")
        assert url == "https://dds.dc.gov/files/2026%20IDD%20Waiver%20Rates.xlsx"
        assert filename == "2026 IDD Waiver Rates.xlsx"

    def test_check_schedule_sanity_blocks_large_rate_drop(self):
        existing_rates = [
            {
                "code": f"T{2000 + i}",
                "modifiers": "",
                "description": f"Service {i}",
                "rate": 10.0,
                "unitType": "15 min",
                "effectiveStart": "07/01/2026",
                "effectiveEnd": "",
            }
            for i in range(20)
        ]
        existing = _make_sample_payload(rates=existing_rates)
        shrunk = _make_sample_payload(rates=existing_rates[:10])
        with pytest.raises(ValueError, match="Anomalous rate count drop"):
            check_schedule_sanity(existing, shrunk)

        # Normal minor drop within threshold passes.
        slightly_smaller = _make_sample_payload(rates=existing_rates[:18])
        check_schedule_sanity(existing, slightly_smaller)

    def test_check_schedule_sanity_blocks_implausible_rate(self):
        extreme = _make_sample_payload()
        extreme["rates"][0]["rate"] = 250000.0
        extreme["contentHash"] = compute_content_hash(extreme["rates"])
        with pytest.raises(ValueError, match="Anomalous rate value"):
            check_schedule_sanity(None, extreme)

    def test_validate_xlsx_zip_blocks_zip_bomb_and_excess_entries(self):
        # Oversized uncompressed member
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("xl/sheet1.xml", b"A" * 2048)
        with pytest.raises(ValueError, match="uncompressed size"):
            _validate_xlsx_zip(buf.getvalue(), max_uncompressed_bytes=1024)

        # Too many entries
        buf2 = io.BytesIO()
        with zipfile.ZipFile(buf2, "w") as zf:
            for i in range(5):
                zf.writestr(f"f{i}.xml", b"x")
        with pytest.raises(ValueError, match="too many entries"):
            _validate_xlsx_zip(buf2.getvalue(), max_entries=3)

        # Corrupt / non-ZIP bytes
        with pytest.raises(ValueError, match="Invalid XLSX archive"):
            _validate_xlsx_zip(b"not a zip file")

    def test_docs_index_html_has_csp_and_no_inline_script_or_style(self):
        html = (DOCS_DIR / "index.html").read_text(encoding="utf-8")
        assert 'http-equiv="Content-Security-Policy"' in html
        assert "script-src 'self'" in html
        assert "style-src 'self'" in html
        assert 'name="referrer" content="no-referrer"' in html
        assert "<style>" not in html
        assert "<script>" not in html


class TestPayloadSigning:
    @staticmethod
    def _generate_p256_pem_pair() -> tuple[str, str]:
        priv = ec.generate_private_key(ec.SECP256R1())
        priv_pem = priv.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode("utf-8")
        pub_pem = priv.public_key().public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode("utf-8")
        return priv_pem, pub_pem

    def test_signing_message_matches_js_number_formatting(self):
        payload = _make_sample_payload(
            rates=[
                {
                    "code": "T2021",
                    "modifiers": "U4",
                    "description": "Day Habilitation",
                    "rate": 5000.0,
                    "unitType": "15 min",
                    "effectiveStart": "07/01/2026",
                    "effectiveEnd": "",
                }
            ]
        )
        msg = build_signing_message(payload)
        assert '"rate":5000,' in msg
        assert '"rate":5000.0' not in msg
        assert msg.startswith("fee-schedule-v1|1|DC|2026-12-04T12:00:00Z|[")

    def test_sign_and_verify_roundtrip_and_tamper_detection(self):
        priv_pem, pub_pem = self._generate_p256_pem_pair()
        payload = _make_sample_payload(
            rates=[
                {
                    "code": "T2021",
                    "modifiers": "U4",
                    "description": "Day Habilitation",
                    "rate": 7.46,
                    "unitType": "15 min",
                    "effectiveStart": "07/01/2026",
                    "effectiveEnd": "",
                },
                {
                    "code": "S5165",
                    "modifiers": "",
                    "description": "Environmental Accessibility",
                    "rate": 5000.0,
                    "unitType": "One Service",
                    "effectiveStart": "07/01/2026",
                    "effectiveEnd": "",
                },
            ]
        )
        payload["signature"] = sign_schedule_payload(payload, priv_pem)

        assert verify_schedule_signature(payload, pub_pem) is True
        assert verify_schedule_signature(payload, priv_pem) is True

        # Tampering with a rate invalidates signature
        tampered = dict(payload)
        tampered["rates"] = [dict(payload["rates"][0], rate=9.99), payload["rates"][1]]
        assert verify_schedule_signature(tampered, pub_pem) is False

        # Missing or malformed signature returns False
        unsigned = dict(payload)
        unsigned.pop("signature")
        assert verify_schedule_signature(unsigned, pub_pem) is False
        assert verify_schedule_signature(dict(payload, signature="not-base64!!!"), pub_pem) is False

    def test_commit_message_for_sign_only_change(self):
        assert (
            build_commit_message([("DC", DiffResult(True, 0, 0, 0, False), False)])
            == "Sign DC fee schedule"
        )

    @pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
    def test_python_signature_verifies_in_node_crypto_extension_format(self):
        """Cross-verify our Python IEEE-P1363 signature with the exact Node/Extension verifier."""
        priv_pem, pub_pem = self._generate_p256_pem_pair()
        payload = _make_sample_payload(
            rates=[
                {
                    "code": "T2021",
                    "modifiers": "U4",
                    "description": "Day Habilitation (Tier 1)",
                    "rate": 7.46,
                    "unitType": "15 min",
                    "effectiveStart": "07/01/2026",
                    "effectiveEnd": "",
                },
                {
                    "code": "S5165",
                    "modifiers": "",
                    "description": "Home Modification — Cap",
                    "rate": 5000.0,
                    "unitType": "One Service",
                    "effectiveStart": "07/01/2026",
                    "effectiveEnd": "",
                },
            ]
        )
        payload["signature"] = sign_schedule_payload(payload, priv_pem)

        node_script = """
        const crypto = require('node:crypto');
        const { payload, pubPem } = JSON.parse(process.argv[1]);
        const normalizedRates = (payload.rates || []).map((r) => ({
          code: String(r.code || '').trim().toUpperCase(),
          modifiers: typeof r.modifiers === 'string' ? r.modifiers.trim() : '',
          description: typeof r.description === 'string' ? r.description.trim().slice(0, 500) : '',
          rate: r.rate,
          unitType: typeof r.unitType === 'string' ? r.unitType.trim().slice(0, 64) : '',
          effectiveStart: typeof r.effectiveStart === 'string' ? r.effectiveStart.trim() : '',
          effectiveEnd: typeof r.effectiveEnd === 'string' ? r.effectiveEnd.trim() : ''
        }));
        const msg = `fee-schedule-v1|${Number(payload.schemaVersion || 0)}|${String(payload.state || '').trim().toUpperCase()}|${String(payload.updatedAt || '').trim()}|${JSON.stringify(normalizedRates)}`;
        const ok = crypto.verify(
          'sha256',
          Buffer.from(msg, 'utf8'),
          { key: pubPem, dsaEncoding: 'ieee-p1363' },
          Buffer.from(payload.signature, 'base64')
        );
        if (!ok) process.exit(2);
        """
        arg = json.dumps({"payload": payload, "pubPem": pub_pem})
        result = subprocess.run(
            ["node", "-e", node_script, arg],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"Node verification failed: {result.stderr}"
