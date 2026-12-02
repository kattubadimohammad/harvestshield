# HarvestShield

AI & Weather-Aware Post-Harvest Dispatch Intelligence (Adaptics – Open Innovation Hackathon 2026).

> **Current status:** The Streamlit prototype is implemented and deployed. Batch registration, Gemini-assisted image assessment, human review, market/weather workflows, dispatch comparison, reports/history, and an illustrative demo walkthrough are present in the application. The public deployment has been opened successfully in an Incognito browser by the project owner. This confirms public reachability, not end-to-end correctness of every live integration.
>
> **Verification status:** The latest recorded automated suite result in this repository history is 129 passing tests (GitHub Actions run `46653647971`, commit `85b750c02ef7ca9f3126f7bf56f2c4830c2fc89f`). Treat this as the last documented result, not a claim that the current HEAD has been re-tested. Live AGMARKNET and full end-to-end dispatch validation remain subject to API availability, valid source observations, configured credentials, and eligible reviewed batches.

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
8. **Demo Walkthrough** — a clearly labelled illustrative explanation that makes no live API calls and does not create operational records.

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

- **M1 — Foundation:** environment-safe configuration, SQLite schema and audit indexes, provenance validation, threshold safety, and versioned crop registry.
- **M2 — Deterministic engine:** quality/deterioration and cost calculations, feasibility checks, ranking, and persisted recommendation snapshots.
- **M3 — Weather integration:** Open-Meteo client, schema/unit validation, freshness handling, persistence, and origin-anchored weather segments.
- **M4 — Vision assessment:** sanitized image intake, structured Gemini client, crop/maturity validation, uncalibrated quality-factor proposal, and audit persistence.
- **M5 — Market prices:** AGMARKNET integration and source corrections are committed; live API smoke testing and final end-to-end acceptance remain pending.
- **Streamlit prototype:** application pages are implemented and deployed. End-to-end validation is still dependent on live provider availability and valid operational inputs.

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
