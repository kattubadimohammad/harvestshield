# HarvestShield M6 — Streamlit Dashboard Design Specification

**Document status:** Design draft  
**Implementation status:** Not started — implementation requires explicit approval  
**Dependency:** M5 AGMARKNET integration must be corrected, reviewed, and accepted before M6 implementation begins.

## 1. Purpose

Define the user experience and integration boundaries for the HarvestShield Streamlit dashboard. This document is a design specification only. It does not authorize coding, schema changes, or changes to the accepted M1–M4 architecture.

The dashboard should help a farmer or FPO register a produce batch, review available intelligence, compare dispatch options, and record actual outcomes.

## 2. Navigation and pages

Use a simple sidebar with these pages:

1. **Overview** — batch and dispatch summary.
2. **Register Batch** — create a harvest batch.
3. **Quality Assessment** — upload an image and review visible observations.
4. **Market & Weather** — inspect source observations and freshness.
5. **Dispatch Optimizer** — compare eligible dispatch options.
6. **Reports & History** — review saved recommendations and actual outcomes.

Navigation must not imply that a workflow step has succeeded until its backend operation succeeds.

## 3. Page specifications

### 3.1 Overview

**Purpose:** Show a concise operational summary.

Proposed elements:
- Number of registered batches.
- Total registered quantity.
- Number of batches awaiting review.
- Number of recommendations available.
- Recent batches table.
- Recent recommendation activity.
- Clear empty state when no batches exist.

Rules:
- Calculate figures from persisted application data.
- Do not display illustrative or demo values as real farmer data.
- Label estimates as estimates and show the relevant observation or calculation date where available.
- Do not claim food loss has been prevented; show modelled or recorded quantities distinctly.

### 3.2 Register Batch

**Purpose:** Capture the minimum information needed to create a batch.

Proposed fields, subject to the existing domain model:
- Crop and crop profile.
- Variety, where supported.
- Quantity and unit.
- Harvest date/time.
- Origin location and coordinates, where available.
- Maturity stage, where supported.
- Intended dispatch date/time, where required by the engine.

Validation:
- Enforce existing Pydantic/domain validation and database constraints.
- Do not invent defaults for missing critical values.
- Preserve units and timezone context.
- Show field-level validation errors in plain language.
- Save only after explicit user submission and successful persistence.

### 3.3 Quality Assessment

**Purpose:** Let the user submit a produce image and review Gemini Vision observations.

Proposed workflow:
1. Select an existing batch or create one first.
2. Upload an accepted image format and size.
3. Show the image-intake result.
4. Request structured visual observations through the existing vision integration.
5. Display visible characteristics, maturity observations, confidence, validation status, and human-review status when supplied by the backend.
6. Require the appropriate review/approval workflow before using any accepted assessment downstream.

Safety and wording:
- Describe only visible characteristics.
- Never present the result as food-safety certification, an official grade, proof of hidden defects, or an exact shelf-life prediction.
- Do not convert model confidence into a scientific guarantee.
- Keep Q_eff explicitly identified as an uncalibrated heuristic unless traceable crop-specific calibration has been approved.
- Do not retain raw images unless the existing privacy and storage design explicitly permits it.

### 3.4 Market & Weather

**Purpose:** Present available source observations with their provenance and limitations.

Weather panel:
- Origin-anchored weather observations.
- Observation/forecast timestamp and retrieval timestamp, when available.
- Temperature and relative humidity.
- Freshness/cache status.
- Clear notice that origin weather is not route-wide telemetry.

Market panel:
- Commodity, variety, grade, market/location and price values when available.
- Original source unit and normalized INR/kg value.
- Source arrival date and fetch timestamp as separate fields.
- Source/publisher attribution and freshness status.
- Clear unavailable/stale state when a usable price cannot be established.

Rules:
- Do not label daily mandi observations as real-time prices.
- Do not fabricate, interpolate, or silently reuse stale prices.
- Do not display a price as current solely because it was fetched recently; freshness must be based on the source observation date.
- Disable downstream optimization when required market inputs fail the accepted freshness/availability rules.

### 3.5 Dispatch Optimizer

**Purpose:** Present deterministic engine results in a transparent comparison.

Proposed output:
- Eligible dispatch options ranked by the engine.
- Estimated marketable quantity and deterioration/cull estimates.
- Expected gross value.
- Transport, storage, handling, and other applicable costs.
- Estimated net return.
- Blocked/ineligible options with explicit reasons.
- Input provenance and timestamps used for the calculation.

Rules:
- Python engine remains the sole authority for deterioration, costs, net return, eligibility, and ranking.
- Gemini must not calculate or override financial outcomes.
- The UI must not recompute or modify engine results.
- Missing/stale mandatory inputs must block or qualify the result according to the engine's safety contract.
- Clearly label model outputs as estimates, not guaranteed sale prices or earnings.
- Persist recommendations only through the existing repository/service contract and retain the audit snapshot.

### 3.6 Reports & History

**Purpose:** Provide traceability for batches and decisions.

Proposed elements:
- Batch history with search/filter by crop, date, and status where supported.
- Recommendation history linked to its batch.
- Input/source timestamps and recommendation snapshot.
- Actual outcome entry using the existing outcome model.
- Predicted-versus-actual comparison only where both values exist.
- Export/shareable dispatch summary only after the underlying data is verified.

Rules:
- Distinguish predicted, user-entered actual, and externally sourced values.
- Never overwrite historical recommendation snapshots when new data arrives.
- Show missing actual outcomes as “not recorded,” not zero.

## 4. Primary user journey

1. Register a produce batch.
2. Upload a produce image and review the visual assessment.
3. Review available origin weather and mandi observations.
4. Run the deterministic dispatch optimizer when all required inputs pass validation.
5. Compare eligible options, costs, net returns, and blocked-option reasons.
6. Save/review the recommendation.
7. Record actual outcome when known.

Each step must show success, warning, blocked, or error states based on actual backend responses.

## 5. Proposed application structure

The final module layout must be reconciled with the existing repository before implementation. Proposed separation:

- app.py — Streamlit entry point and navigation.
- pages/ — page-level UI modules.
- components/ — reusable UI elements and display helpers.
- services/ — orchestration between UI and existing domain/integration services.
- Existing src/harvestshield/ — authoritative domain models, integrations, persistence, and deterministic engine.

Do not duplicate business logic in Streamlit pages. Do not introduce a second database schema or a second optimizer.

## 6. UI and accessibility guidelines

- Clean agricultural green/neutral palette with strong contrast.
- Consistent page titles, section labels, and units.
- Use tables for detailed records and charts only when they improve interpretation.
- Provide helpful empty, loading, validation, blocked, stale-data, and error states.
- Avoid relying on colour alone to communicate status.
- Keep the layout usable on common laptop screens and narrow mobile screens.
- Use plain English suitable for farmers and FPO operators; explain technical terms inline.

## 7. Security and privacy

- Read API credentials only from environment/secrets configuration.
- Never show secrets in the UI, logs, error messages, or exports.
- Validate uploaded file type and size through the existing image-intake safeguards.
- Do not expose stack traces or internal paths to end users.
- Do not store personal or farmer information beyond the defined application purpose.
- Do not add authentication or multi-user claims unless a separate approved design defines them.

## 8. M6 acceptance checklist (proposed)

M6 should be considered complete only when:

- All six pages load and navigate without errors.
- Batch registration validates and persists through existing services.
- Image assessment uses the existing vision workflow and enforces review/safety states.
- Weather and market panels show provenance, timestamps, and freshness accurately.
- Optimizer results come directly from the deterministic engine.
- Missing/stale mandatory inputs cannot silently produce a normal recommendation.
- Recommendations and actual outcomes use existing persistence contracts.
- UI tests cover success, empty, invalid, stale, blocked, and error states.
- No secrets or raw images are unintentionally exposed or committed.
- The complete automated test suite passes.

## 9. Dependencies and approval gates

- **M5 must be accepted first.** Its pending corrections include source-arrival-date freshness, verified optimizer integration and provenance snapshots, original source-value/unit retention, and correct re-ingestion behavior.
- Live Gemini and data.gov.in smoke tests remain separate from mocked automated tests and must be completed when credentials/network access are available.
- M6 implementation must not begin until the user explicitly approves it after M5 acceptance.
- M7 testing/deployment remains a separate later milestone and also requires approval.

## 10. Out of scope for this design

- Implementing Streamlit pages or application code.
- Changing the database schema or accepted architecture.
- Adding new AI models or allowing an LLM to calculate dispatch economics.
- Claiming calibrated shelf-life, official grading, food safety, guaranteed prices, or guaranteed savings.
- Deploying the application or publishing live farmer data.
