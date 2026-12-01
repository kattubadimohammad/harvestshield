# M5 — AGMARKNET Market Price Correction Checklist

**Status:** Source corrections committed; automated test suite passing; live API smoke test and final acceptance pending  
**Milestone:** M5 — Market Price Integration  
**Scope:** Review and correct the existing M5 implementation only. This document does not authorize M6 implementation or mark M5 as accepted.

## Exit criteria

M5 can be submitted for acceptance only when all four correction areas below are implemented, covered by automated tests, and reviewed against the actual source code. A passing test suite alone does not prove live API availability. Record live smoke-test status separately.

---

## 1. Derive quote freshness from the source arrival date

### Required behavior
- Calculate market-price age from the source record's `arrival_date`, not from the local API retrieval time (`fetched_at`).
- Keep `fetched_at` as separate ingestion/provenance metadata. Fetching an old source record today must not make that quote fresh.
- Apply the agreed freshness bands using the source observation date:
  - Fresh: age up to and including 48 hours.
  - Usable: age greater than 48 hours and up to and including 7 days.
  - Stale: age greater than 7 days.
- Define and test date/time handling consistently. If the source provides a date without a time, document the chosen comparison convention and timezone; do not invent an observation time.
- Handle missing or invalid arrival dates conservatively. Such records must not be treated as fresh.

### Evidence required
- Code path showing freshness derives from `arrival_date`.
- `fetched_at` remains independently stored and does not reset quote age.
- Tests at the 48-hour and 7-day boundaries, immediately beyond each boundary, missing/invalid dates, and an old source record fetched just now.

### Acceptance check
A source record older than 7 days remains stale even when retrieved moments ago.

---

## 2. Prove end-to-end optimizer integration and provenance

### Required behavior
- Trace a normalized, validated market quote from the M5 service/repository into the actual dispatch optimizer input.
- Ensure the optimizer uses the validated market price in INR/kg for revenue and net-return calculations. Do not rely on a disconnected market-price demo or UI-only display.
- Reject or explicitly exclude missing and stale prices from eligible dispatch recommendations. Do not silently substitute a fabricated, default, or unrelated price.
- Preserve the source quote's provenance with the calculated recommendation/dispatch snapshot, including the available source identity, commodity/crop, market, source arrival date, original source price and unit, normalized INR/kg value, and fetch timestamp.
- If a quote is unusable, explain that limitation in the result rather than presenting a misleading ranked recommendation.

### Evidence required
- A traceable call path from market-price retrieval through optimizer calculation and persisted recommendation snapshot.
- Tests proving a valid quote changes the calculated revenue/net return as expected.
- Tests proving missing and stale quotes cannot produce a normal eligible recommendation.
- A persistence test proving the quote and source provenance used for the recommendation can be reconstructed from its snapshot.

### Acceptance check
The optimizer demonstrably uses the validated market quote, applies missing/stale-price rules, and persists the exact quote provenance used in the decision.

---

## 3. Preserve the original source price and unit

### Required behavior
- Preserve the source's original price value and original unit exactly as received (subject only to safe type/format normalization that does not change its numeric meaning).
- Store the normalized INR/kg value separately. For source prices expressed in INR/quintal, the conversion to INR/kg is division by 100.
- Do not reconstruct the original source value or unit from a rounded normalized INR/kg value.
- Update the relevant model, repository, database schema, and snapshot/provenance representation consistently.
- If the existing database schema needs new columns, implement a safe, repeatable migration that preserves existing records. Do not require users to delete their database.

### Evidence required
- Model/schema fields for original source value, original source unit, and normalized INR/kg value.
- Migration code and tests against a database created with the previous schema.
- Tests showing the original value/unit survive ingestion and retrieval without reverse-calculation from the normalized value.
- Tests confirming the INR/quintal to INR/kg conversion.

### Acceptance check
Both the original source representation and the normalized INR/kg value are independently available after persistence and retrieval, including for databases upgraded from the prior schema.

---

## 4. Correct re-ingestion and upsert behavior

### Required behavior
- Review the current uniqueness key and upsert logic. Re-ingesting the same source observation must update the existing record's current values and ingestion/provenance metadata rather than being silently ignored.
- Refresh `fetched_at` on successful re-ingestion while keeping source `arrival_date` unchanged unless the source observation itself changes.
- Preserve distinct records for different varieties and grades. The uniqueness strategy must not merge records that differ by variety or grade.
- Ensure updates do not create duplicate rows for the same logical source observation.
- Avoid `INSERT OR IGNORE` or equivalent behavior where it prevents required metadata/value refresh.

### Evidence required
- Documented logical uniqueness key, including the dimensions needed to distinguish commodity/crop, market, source arrival date, variety, and grade where provided.
- Tests for same-record re-ingestion, changed source values, refreshed fetch timestamp, and distinct variety/grade records.
- Tests for optional/missing variety or grade values so null handling does not cause accidental record merging or uncontrolled duplicates.

### Acceptance check
Repeated ingestion updates the same logical observation, refreshes ingestion metadata, and keeps distinct variety/grade observations separate.

---

## Required regression test matrix

- Freshness: exactly 48 hours, just over 48 hours, exactly 7 days, just over 7 days.
- Freshness: old `arrival_date` fetched just now; missing and malformed `arrival_date`.
- Optimizer: valid INR/kg quote affects calculations; missing quote is rejected or excluded; stale quote is rejected or excluded.
- Provenance: recommendation snapshot retains the exact source quote and metadata used.
- Storage: raw source price and unit are preserved separately from normalized INR/kg.
- Migration: existing database upgrades safely and migration can be run repeatedly without data loss.
- Re-ingestion: same logical record updates; `fetched_at` refreshes; distinct variety/grade records remain distinct.
- Regression: existing M1–M4 behavior and all M5 tests continue to pass.
- Security: API keys remain outside source control, logs, test fixtures, and user-facing error messages.

## Verification record

Complete this section with actual command output/results. Do not enter assumed or previously observed counts as current results.

| Check | Result | Evidence / notes |
|---|---|---|
| Focused M5 tests | Covered by passing full suite | GitHub Actions: `python -m pytest -q` |
| Complete M1–M5 test suite | **129 passed** | GitHub Actions run `46653647971`, commit `85b750c02ef7ca9f3126f7bf56f2c4830c2fc89f`: 129 passed in 1.66s. Earlier local run: 112 passed at older commit `5967934`; not current verification |
| Migration tests on prior schema | Passing | `test_m5_migration_preserves_legacy_rows_and_is_idempotent` |
| Optimizer integration and snapshot tests | Passing | Adapter tests, variety ambiguity regression test, and golden snapshot provenance assertion included in the 129-test suite |
| data.gov.in live smoke test | **Not run** | No API key was supplied for this verification; live endpoint remains unverified |
| Secret/configuration review | Review pending | Keep live credentials in environment configuration; final repository review remains required |

## M5 acceptance decision

- [x] All four source correction areas implemented and committed.
- [x] Required regression tests pass in GitHub Actions.
- [x] Complete automated test suite passes in GitHub Actions (129 tests). Local verification has not been repeated against the latest commit.
- [x] Live API smoke test is accurately marked not run because credentials were not supplied.
- [ ] Final code review completed.
- [ ] User explicitly accepts M5.

**Until every applicable item is reviewed and M5 is explicitly accepted, keep the repository status as “M5 source corrections committed; live API smoke test and final review pending.” M6 implementation remains blocked.**
