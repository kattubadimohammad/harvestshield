# HarvestShield M6 — Implementation Plan

**Document status:** Planning baseline  
**Implementation status:** In progress — Task 1 app shell committed; Tasks 2–9 pending  
**Prerequisite:** M5 must be corrected, reviewed, and formally accepted. M6 implementation also requires the user's explicit approval.  
**Related documents:** `M6_DASHBOARD_DESIGN.md`, `M6_TECHNICAL_ARCHITECTURE.md`

## 1. Purpose

This plan breaks the approved M6 dashboard scope into small, reviewable implementation tasks. It is intended to be followed one task at a time, with a test and review checkpoint before moving forward.

This document does not authorize implementation. It is a plan only.

## 2. Mandatory gates

Do not start M6 implementation until all conditions are met:

- M5 source-date freshness is corrected and tested using source `arrival_date`.
- Optimizer integration is demonstrated to consume validated market prices, reject missing/stale inputs, and retain price provenance in recommendation snapshots.
- Original source price values and units are retained without reconstructing them from rounded normalized values.
- Re-ingestion updates fetch/provenance metadata while preserving distinct variety and grade records.
- The complete M1–M5 automated test suite passes.
- Required live smoke tests are run when credentials and network access are available, with results and limitations documented.
- The user explicitly approves starting M6.

If a live smoke test cannot be run because credentials, quota, or network access are unavailable, record it as pending; do not report it as passed.

## 3. Implementation principles

1. Keep the existing `src/harvestshield/` backend authoritative.
2. Do not duplicate the optimizer, crop registry, validation rules, or database schema in the UI.
3. Use existing domain models, integration services, repositories, and safety guards.
4. Inspect exact function signatures and model fields before writing adapters.
5. Use mocked external services in automated tests; do not require live API keys for pytest.
6. Never present missing or stale inputs as valid data or as zero.
7. Avoid duplicate database writes and repeated paid Gemini requests caused by Streamlit reruns.
8. Keep each task small enough to review and revert independently.
9. Update README and this plan only when implementation status genuinely changes.
10. Do not proceed to the next task until the current task's acceptance checks pass and the user approves continuation.

## 4. Task sequence

### Task 0 — M5 readiness review

**Status:** Blocked / pending M5 corrections.

Work:
- Review all four M5 correction areas against the actual source code.
- Review new/updated tests and the complete test report.
- Confirm optimizer integration and provenance snapshot behavior.
- Record any live API smoke-test limitations.
- Update README milestone status only after evidence supports the change.

Acceptance:
- All four correction areas are demonstrated by code and tests.
- Full M1–M5 test suite passes.
- No unsupported claim of live API validation.
- User accepts M5.

**Exit gate:** Explicit M5 acceptance.

### Task 1 — Inspect backend contracts and create the minimal app shell

**Scope:**
- Inspect exact signatures and required models for database access, batch registration, vision workflow, weather retrieval, market price retrieval, optimizer execution, and history reads.
- Record the actual call contracts in a small adapter mapping before coding.
- Select the agreed Streamlit entry point and page navigation approach.
- Add Streamlit as a dependency only after M6 approval.
- Create a minimal app shell and six-page navigation with empty states.

**Tests:**
- Clean environment dependency installation.
- App starts without API credentials.
- All navigation pages render.
- No backend writes or external API calls happen merely by opening the app.

**Acceptance:**
- Navigation works.
- Empty states are clear.
- Existing M1–M5 regression suite remains green.
- No duplicate business logic or schema is introduced.

### Task 2 — Configuration, database lifecycle, and UI state foundation

**Scope:**
- Reuse `AppConfig.from_env()`.
- Define safe configuration initialization and database connection lifecycle.
- Define namespaced session-state keys for transient UI state only.
- Establish safe user-facing error/status mapping.
- Ensure no credentials or secrets are rendered or logged.

**Tests:**
- Missing optional API keys do not prevent the app shell from loading.
- Database initialization is not repeated unnecessarily on every rerun.
- Session state does not become the authoritative store for persisted records.
- Error messages do not expose secrets or stack traces.

**Acceptance:**
- App startup and page reruns are safe.
- Database connections are not shared unsafely across sessions/threads.
- No accidental duplicate writes.

### Task 3 — Overview page

**Scope:**
- Read persisted batches and recommendation records using existing repository/database contracts.
- Display batch counts, quantity totals, pending review counts, and recommendation counts only when supported by actual persisted fields.
- Add recent batches and recommendation activity tables.
- Add clear empty states.

**Tests:**
- Empty database.
- Normal seeded/test records.
- Missing optional fields.
- Database read failure.

**Acceptance:**
- No fabricated demo data in operational views.
- Predicted values are distinguished from actual recorded outcomes.
- All figures trace back to persisted data.

### Task 4 — Batch registration

**Scope:**
- Load selectable crops from the existing crop registry/database.
- Build a form using only fields supported by the existing batch model.
- Validate through existing Pydantic/domain constraints.
- Persist through the existing workflow.
- Show success only after confirmed persistence.

**Tests:**
- Valid batch.
- Missing required fields.
- Invalid units or values.
- Invalid date/time.
- Database failure.
- Double-click/rerun idempotency.

**Acceptance:**
- Batch is stored once.
- UI validation matches backend validation.
- No parallel batch schema is created.

### Task 5 — Quality assessment

**Scope:**
- Add accepted image upload controls.
- Pass bytes through existing image-intake validation and sanitization.
- Call the existing Gemini Vision workflow only on explicit user action.
- Display structured visual observations and review state.
- Use existing human-review and dispatch-eligibility guards.
- Avoid persisting raw image data unless explicitly supported by the approved backend design.

**Tests:**
- Valid image.
- Unsupported/corrupt/oversized image.
- Gemini quota/auth/timeout errors.
- Crop mismatch.
- Low confidence and human review required.
- Rejected review blocks dispatch.
- Streamlit rerun does not repeat a paid model call.

**Acceptance:**
- UI does not claim food-safety certification, official grade, hidden-defect detection, or exact shelf life.
- Q_eff remains clearly uncalibrated unless supported by approved calibration evidence.
- Dispatch eligibility respects review state.

### Task 6 — Market and weather intelligence

**Scope:**
- Call existing Open-Meteo and market-price services through approved adapters.
- Show source, observation date/time, fetch timestamp, units, freshness, and limitations.
- Show origin-weather scope accurately.
- Present stale/unavailable data as explicit states.
- Do not trigger repeated external requests on every Streamlit rerun.

**Tests:**
- Fresh, cached, stale, and unavailable weather.
- Fresh, usable, stale, and unavailable mandi prices.
- Source arrival date differs from fetch date.
- API timeout, rate limit, and authentication failures.
- No secret leakage.

**Acceptance:**
- Daily mandi observations are not labelled real-time.
- Price freshness uses source arrival date as accepted by M5.
- Original and normalized values/units are clearly distinguished.
- Stale/missing mandatory prices cannot be passed as valid optimizer inputs.

### Task 7 — Dispatch optimizer

**Scope:**
- Build optimizer inputs from validated persisted batch data and accepted upstream assessments.
- Call the existing deterministic optimizer.
- Display returned eligible rankings, costs, estimated marketable quantities, net returns, and blocked reasons.
- Show input provenance and timestamps.
- Persist recommendation snapshots through existing contracts.

**Tests:**
- Valid complete input.
- Missing/stale market price.
- Weather unavailable or incomplete.
- Pending/rejected vision review.
- Cold-hub gate blocked.
- Multiple dispatch candidates and deterministic ranking.
- Duplicate submit/rerun does not create duplicate recommendations.

**Acceptance:**
- UI performs no independent spoilage, cost, or ranking calculations.
- Engine remains the single source of dispatch economics.
- Blocked options explain the reason.
- Estimates are not presented as guaranteed prices or earnings.
- Snapshot includes the accepted provenance fields.

### Task 8 — Reports and history

**Scope:**
- Display batch, recommendation, and actual outcome records.
- Add supported filters.
- Distinguish model estimates, user-entered actuals, and source observations.
- Provide a dispatch summary/export only from verified data.

**Tests:**
- Batch with no recommendation.
- Recommendation with no actual outcome.
- Complete predicted/actual record.
- Export escaping and sensitive-field exclusion.
- Historical snapshot immutability.

**Acceptance:**
- Missing actual outcomes display as “not recorded,” not zero.
- Historical recommendations are not silently overwritten.
- Exports exclude secrets and unnecessary personal information.

### Task 9 — End-to-end UI regression and M6 acceptance review

**Scope:**
- Run all existing backend tests.
- Run all UI/service/page tests.
- Exercise the full mocked workflow from batch registration to recommendation and outcome.
- Review security, privacy, rerun behavior, and error states.
- Update README with actual milestone status and test evidence.

**Acceptance:**
- All required tests pass.
- No unresolved critical/high severity defects.
- All M6 acceptance criteria in the dashboard design and technical architecture are satisfied.
- User reviews and explicitly accepts M6.

**Exit gate:** Explicit M6 acceptance. M7 remains a separate milestone.

## 5. Per-task reporting template

After each task, report:

- Task number and name.
- Files added/changed.
- Backend interfaces used.
- Tests executed and exact results.
- External smoke tests run or still pending.
- Known limitations and risks.
- Git commit SHA and repository link.
- Recommendation: accept, revise, or stop.

Do not claim a task is complete based only on code generation. Require test evidence and review.

## 6. Progress tracker

| Task | Description | Status |
|---|---|---|
| 0 | M5 readiness review | Accepted by user after three live AGMARKNET 2.0 market checks; coverage limited to Tomato in Kolar, Bengaluru, and Hubballi |
| 1 | Backend contract inspection and app shell | Implemented in initial form; CI validation pending |
| 2 | Configuration, DB lifecycle, UI state | Not started |
| 3 | Overview page | Not started |
| 4 | Batch registration | Not started |
| 5 | Quality assessment | Not started |
| 6 | Market and weather | Not started |
| 7 | Dispatch optimizer | Not started |
| 8 | Reports and history | Not started |
| 9 | End-to-end UI regression and acceptance | Not started |

## 7. Current decision

This plan is stored as project documentation only. The current approved state remains:
- M1–M4 accepted.
- M5 implementation pending corrections and final review.
- M6 design and technical planning documented; implementation not started.
- M7 not started.

Do not change this status until the relevant work has been completed, reviewed, and explicitly accepted.
