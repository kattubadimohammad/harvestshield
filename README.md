# HarvestShield

AI & Weather-Aware Post-Harvest Dispatch Intelligence (Adaptics – Open Innovation Hackathon 2026).

> **Current Implementation Status: M1–M4 accepted; M5 implementation pending corrections and final review.**
> M6 (Streamlit UI) and M7 (end-to-end testing and deployment) have not started. Work on each milestone requires explicit approval.

## Implemented Scope
- **Milestone 1 (Foundation):** Environment-safe configuration (`src/harvestshield/config.py`), 9-table SQLite schema with `PRAGMA foreign_keys = ON` and audit indexes (`src/harvestshield/db/schema.py`), primary-source provenance validator (`src/harvestshield/domain/provenance.py`), Gate 4 threshold safety & `HumanThresholdException` (`src/harvestshield/domain/threshold_safety.py`), and versioned crop registry (`src/harvestshield/domain/crop_registry.py`).
- **Milestone 2 (Deterministic Engine):** Full-precision VPD moisture shrink, $Q_{10}$ biological decay with separate calibration-interval tracking, separate chilling and freezing penalties (`FreezePenaltyConfig`), closed-form cull fraction, Estimated Arrival Condition Tiers (`Tier 1/2/3`), cost waterfall, 5-gate cold-hub checks, and deterministic ranking + SQLite audit snapshot persistence (`src/harvestshield/engine/`).
- **Milestone 3 (Open-Meteo Weather Integration):** Configurable HTTP client with unit/schema validation, timeouts & retries (`src/harvestshield/integrations/weather/open_meteo.py`), SQLite `weather_observations` persistence with temporal window + age freshness (`src/harvestshield/integrations/weather/repository.py`), fractional-hour `WeatherSegment` mapping preserving crate heat offset and `origin_anchored_proxy_not_route_wide` scope.
- **Milestone 4 (Gemini Vision Crop Quality Assessment):** Secure image intake with EXIF/PII stripping (`src/harvestshield/integrations/vision/image_intake.py`), structured `google-genai` client (`src/harvestshield/integrations/vision/gemini_client.py`), crop-registry & maturity validation (`src/harvestshield/integrations/vision/crop_validator.py`), explicitly uncalibrated `Q_eff` heuristic mapping (`src/harvestshield/integrations/vision/q_eff_mapper.py`), and SQLite audit persistence (`src/harvestshield/integrations/vision/repository.py`).
- **Milestone 5 (AGMARKNET Market Price Integration — review pending):** Initial data.gov.in AGMARKNET integration is present in `src/harvestshield/integrations/market_prices/`, including a paginated HTTP client, INR/quintal-to-INR/kg normalization, commodity mapping, persistence, and market-price service. This milestone is **not yet accepted**. The following items remain to be corrected and verified before acceptance:
  1. Calculate price freshness from the source market `arrival_date`, not the local `fetched_at` timestamp.
  2. Demonstrate that the optimizer consumes the validated market price, rejects missing/stale prices, and snapshots price provenance.
  3. Verify that original source price values and units are retained without reconstructing them from rounded normalized values; add a safe migration if required.
  4. Verify re-ingestion updates fetch/provenance metadata while preserving distinct variety and grade records.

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
- The intended freshness bands are `fresh` ≤ 48 h; `usable` ≤ 7 days; `stale` > 7 days. Their implementation must be verified against the source `arrival_date` before M5 is accepted.
- Missing and stale prices are intended to raise explicit errors; optimizer enforcement remains part of the pending M5 verification.

### Manual live smoke test

Run after setting `DATA_GOV_IN_API_KEY`:

```bash
python scripts/smoke_test_data_gov.py --commodity Tomato --limit 5
python scripts/smoke_test_data_gov.py --commodity Onion --state Maharashtra --limit 10
python scripts/smoke_test_data_gov.py --commodity Spinach --market Delhi --limit 5
```

The script prints normalized prices (INR/kg), conversion formula, commodity
mapping status, and validation status.  The API key is NEVER displayed.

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
