# Medicaid Fee Schedules

Lightweight, multi-state public repository that automatically fetches official state Medicaid waiver fee schedule spreadsheets on a schedule, normalizes them into clean static JSON files, and publishes them via **GitHub Pages** for read-only client consumption (e.g. a Chrome Extension). Zero PHI, zero authentication required.

## Live Endpoints (GitHub Pages)

Once GitHub Pages is enabled from the `main` branch (`/docs` folder):

- **Human-friendly viewer:** `https://<username>.github.io/medicaid-fee-schedules/` (and `?state=DC` to search DC rates)
- **Raw Index JSON (for clients):** `https://<username>.github.io/medicaid-fee-schedules/index.json`
- **Raw DC DDS IDD Waiver JSON (for clients):** `https://<username>.github.io/medicaid-fee-schedules/fee-schedules/dc.json`

GitHub Pages serves these static JSON files with automatic `ETag` and CORS headers, so clients can use conditional `If-None-Match` requests.

## Repository Layout

```text
medicaid-fee-schedules/
├── .github/workflows/update-fees.yml   # Cron (1st, 7th, 15th, 21st @ 12:00 UTC) + manual trigger
├── config/
│   └── sources.json                    # Single source of truth for all state page URLs & metadata
├── scripts/
│   ├── common.py                       # Normalization, schema validation, no-op diff detection
│   ├── run_all.py                      # Runs all enabled state converters & updates docs/index.json
│   └── states/
│       └── dc.py                       # DC DDS IDD Waiver Excel fetcher & parser
├── tests/
│   └── test_fee_schedules.py           # Unit tests for normalization, parsing, validation & diffs
├── docs/                               # GitHub Pages root
│   ├── .nojekyll
│   ├── index.json                      # Available states, schema versions, rate counts, timestamps
│   └── fee-schedules/
│       └── dc.json                     # Normalized DC Medicaid rates
├── requirements.txt
└── README.md
```

## Single Source of Truth for URLs (`config/sources.json`)

All state source page URLs live in one file: `config/sources.json`.

If a state moves its fee schedule publication page, update the `sourceUrl` field in `config/sources.json`—no code changes required.

## JSON Schema (v1)

```json
{
  "schemaVersion": 1,
  "state": "DC",
  "program": "DDS IDD Waiver",
  "sourceUrl": "https://dds.dc.gov/publication/idd-waiver-rates",
  "sourceFile": "2026 IDD and IFS Waiver Rates Effective July 1 2026 Updated 8.10.2026.xlsx",
  "updatedAt": "2026-12-04T12:00:00Z",
  "rates": [
    {
      "code": "T2021",
      "modifiers": "U4",
      "description": "Day Habilitation",
      "rate": 7.46,
      "unitType": "15 min",
      "effectiveStart": "07/01/2026",
      "effectiveEnd": ""
    }
  ]
}
```

### Normalization Rules
- `code`: trimmed, uppercase 5-character HCPCS/CPT code (e.g., `"T2021"`).
- `modifiers`: trimmed, uppercase, space-separated if multiple, `""` if none.
- `rate`: positive numeric float rounded to 2 decimal places.
- `effectiveStart` / `effectiveEnd`: `"MM/DD/YYYY"` string (or `""` if open-ended/current).
- `rates` are sorted deterministically by `(code, modifiers, effectiveStart)`.

## Local Usage

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Run all enabled converters and update docs/
python3 scripts/run_all.py

# Dry-run without writing files
python3 scripts/run_all.py --dry-run

# Run a single state
python3 scripts/run_all.py --state DC

# Run unit tests
pytest -q
```

## Adding a New State (e.g. MD or VA)

1. Add the state's entry (including `sourceUrl`, `program`, `converter`, and `outputFile`) to `config/sources.json`.
2. Create `scripts/states/<state>.py` exporting `fetch_and_parse(state_config) -> tuple[dict, dict]`.
3. Run `python3 scripts/run_all.py --state <STATE>` and `pytest -q`.
