# HarvestShield M6 — Technical Architecture

**Document status:** Technical design draft  
**Implementation status:** Not started; no application code is authorized by this document  
**Prerequisite:** M5 must be corrected, reviewed, and formally accepted before M6 implementation begins.  
**Architecture baseline:** Existing HarvestShield package structure and Architecture V2.1.4.

## 1. Objective and boundaries

This document translates `docs/M6_DASHBOARD_DESIGN.md` into a proposed technical structure for a Streamlit user interface.

The Streamlit layer is a presentation and workflow-orchestration layer. It must call the existing HarvestShield domain, engine, database, and integration modules. It must not replace them or introduce parallel business rules.

This design does not authorize:
- Streamlit implementation or dependency changes.
- Database schema changes or new tables.
- Changes to accepted M1–M4 modules.
- Changes to M5 until its correction work is approved.
- Deployment, authentication, or multi-user functionality.

## 2. Existing backend capabilities verified in the repository

The current repository exposes these relevant package interfaces:

| Existing package | Verified responsibility / public interface |
|---|---|
| `harvestshield.config` | Immutable `AppConfig`, environment-based settings, database path, secret-safe summary |
| `harvestshield.db` | `get_connection`, `initialize_database`, `migrate_database`, expected table list |
| `harvestshield.engine` | Batch/candidate models, deterministic dispatch evaluation/ranking, cost and spoilage functions, recommendation snapshot persistence |
| `harvestshield.integrations.vision` | Image validation/sanitization, Gemini client, crop/maturity validation, Q_eff proposal, human review, audit persistence, dispatch eligibility check |
| `harvestshield.integrations.weather` | Open-Meteo client/config, weather parsing, freshness models, origin weather retrieval, cache persistence, transit weather segment builder |
| `harvestshield.integrations.market_prices` | data.gov.in client/config, raw and normalized price models, normalizer, repository, service, explicit unavailable/stale errors |

The SQLite schema currently declares nine expected tables:
`crop_profiles`, `crop_deterioration_parameters`, `market_locations`, `mandi_prices`, `cold_storage_facilities`, `harvest_batches`, `weather_observations`, `dispatch_recommendations`, and `actual_batch_outcomes`.

The dashboard must use these existing contracts. Before implementation, the developer must inspect the exact function signatures and data models needed by each page and must not infer unexported interfaces.

## 3. Proposed high-level architecture

```text
Farmer / FPO user
       |
       v
Streamlit presentation layer
  - app entry point and navigation
  - page modules
  - reusable display components
       |
       v
UI workflow / application services
  - validate page inputs
  - call existing domain and integration services
  - translate known outcomes into UI states
  - coordinate persistence
       |
       +--------------------+--------------------+
       |                    |                    |
       v                    v                    v
Existing domain        Existing external      Existing database
and deterministic      integrations           repositories
engine                 - Gemini Vision         - SQLite
- crop registry        - Open-Meteo            - existing 9 tables
- provenance           - data.gov.in
- threshold safety
- optimizer
       |
       v
Auditable dispatch result and stored recommendation snapshot
```

The diagram is logical, not a claim that all service orchestration modules already exist. Any new UI service/adaptor modules must be introduced only during approved M6 implementation.

## 4. Proposed source layout

Proposed layout to be reconciled with the repository before coding:

```text
harvestshield/
├── app.py                         # Streamlit entry point
├── pages/
│   ├── 1_Overview.py
│   ├── 2_Register_Batch.py
│   ├── 3_Quality_Assessment.py
│   ├── 4_Market_Weather.py
│   ├── 5_Dispatch_Optimizer.py
│   └── 6_Reports_History.py
├── ui/
│   ├── components/                # reusable visual components
│   ├── services/                  # UI orchestration/adapters only
│   └── state.py                   # session-state keys/helpers
├── src/harvestshield/             # existing backend package; remains authoritative
├── tests/
│   ├── unit/
│   └── ui/
└── docs/
    ├── M6_DASHBOARD_DESIGN.md
    └── M6_TECHNICAL_ARCHITECTURE.md
```

This is a proposal, not a committed folder structure. Keep the existing `src/harvestshield/` package layout and current tests intact. Do not move or rename existing backend modules as part of M6 without separate approval.

## 5. Page-to-backend integration map

### 5.1 Overview

- Read persisted batch and recommendation information through existing database/repository access patterns.
- Aggregate only fields that actually exist and are semantically valid.
- Keep modelled estimates separate from recorded actual outcomes.
- Provide empty states when the database has no records.

### 5.2 Register Batch

- Load selectable crop profiles from the existing crop registry/database.
- Validate user input through existing Pydantic/domain constraints.
- Persist through the established database/domain workflow.
- Do not create a second batch schema in the UI.
- Confirm successful persistence before displaying a success message.

### 5.3 Quality Assessment

- Pass uploaded image bytes through the existing image-intake validation and sanitization path.
- Call the existing Gemini Vision client and crop/maturity validation workflow.
- Display structured observations and validation/review status.
- Use existing human-review and audit persistence functions.
- Respect the existing dispatch eligibility guard.
- Do not save or expose raw image bytes unless the existing approved workflow explicitly permits it.

### 5.4 Market & Weather

Weather:
- Use the existing Open-Meteo client and weather repository functions.
- Display source mode, timestamps, freshness, and origin-anchored scope.
- Do not imply route-wide weather coverage.

Market:
- Use the existing data.gov.in client, normalizer, repository, and service.
- Display source arrival date separately from local fetch time.
- Display original source unit/value alongside normalized INR/kg when available.
- Treat stale/unavailable exceptions as explicit UI states, not as zero prices.
- This page's market-price behavior cannot be finalized until M5 freshness and persistence corrections are accepted.

### 5.5 Dispatch Optimizer

- Construct engine inputs from validated batch data and accepted vision review, weather, market price, and dispatch candidate data.
- Use the existing engine models and public optimizer functions.
- Call the engine's optimization/ranking workflow; do not recalculate deterioration, costs, net return, eligibility, or ranking in Streamlit.
- Display the engine's returned values and blocked-option reasons without altering them.
- Persist using the existing recommendation snapshot function and related repository contract.
- Do not run normal optimization when mandatory input validation fails.

### 5.6 Reports & History

- Read existing batch, recommendation, and actual-outcome records.
- Preserve historical recommendation snapshots.
- Label source values, model estimates, and user-entered actuals distinctly.
- Do not treat missing actual values as zero.
- Export only fields that are safe and present.

## 6. Configuration and secrets

The existing `AppConfig.from_env()` loads settings from environment variables, including:
- `HARVESTSHIELD_DB_PATH`
- `GEMINI_API_KEY`
- `DATA_GOV_IN_API_KEY`
- Existing weather, price freshness, and optimizer-related settings.

Implementation should use the existing configuration loader rather than introducing duplicate environment parsing. If Streamlit deployment later requires `st.secrets`, an explicitly reviewed adapter may map secret values into the existing configuration path; secrets must never be committed.

Do not display API keys, connection strings, or secret values in the UI, logs, exception messages, screenshots, or exports. The existing `to_safe_summary()` is intended for non-secret diagnostics.

## 7. Database and resource lifecycle

- Use the existing database connection and initialization/migration functions.
- Do not create a second SQLite database or duplicate tables.
- Use short-lived connections or a carefully managed resource pattern appropriate to SQLite.
- Do not share a live SQLite connection across Streamlit sessions or threads without a verified concurrency design.
- Ensure write operations are explicit and transactional according to existing repository contracts.
- Do not run schema initialization/migrations on every page rerun unless the approved application bootstrap specifically requires it.

The final connection/session strategy must be tested with the intended Streamlit execution model before release.

## 8. Streamlit state and rerun behavior

Streamlit reruns scripts after widget interactions. Implementation should therefore:

- Keep only transient UI selections and workflow state in `st.session_state`.
- Use stable, namespaced session-state keys.
- Never treat session state as the authoritative record of a batch or recommendation.
- Prevent duplicate writes caused by reruns or repeated button clicks.
- Use explicit submit/action controls for network calls and database writes.
- Show loading and error states without exposing stack traces.
- Avoid automatically repeating paid Gemini requests on a normal page rerun.
- Avoid caching user-specific or sensitive records in a shared cache.
- Cache only safe, read-only data with an explicit TTL and invalidation policy.

## 9. Dependency management

The current `pyproject.toml` declares Google GenAI, Pillow, Pydantic, and Requests as runtime dependencies and pytest as a development dependency. Streamlit and Plotly are not currently declared in that file.

If M6 is approved, the implementation change must:
1. Select and pin compatible Streamlit and Plotly version ranges.
2. Update `pyproject.toml` and `requirements.txt` consistently.
3. Verify installation from a clean environment.
4. Run the existing M1–M5 test suite before adding UI tests.
5. Document the supported Python version and local run command.

Do not add these dependencies until M6 implementation is approved.

## 10. Error and status contract

The UI should distinguish at least:

- **Success:** backend operation completed and persisted where applicable.
- **Needs review:** assessment exists but human approval is pending.
- **Blocked:** safety, eligibility, or required-input rule prevents the action.
- **Stale:** source observation is outside the accepted freshness window.
- **Unavailable:** source data or service cannot provide a usable result.
- **Validation error:** user input or source payload failed validation.
- **Unexpected error:** show a safe user-facing message and retain diagnostic details only in protected logs.

Never silently replace an error, missing value, or stale value with zero or a made-up default.

## 11. Testing architecture

Proposed test layers:

1. **Existing backend regression:** run the complete current pytest suite unchanged.
2. **UI service unit tests:** mock existing backend boundaries and verify orchestration/translation.
3. **Page smoke tests:** verify navigation, page rendering, and empty states.
4. **Workflow tests:** register batch, assess image through mocked vision boundary, load mocked weather/market data, and render optimizer results.
5. **Safety tests:** missing/stale market price, failed weather, pending/rejected vision review, blocked cold hub, and database errors.
6. **Rerun/idempotency tests:** ensure reruns do not create duplicate batches, repeat external AI calls, or duplicate recommendation writes.

Automated tests must not require live Gemini or data.gov.in credentials. Live smoke tests remain separate and must be explicitly run when credentials and network access are available.

## 12. Security, privacy, and observability

- Validate file type and size through the existing image-intake path.
- Do not log image bytes, API keys, or unnecessary personal data.
- Keep diagnostic logs free of secrets.
- Do not expose raw exceptions or local file paths to end users.
- Do not add authentication or role-based access claims without an approved design.
- Clearly identify source, retrieval time, observation time, and data limitations in user-visible panels.

## 13. Implementation sequence after approval

Only after M5 acceptance and explicit M6 approval:

1. Inspect exact backend signatures and agree the adapter contracts.
2. Add the Streamlit/Plotly dependencies and minimal application shell.
3. Implement navigation and Overview empty state.
4. Implement batch registration through existing persistence.
5. Implement quality assessment and review workflow.
6. Implement market/weather panels with provenance and freshness.
7. Implement optimizer comparison using engine outputs only.
8. Implement reports/history.
9. Add UI and workflow tests; run the complete regression suite.
10. Review privacy, error handling, and deployment readiness.

Do not begin step 2 until the approval gate is satisfied.

## 14. Acceptance criteria

The technical architecture is ready for implementation planning when:
- Every page has a defined backend boundary.
- Existing backend packages remain authoritative.
- No duplicate optimizer or database schema is proposed.
- Secrets and uploaded images have explicit handling rules.
- Streamlit reruns cannot silently duplicate writes or paid AI calls.
- Missing/stale/blocked states are represented explicitly.
- Test layers cover regression, UI, workflow, safety, and idempotency.
- M5 acceptance and explicit M6 approval remain mandatory gates.

## 15. Open decisions for implementation planning

These items must be confirmed during the approved M6 implementation kickoff:
- Whether the app entry point will be repository-root `app.py` or another agreed location.
- Exact page/service module names after inspecting backend call signatures.
- Supported deployment environment and its secrets mechanism.
- Whether any authentication is required; none is assumed in this design.
- Whether any additional user roles or data-isolation requirements exist; none are assumed in this design.
- Final Streamlit/Plotly versions and test tooling.
