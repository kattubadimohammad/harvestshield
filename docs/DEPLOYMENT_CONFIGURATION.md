# HarvestShield Deployment & Database Configuration

This document describes the environment variables, Streamlit Secrets, and database prerequisites for running HarvestShield locally (SQLite) and in production (Supabase PostgreSQL).

## 1. Environment & Database Variables

Set these in OS environment variables or `.streamlit/secrets.toml` / Streamlit Cloud Secrets (never commit secrets to Git):

| Variable | Required in Production | Purpose |
|---|---|---|
| `HARVESTSHIELD_ENV` | Yes (`production`) | Runtime mode (`development`, `demo`, `test`, or `production`). Production fails closed if PostgreSQL is missing or invalid. |
| `HARVESTSHIELD_DATABASE_URL` | Yes (PostgreSQL URI) | PostgreSQL connection string (`postgresql://...` with `sslmode=require`). For Supabase behind IPv4 hosts like Streamlit Cloud, use the **Session Pooler** on port `5432` (do not use Transaction Pooler port `6543` for migrations). |
| `HARVESTSHIELD_PUBLIC_DEMO` | Optional (`true` / `false`) | When `true`, unauthenticated visitors can open `Demo Walkthrough` (zero-API, zero-DB simulation) while keeping operational pages gated behind sign-in. |
| `GEMINI_API_KEY` | Optional (for live Vision) | Google Gemini API key for surface-only produce assessment (`gemini-3.8-flash` default). |
| `DATA_GOV_IN_API_KEY` | Optional (for live Mandi) | `data.gov.in` API key for AGMARKNET 2.0 daily modal prices (resource `9ef84268-d588-465a-a308-a864a43d0070`). |

## 2. Dual-Backend Support

- **Local Development / Demo (`development` / `demo`):** Uses SQLite automatically when `HARVESTSHIELD_DATABASE_URL` is unset, initializing all tables, migrations, and default crop profiles on startup.
- **Production (`production`):** Requires a valid PostgreSQL URI and never silently falls back to SQLite (`ProductionConfigError`).

## 3. PostgreSQL Migrations (`0001`–`0005`)

On `harvestshield/dec-10-wip` and `harvestshield/round2-completion`, `apply_postgres_migrations()` applies versioned migrations under `pg_advisory_xact_lock`:
1. `0001_initial_schema` — Core crops, markets, cold hubs, batches, weather, dispatch recommendations, and actual outcomes.
2. `0002_authentication_and_sessions` — Argon2id `users`, `user_sessions`, append-only `auth_events`, and `password_reset_tokens`.
3. `0003_rbac_authorization` — `organizations` and `organization_memberships` for 6-role RBAC.
4. `0004_organization_ownership` — Tenant `organization_id` ownership keys and uniqueness constraints.
5. `0005_operational_data_ownership` — Legacy ownership disposition and quarantine tables.

Before deploying `0002`–`0005` over an existing `0001` production database, follow `HARVESTSHIELD_PRODUCTION_CUTOVER_RUNBOOK.md` (backup, dry-run, legacy ownership classification, and initial `PLATFORM_ADMIN` bootstrap).
