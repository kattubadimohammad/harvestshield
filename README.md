# HarvestShield

AI & Weather-Aware Post-Harvest Dispatch Intelligence (Adaptics – Open Innovation Hackathon 2026).

> **Current Implementation Status: M1–M4 accepted; M5 source corrections committed; 129 automated tests passing in GitHub Actions; live API smoke test and final acceptance pending.**
> M6 (Streamlit UI) and M7 (end-to-end testing and deployment) have not started. Work on each milestone requires explicit approval.

## Implemented Scope
- **Milestone 1 (Foundation):** Environment-safe configuration (`src/harvestshield/config.py`), 9-table SQLite schema with `PRAGMA foreign_keys = ON` and audit indexes (`src/harvestshield/db/schema.py`), primary-source provenance validator (`src/harvestshield/domain/provenance.py`), Gate 4 threshold safety & `HumanThresholdException` (`src/harvestshield/domain/threshold_safety.py`), and versioned crop registry (`src/harvestshield/domain/crop_registry.py`).
- **Milestone 2 (Deterministic Engine):** Full-precision VPD moisture shrink, $Q_{10}$ biological decay with separate calibration-interval tracking, separate chilling and freezing penalties (`FreezePenaltyConfig`), closed-form cull fraction, Estimated Arrival Condition Tiers (`Tier 1/2/3`), cost waterfall, 5-gate cold-hub checks, and deterministic ranking + SQLite audit snapshot persistence (`src/harvestshield/engine/`).
- **Milestone 3 (Open-Meteo Weather Integration):** Configurable HTTP client with unit/schema validation, timeouts & retries (`src/harvestshield/integrations/weather/open_meteo.py`), SQLite `weather_observations` persistence with temporal window + age freshness (`src/harvestshield/integrations/weather/repository.py`), fractional-hour `WeatherSegment` mapping preserving crate heat offset and `origin_anchored_proxy_not_route_wide` scope.
- **Milestone 4 (Gemini Vision Crop Quality Assessment):** Secure image intake with EXIF/PII stripping (`src/harvestshield/integrations/vision/image_intake.py`), structured `google-genai` client (`src/harvestshield/integrations/vision/gemini_client.py`), crop-registry & maturity validation (`src/harvestshield/integrations/vision/crop_validator.py`), explicitly uncalibrated `Q_eff` heuristic mapping (`src/harvestshield/integrations/vision/q_eff_mapper.py`), and SQLite audit persistence (`src/harvestshield/integrations/vision/repository.py`).
- **Milestone 5 (AGMARKNET Market Price Integration — verification pending):** Source corrections have been committed in `src/harvestshield/integrations/market_prices/`, `src/harvestshield/engine/`, and `src/harvestshield/db/schema.py`. Freshness now uses the source `arrival_date` anchored at 00:00 Asia/Kolkata; original INR/quintal values and units have dedicated database fields with an additive migration; re-ingestion uses an upsert; and the service now adapts verified market quotes into `MarketQuoteInput` with provenance carried into optimizer snapshots. The latest complete test suite passes in GitHub Actions (**129 passed in 1.66s**, run `46653647971`, commit `85b750c02ef7ca9f3126f7bf56f2c4830c2fc89f`). An earlier local run passed 112 tests at commit `5967934`; it predates the latest changes and is not represented as current local verification. The latest schema correction also allows missing min/max source prices and includes a migration for existing databases. The live data.gov.in smoke test has not been run because an API key was not supplied for this verification, and M5 still requires final review/acceptance. M5 is **not yet accepted**.

## AGMARKNET Market Price Setup (Milestone 5 — implementation under review)

### Environment variable

```bash
# PowerShell
$env:DATA_GOV_IN_API_KEY = "your-api-key-here"

# bash / zsh
export DATA_GOV_IN_API_KEY="your-api-key-here"
```

Obtain a free API key from: <https://data.gov.in/user/register>

**The API key must NEVER be hardcoded.** It is read exclusively from the
`DATA_GOV_IN_API_KEY` environment variable and is excluded from all logs and
diagnostic output.

### Data source attribution

> **Dataset:** Current Daily Price of Various Commodities from Various Markets (Mandi)  
> **Publisher:** Directorate of Marketing and Inspection, Ministry of Agriculture and Farmers Welfare, Government of India  
> **Platform:** data.gov.in  
> **Resource ID:** `9ef84268-d588-465a-a308-a864a43d0070`  
> **Reference:** <https://data.gov.in/resource/current-daily-price-various-commodities-various-markets-mandi>

### API limitations

- AGMARKNET prices are **daily mandi observations**, NOT real-time prices.
- Prices are reported in **INR per quintal** (1 quintal = 100 kg).
- HarvestShield converts to **INR per kg** by dividing by 100 (explicit, labelled).
- Converted values are **never treated as independent source observations**.
- Not all mandis report all commodities or varieties.
- The intended freshness bands are `fresh` ≤ 48 h; `usable` ≤ 7 days; `stale` > 7 days. Freshness is calculated from the source `arrival_date` anchored at 00:00 Asia/Kolkata; automated regression coverage is included in the passing 124-test suite.
- Missing and stale prices are intended to raise explicit errors; the market-price service rejects missing, stale, invalid-date, and unverified-market quotes before creating optimizer input; full end-to-end verification remains pending.

### Manual live smoke test

Run after setting `DATA_GOV_IN_API_KEY`:

```bash
python scripts/smoke_test_data_gov.py --commodity Tomato --limit 5 --timeout 60
python scripts/smoke_test_data_gov.py --commodity Onion --state Maharashtra --limit 10
python scripts/smoke_test_data_gov.py --commodity Spinach --market Delhi --limit 5
```

The script prints normalized prices (INR/kg), conversion formula, commodity
mapping status, and validation status.  The API key is NEVER displayed. The smoke-test timeout is configurable with `--timeout` (default 60 seconds), and an alternate verified resource endpoint can be supplied with `--base-url` or `DATA_GOV_IN_API_BASE_URL`. The application client also reads `DATA_GOV_IN_API_BASE_URL`; the legacy endpoint remains the default until the portal publishes or confirms a replacement endpoint.

## Running Tests
```bash
pytest -v
```
*(All automated `pytest` tests use mocked HTTP and mocked Gemini responses and never hit live external APIs — no `GEMINI_API_KEY` or `DATA_GOV_IN_API_KEY` required.)*

## Manual Live Open-Meteo Smoke Test
Run separately when network access is available to verify live Open-Meteo connectivity and parsing:
```bash
python scripts/smoke_test_open_meteo.py --lat 18.15 --lon 74.58 --hours 3.0
```
