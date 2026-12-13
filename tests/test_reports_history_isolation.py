"""Phase 3E3C-D tests: Reports & History tenant isolation and fail-closed authorization."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from argon2 import PasswordHasher, Type
from streamlit.testing.v1 import AppTest

from authz_test_utils import create_test_admin_context, create_test_context
from harvestshield.auth import authenticate_user, create_user
from harvestshield.authz import (
    DEFAULT_PILOT_ORG_ID,
    AuthorizationContext,
    Role,
    assign_organization_role,
    resolve_authorization_context,
    revoke_organization_role,
)
from harvestshield.db.schema import initialize_database
from harvestshield.domain.crop_registry import CropRegistry
from harvestshield.ui.reports import load_organization_reports

_FAST_HASHER = PasswordHasher(time_cost=1, memory_cost=8192, parallelism=1, type=Type.ID)
_REPO_ROOT = Path(__file__).resolve().parents[1]


def _seed_two_org_reports_db(db_path: Path) -> tuple[str, str, AuthorizationContext, AuthorizationContext]:
    conn = initialize_database(db_path)
    try:
        CropRegistry.seed_defaults(conn)
        param_id = conn.execute(
            "SELECT param_id FROM crop_deterioration_parameters WHERE crop_id = 'tomato_firm_ripe' AND is_active = 1"
        ).fetchone()[0]

        with conn:
            conn.execute(
                "INSERT INTO organizations (org_id, slug, name, status) VALUES ('org-b', 'org-b', 'FPO B', 'active')"
            )
            conn.execute(
                """
                INSERT INTO market_locations (
                    market_id, market_name, agmarknet_market_name, district, state,
                    latitude, longitude, default_commission_pct, default_cess_pct, is_verified
                ) VALUES ('mkt_shared', 'Kolar APMC', 'Kolar', 'Kolar', 'Karnataka', 13.13, 78.13, 0.0, 0.0, 1)
                """
            )

        admin_ctx = create_test_admin_context(conn)
        ctx_a = create_test_context(conn, username="viewer_a", role=Role.VIEWER)

        user_b = create_user(
            conn,
            actor=admin_ctx,
            username="viewer_b",
            display_name="Viewer B",
            password="ViewerBPassword#2026",
            hasher=_FAST_HASHER,
        )
        assign_organization_role(
            conn,
            actor=admin_ctx,
            target_user_id=user_b.user_id,
            organization_id="org-b",
            role=Role.VIEWER,
        )
        sess_a = authenticate_user(
            conn, username="viewer_a", password="AuthorizationTestUser#2026", hasher=_FAST_HASHER
        ).raw_token
        sess_b_obj = authenticate_user(
            conn, username="viewer_b", password="ViewerBPassword#2026", hasher=_FAST_HASHER
        )
        ctx_b = resolve_authorization_context(conn, sess_b_obj.session, organization_id="org-b")
        assert sess_a is not None and sess_b_obj.raw_token is not None and ctx_b is not None

        payload = {
            "assessment": {
                "human_review_required": False,
                "crop_match_status": "matched",
                "raw_assessment": {"defect_severity": "none"},
            },
            "q_eff_proposal": {"auto_apply_blocked": False, "proposed_q_eff": 0.92},
        }
        with conn:
            for org_id, batch_id, label, run_id, notes in (
                (DEFAULT_PILOT_ORG_ID, "batch-org-a", "Org A Tomato Lot", "run-org-a", "Org A Outcome Note"),
                ("org-b", "batch-org-b", "Org B Secret Lot", "run-org-b", "Org B Secret Note"),
            ):
                conn.execute(
                    """
                    INSERT INTO harvest_batches (
                        batch_id, organization_id, crop_id, batch_label, harvest_timestamp, initial_weight_kg,
                        origin_label, origin_lat, origin_lon, ai_assessment_id,
                        ai_quality_factor, ai_confidence, ai_defect_severity, ai_assessment_json,
                        human_review_status, effective_quality_factor
                    ) VALUES (?, ?, 'tomato_firm_ripe', ?, '2026-12-10T08:00:00Z', 100.0,
                              'Kolar', 13.13, 78.13, ?, 0.92, 0.90, 'none', ?, 'accepted_unmodified', 0.92)
                    """,
                    (batch_id, org_id, label, f"assess-{batch_id}", json.dumps(payload)),
                )
                conn.execute(
                    """
                    INSERT INTO dispatch_recommendations (
                        organization_id, run_id, batch_id, crop_param_id, strategy_type, target_market_id,
                        hold_hours, est_transit_hours, transit_time_source, est_road_distance_km,
                        f_mass, cumulative_d, f_cull, arrival_condition_tier,
                        price_basis_type, observed_base_price_inr_per_kg, price_multiplier_applied,
                        effective_price_inr_per_kg, est_marketable_qty_kg, est_spoilage_loss_kg,
                        gross_revenue_inr, pack_cost_inr, precool_cost_inr, labor_cost_inr,
                        transport_cost_inr, cold_storage_cost_inr, mandi_fees_inr, net_return_inr,
                        rank_order, is_feasible, calibration_status, price_multiplier_status,
                        q10_interval_status, q10_low_temp_mode, q10_high_temp_mode,
                        engine_version, input_snapshot_json
                    ) VALUES (
                        ?, ?, ?, ?, 'direct_dispatch', 'mkt_shared',
                        0.0, 2.0, 'speed_estimate', 50.0,
                        0.98, 0.05, 0.99, 'Tier 1 (High)',
                        'observed_agmarknet', 25.0, 1.0,
                        25.0, 97.0, 3.0,
                        2425.0, 100.0, 0.0, 50.0,
                        300.0, 0.0, 0.0, 1975.0,
                        1, 1, 'uncalibrated_illustrative_default', 'uncalibrated_assumption',
                        'within_interval', 'extrapolate_with_warning', 'extrapolate_with_warning',
                        'v1', '{}'
                    )
                    """,
                    (org_id, run_id, batch_id, param_id),
                )
                conn.execute(
                    """
                    INSERT INTO actual_batch_outcomes (
                        organization_id, batch_id, actual_market_id,
                        actual_sold_weight_kg, actual_spoilage_kg,
                        actual_sale_price_inr_per_kg, actual_total_costs_inr,
                        actual_net_return_inr, farmer_notes
                    ) VALUES (?, ?, 'mkt_shared', 95.0, 5.0, 26.0, 450.0, 2020.0, ?)
                    """,
                    (org_id, batch_id, notes),
                )
        return sess_a, sess_b_obj.raw_token, ctx_a, ctx_b
    finally:
        conn.close()


def test_load_organization_reports_isolates_batches_recommendations_and_outcomes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "reports_iso.db"
    tok_a, _tok_b, ctx_a, ctx_b = _seed_two_org_reports_db(db_path)

    conn = initialize_database(db_path)
    try:
        snap_a = load_organization_reports(conn, actor=ctx_a)
        assert [b["Batch ID"] for b in snap_a.batches] == ["batch-org-a"]
        assert [r["Run ID"] for r in snap_a.recommendations] == ["run-org-a"]
        assert [o["Notes"] for o in snap_a.outcomes] == ["Org A Outcome Note"]

        snap_b = load_organization_reports(conn, actor=ctx_b)
        assert [b["Batch ID"] for b in snap_b.batches] == ["batch-org-b"]
        assert [r["Run ID"] for r in snap_b.recommendations] == ["run-org-b"]
        assert [o["Notes"] for o in snap_b.outcomes] == ["Org B Secret Note"]
    finally:
        conn.close()

    # AppTest on pages/6_Reports_History.py: Org A sees only Org A records and CSV exports exclude Org B.
    monkeypatch.setenv("HARVESTSHIELD_DB_PATH", str(db_path))
    monkeypatch.delenv("HARVESTSHIELD_DATABASE_URL", raising=False)
    app = AppTest.from_file(str(_REPO_ROOT / "pages" / "6_Reports_History.py"), default_timeout=60)
    app.session_state["auth_session_token"] = tok_a
    app.run(timeout=60)

    assert not app.exception
    assert len(app.dataframe) == 3
    batch_df, rec_df, outcome_df = (df.value for df in app.dataframe)
    assert batch_df["Batch ID"].tolist() == ["batch-org-a"]
    assert rec_df["Run ID"].tolist() == ["run-org-a"]
    assert outcome_df["Notes"].tolist() == ["Org A Outcome Note"]

    for csv_text in (
        batch_df.to_csv(index=False),
        rec_df.to_csv(index=False),
        outcome_df.to_csv(index=False),
    ):
        assert "Org B" not in csv_text
        assert "batch-org-b" not in csv_text
        assert "run-org-b" not in csv_text


def test_mixed_organization_joins_do_not_expose_foreign_records(tmp_path: Path) -> None:
    db_path = tmp_path / "mixed_joins.db"
    _tok_a, _tok_b, ctx_a, _ctx_b = _seed_two_org_reports_db(db_path)

    # Simulate corrupted/mixed-org rows with foreign_keys=OFF to verify SQL JOIN predicates reject them.
    raw = sqlite3.connect(db_path)
    try:
        raw.execute("PRAGMA foreign_keys = OFF;")
        param_id = raw.execute(
            "SELECT param_id FROM crop_deterioration_parameters WHERE crop_id = 'tomato_firm_ripe' AND is_active = 1"
        ).fetchone()[0]
        raw.execute(
            """
            INSERT INTO dispatch_recommendations (
                organization_id, run_id, batch_id, crop_param_id, strategy_type, target_market_id,
                hold_hours, est_transit_hours, transit_time_source, est_road_distance_km,
                f_mass, cumulative_d, f_cull, arrival_condition_tier,
                price_basis_type, observed_base_price_inr_per_kg, price_multiplier_applied,
                effective_price_inr_per_kg, est_marketable_qty_kg, est_spoilage_loss_kg,
                gross_revenue_inr, pack_cost_inr, precool_cost_inr, labor_cost_inr,
                transport_cost_inr, cold_storage_cost_inr, mandi_fees_inr, net_return_inr,
                rank_order, is_feasible, calibration_status, price_multiplier_status,
                q10_interval_status, q10_low_temp_mode, q10_high_temp_mode,
                engine_version, input_snapshot_json
            ) VALUES (
                ?, 'mixed-run-leak', 'batch-org-b', ?, 'direct_dispatch', 'mkt_shared',
                0.0, 2.0, 'speed_estimate', 50.0,
                0.98, 0.05, 0.99, 'Tier 1 (High)',
                'observed_agmarknet', 25.0, 1.0,
                25.0, 97.0, 3.0,
                2425.0, 100.0, 0.0, 50.0,
                300.0, 0.0, 0.0, 1975.0,
                2, 1, 'uncalibrated_illustrative_default', 'uncalibrated_assumption',
                'within_interval', 'extrapolate_with_warning', 'extrapolate_with_warning',
                'v1', '{}'
            )
            """,
            (DEFAULT_PILOT_ORG_ID, param_id),
        )
        raw.execute(
            """
            INSERT INTO actual_batch_outcomes (
                organization_id, batch_id, actual_market_id,
                actual_sold_weight_kg, actual_spoilage_kg,
                actual_sale_price_inr_per_kg, actual_total_costs_inr,
                actual_net_return_inr, farmer_notes
            ) VALUES (?, 'batch-org-b', 'mkt_shared', 90.0, 10.0, 20.0, 400.0, 1400.0, 'Mixed Outcome Leak')
            """,
            (DEFAULT_PILOT_ORG_ID,),
        )
        raw.commit()
    finally:
        raw.close()

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        snap = load_organization_reports(conn, actor=ctx_a)
        assert [r["Run ID"] for r in snap.recommendations] == ["run-org-a"]
        assert [o["Notes"] for o in snap.outcomes] == ["Org A Outcome Note"]
    finally:
        conn.close()


def test_reports_deny_missing_platform_admin_revoked_and_suspended_org(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "reports_deny.db"
    tok_a, _tok_b, ctx_a, _ctx_b = _seed_two_org_reports_db(db_path)

    conn = initialize_database(db_path)
    try:
        admin_ctx = create_test_admin_context(conn)
        # 1. Missing actor / missing organization_id denied.
        with pytest.raises(PermissionError):
            load_organization_reports(conn, actor=None)
        no_org_ctx = AuthorizationContext(
            user_id=ctx_a.user_id,
            username=ctx_a.username,
            session_id=ctx_a.session_id,
            is_platform_admin=False,
            organization_id=None,
            organization_status=None,
            role=Role.VIEWER,
        )
        with pytest.raises(PermissionError):
            load_organization_reports(conn, actor=no_org_ctx)

        # 2. PLATFORM_ADMIN denied organization-scoped reports.
        with pytest.raises(PermissionError, match="active organization membership"):
            load_organization_reports(conn, actor=admin_ctx)

        # 3. Revoked membership denied.
        assert revoke_organization_role(
            conn,
            actor=admin_ctx,
            target_user_id=ctx_a.user_id,
            organization_id=DEFAULT_PILOT_ORG_ID,
        )
        with pytest.raises(PermissionError):
            load_organization_reports(conn, actor=ctx_a)

        # 4. Suspended organization denied.
        assign_organization_role(
            conn,
            actor=admin_ctx,
            target_user_id=ctx_a.user_id,
            organization_id=DEFAULT_PILOT_ORG_ID,
            role=Role.VIEWER,
        )
        with conn:
            conn.execute(
                "UPDATE organizations SET status = 'suspended' WHERE org_id = ?",
                (DEFAULT_PILOT_ORG_ID,),
            )
        with pytest.raises(PermissionError):
            load_organization_reports(conn, actor=ctx_a)
    finally:
        conn.close()

    # UI also denies suspended org without displaying data.
    monkeypatch.setenv("HARVESTSHIELD_DB_PATH", str(db_path))
    monkeypatch.delenv("HARVESTSHIELD_DATABASE_URL", raising=False)
    app = AppTest.from_file(str(_REPO_ROOT / "pages" / "6_Reports_History.py"), default_timeout=60)
    app.session_state["auth_session_token"] = tok_a
    app.run(timeout=60)
    assert not app.exception
    assert not app.dataframe
    assert not app.download_button
    assert app.warning or app.error


def test_reports_vision_audit_handles_unauthorized_or_stale_batch_and_postgres_sql(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "reports_audit.db"
    tok_a, _tok_b, ctx_a, _ctx_b = _seed_two_org_reports_db(db_path)

    # 1. Verify PostgreSQL %s SQL generation path via a fake postgresql connection.
    seen_sql: list[str] = []

    class _FakePgResult:
        def fetchall(self):
            return []

        def fetchone(self):
            return None

    class _FakePgConn:
        backend = "postgresql"

        def execute(self, sql: str, params=()):
            seen_sql.append(sql)
            return _FakePgResult()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(
        "harvestshield.ui.reports.require_organization_scope",
        lambda actor, perm, conn=None: ctx_a,
    )
    snap_pg = load_organization_reports(_FakePgConn(), actor=ctx_a)
    assert snap_pg.batches == [] and snap_pg.recommendations == [] and snap_pg.outcomes == []
    assert len(seen_sql) == 3
    assert all("%s" in sql and "?" not in sql for sql in seen_sql)

    # 2. Verify UI handles KeyError/PermissionError from get_batch_vision_audit gracefully.
    monkeypatch.setenv("HARVESTSHIELD_DB_PATH", str(db_path))
    monkeypatch.delenv("HARVESTSHIELD_DATABASE_URL", raising=False)

    def _raise_stale(*args, **kwargs):
        raise KeyError("Batch not found in the active organization")

    monkeypatch.setattr("harvestshield.integrations.vision.repository.get_batch_vision_audit", _raise_stale)
    app = AppTest.from_file(str(_REPO_ROOT / "pages" / "6_Reports_History.py"), default_timeout=60)
    app.session_state["auth_session_token"] = tok_a
    app.run(timeout=60)
    assert not app.exception
    assert any("not found in the active organization" in e.value for e in app.error)
