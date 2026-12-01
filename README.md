# HarvestShield

AI & Weather-Aware Post-Harvest Dispatch Intelligence (Adaptics – Open Innovation Hackathon 2026).

> **Current Implementation Status: Milestone 5 Complete (AGMARKNET Market Price Integration)**
> Streamlit UI is planned for a future milestone pending explicit approval.

## Implemented Scope
- **Milestone 1 (Foundation):** Environment-safe configuration (`src/harvestshield/config.py`), 9-table SQLite schema with `PRAGMA foreign_keys = ON` and audit indexes (`src/harvestshield/db/schema.py`), primary-source provenance validator (`src/harvestshield/domain/provenance.py`), Gate 4 threshold safety & `HumanThresholdException` (`src/harvestshield/domain/threshold_safety.py`), and versioned crop registry (`src/harvestshield/domain/crop_registry.py`).
- **Milestone 2 (Deterministic Engine):** Full-precision VPD moisture shrink, $Q_{10}$ biological decay with separate calibration-interval tracking, separate chilling and freezing penalties (`FreezePenaltyConfig`), closed-form cull fraction, Estimated Arrival Condition Tiers (`Tier 1/2/3`), cost waterfall, 5-gate cold-hub checks, and deterministic ranking + SQLite audit snapshot persistence (`src/harvestshield/engine/`).
- **Milestone 3 (Open-Meteo Weather Integration):** Configurable HTTP client with unit/schema validation, timeouts & retries (`src/harvestshield/integrations/weather/open_meteo.py`), SQLite `weather_observations` persistence with temporal window + age freshness (`src/harvestshield/integrations/weather/repository.py`), fractional-hour `WeatherSegment` mapping preserving crate heat offset and `origin_anchored_proxy_not_route_wide` scope.
- **Milestone 4 (Gemini Vision Crop Quality Assessment):** Secure image intake with EXIF/PII stripping (`src/harvestshield/integrations/vision/image_intake.py`), structured `google-genai` client (`src/harvestshield/integrations/vision/gemini_client.py`), crop-registry & maturity validation (`src/harvestshield/integrations/vision/crop_validator.py`), explicitly uncalibrated `Q_eff` heuristic mapping (`src/harvestshield/integrations/vision/q_eff_mapper.py`), and SQLite audit persistence (`src/harvestshield/integrations/vision/repository.py`).
- **Milestone 5 (AGMARKNET Market Price Integration):** Official data.gov.in AGMARKNET mandi price integration for Tomato, Onion, Mango and Spinach (`src/harvestshield/integrations/market_prices/`). Paginated HTTP client with configurable timeout and bounded exponential-backoff retry, explicit INR/quintal → INR/kg unit conversion (÷ 100) with original values preserved, freshness classification (fresh / usable / stale), idempotent SQLite persistence, commodity/location mapping, and optimizer integration that **never fabricates or interpolates missing prices** (`MarketPriceUnavailableError` / `MarketPriceStaleError` safety contract).

## AGMARKNET Market Price Setup (Milestone 5)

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
- Data freshness: `fresh` ≤ 48 h; `usable` ≤ 7 days; `stale` > 7 days.
- Missing and stale prices raise explicit errors — HarvestShield **never fabricates or interpolates prices**.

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
