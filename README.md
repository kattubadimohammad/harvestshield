# HarvestShield

AI & Weather-Aware Post-Harvest Dispatch Intelligence (Adaptics – Open Innovation Hackathon 2026).

> **Current status:** The Streamlit prototype is implemented and deployed on Streamlit Cloud backed by PostgreSQL (Supabase) in production and SQLite for local development/testing. Authenticated workflows cover organization-scoped batch registration, Gemini-assisted image assessment, mandatory human review, market/weather evidence, deterministic dispatch comparison with safety gates, reports/history, user administration, and an illustrative public demo walkthrough.
>
> **Verification status:** The latest verified automated regression suite result on `main` (`ca589b59146865b71624a74397d34b803d2213b4`) is **331 passed, 0 failed, 1 skipped** (`pytest -q`). The 1 skipped test is the optional live PostgreSQL integration test (`tests/test_postgres_integration.py:150`), which was skipped because `HARVESTSHIELD_TEST_POSTGRES_URL` was not configured in the sandboxed test environment. Live AGMARKNET and full end-to-end dispatch results remain subject to API availability, valid source observations, configured credentials, and eligible reviewed batches.

## Live prototype

- **Streamlit app:** https://harvestshield-mk.streamlit.app/
- **GitHub repository:** https://github.com/kattubadimohammad/harvestshield
- **Owner LinkedIn:** https://www.linkedin.com/in/kattubadi-mohammad/

## Application workflow

1. **Overview** — project purpose, current deployment notes, and starting point.
2. **Register Batch** — save crop, harvest time, quantity, and origin.
3. **Quality Assessment** — upload a produce image for AI-assisted visible observations. Requires configured Gemini access and available provider quota.
4. **Human Review & Approval** — an authenticated reviewer accepts, overrides, or rejects a saved assessment. Unreviewed or rejected batches cannot proceed to dispatch.
5. **Market & Weather** — fetch origin-anchored Open-Meteo weather and available AGMARKNET mandi observations. These are contextual observations, not guaranteed route conditions or sale prices.
6. **Dispatch Optimizer** — compare eligible direct-to-market options using the deterministic engine. It requires an accepted human review, verified market, usable fresh price observations, weather inputs, and explicit operating costs. If prerequisites are missing, the workflow should block rather than invent values.
7. **Reports & History** — inspect saved batches, recommendation snapshots, and recorded outcomes; download the displayed records as CSV.
8. **User Administration** — `PLATFORM_ADMIN` and `ORG_ADMIN` account/role management (`ORG_ADMIN` scoped strictly to its own organization).
9. **Demo Walkthrough (Simulated Public Mode)** — unauthenticated visitors land on a clearly labelled illustrative walkthrough that makes no live API calls and creates no operational database records, keeping production data isolated from public demo traffic.

## Important limitations

- AGMARKNET prices are daily mandi observations, not real-time prices or guaranteed sale prices.
- Prices are reported in INR per quintal (100 kg); the application normalizes to INR/kg by dividing by 100 and retains source units/provenance.
- Market availability varies by commodity, variety, mandi, and reporting date. Current prototype market coverage is limited; check the live page before presenting a market result.
- Weather is an origin-anchored proxy, not route-wide telemetry.
- AI image observations are not food-safety certification, official grading, internal quality testing, or exact shelf-life prediction.
- The proposed quality factor and crop deterioration/price adjustment parameters are uncalibrated heuristics unless explicitly supported by validated evidence.
- A successful Incognito page load confirms public reachability only. It does not prove Gemini, AGMARKNET, weather, or dispatch integrations are all functioning at demo time.
- Do not use household/test produce as commercial field evidence or claim measured farmer income, spoilage, or loss reductions without a field pilot.

## Implemented engineering scope

- **M1 — Foundation:** environment-safe configuration (fail-closed `HARVESTSHIELD_ENV=production` PostgreSQL guard), schema and audit indexes, provenance validation, threshold safety, and versioned crop registry.
- **M2 — Deterministic engine:** quality/deterioration and cost calculations, feasibility checks, cold-hub safety gates, ranking, and persisted recommendation snapshots.
- **M3 — Weather integration:** Open-Meteo client, schema/unit validation, freshness handling, persistence, and origin-anchored weather segments (`origin_anchored_proxy_not_route_wide`).
- **M4 — Vision assessment:** sanitized image intake, structured Gemini client, crop/maturity validation, uncalibrated quality-factor proposal, and mandatory `HUMAN_REVIEWER` separation-of-duties approval before dispatch.
- **M5 — Market prices:** AGMARKNET 2.0 / `data.gov.in` integration with explicit staleness/unavailability blocks (`MarketPriceUnavailableError`, `MarketPriceStaleError`) rather than fabricated prices.
- **Production PostgreSQL, Auth & Tenant Isolation:** versioned PostgreSQL migrations (`0001`–`0005`), Argon2id password hashing, server-side sessions, 6-role RBAC (`PLATFORM_ADMIN`, `ORG_ADMIN`, `FPO_MANAGER`, `OPERATOR`, `HUMAN_REVIEWER`, `VIEWER`), strict `organization_id` tenant scoping, and legacy-record quarantine controls.
- **Streamlit prototype:** deployed with public simulated Demo Walkthrough isolation and authenticated PostgreSQL-backed operational pages. End-to-end estimates depend on live provider availability, valid operational inputs, and uncalibrated parameter disclosures.

## AGMARKNET market price setup

The data.gov.in API key must be provided through the `DATA_GOV_IN_API_KEY` environment variable and must never be hardcoded or committed.

PowerShell:
```powershell
$env:DATA_GOV_IN_API_KEY = "your-api-key-here"
python scripts/smoke_test_data_gov.py --commodity Tomato --limit 5 --timeout 60
```

Obtain an API key from https://data.gov.in/user/register.

**Dataset:** Current Daily Price of Various Commodities from Various Markets (Mandi)  
**Publisher:** Directorate of Marketing and Inspection, Ministry of Agriculture and Farmers Welfare, Government of India  
**Resource ID:** `9ef84268-d588-465a-a308-a864a43d0070`  
**Reference:** https://data.gov.in/resource/current-daily-price-various-commodities-various-markets-mandi

## Run locally

```powershell
python -m pip install -e ".[dev]"
python -m streamlit run app.py
```

Run automated tests:
```powershell
python -m pytest -q
```

Automated tests use mocked external services; they do not replace live API smoke tests.

## Judge demo checklist

- Open the deployed app in a private/incognito browser before the session.
- Confirm the app loads and that required secrets are configured in the deployment.
- Use a clearly identified test/demo batch; do not present synthetic or household test data as field evidence.
- Demonstrate batch registration and the quality-assessment limitations.
- Show human review and explain why dispatch is blocked until approval.
- Fetch market/weather data only if live sources respond; show source date, units, and freshness.
- Run dispatch only if all prerequisites are met. If blocked, explain the safety gate rather than bypassing it.
- Show Reports & History and distinguish saved snapshots from live quotes.
- Keep the illustrative Demo Walkthrough clearly labelled as illustrative.
