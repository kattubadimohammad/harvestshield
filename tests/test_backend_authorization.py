"""Backend authorization guards must run before external calls and mutations."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import Mock

import pytest

from authz_test_utils import create_test_context
from harvestshield.auth import create_user, deactivate_user
from harvestshield.authz import (
    DEFAULT_PILOT_ORG_ID,
    Permission,
    Role,
    assign_organization_role,
    revoke_organization_role,
)
from harvestshield.engine.optimizer import run_dispatch_optimization, save_recommendation_run
from harvestshield.integrations.market_prices.repository import MandiPriceRepository
from harvestshield.integrations.market_prices.service import MandiPriceService
from harvestshield.integrations.weather.repository import get_weather_for_origin


def test_dispatch_and_persistence_deny_viewer_before_work_or_write(seeded_conn):
    viewer = create_test_context(seeded_conn, username="dispatch_viewer", role=Role.VIEWER)

    with pytest.raises(PermissionError, match="dispatch_run"):
        run_dispatch_optimization(
            actor=viewer,
            conn=seeded_conn,
            batch=None,
            profile=None,
            params=None,
            crop_param_id=0,
            candidates=[],
            cost_config=None,
            price_adj=None,
        )
    with pytest.raises(PermissionError, match="dispatch_run"):
        save_recommendation_run(seeded_conn, None, actor=viewer)

    assert seeded_conn.execute(
        "SELECT COUNT(*) FROM dispatch_recommendations"
    ).fetchone()[0] == 0
    assert seeded_conn.execute(
        "SELECT COUNT(*) FROM auth_events WHERE event_type = 'authorization_denied'"
    ).fetchone()[0] == 2


def test_market_and_weather_deny_before_external_calls_or_writes(seeded_conn):
    viewer = create_test_context(seeded_conn, username="data_viewer", role=Role.VIEWER)
    market_client = Mock()
    market_service = MandiPriceService(
        seeded_conn,
        actor=viewer,
        agmarknet_v2_client=market_client,
    )

    with pytest.raises(PermissionError, match="market_weather_fetch"):
        market_service.fetch_and_store_agmarknet_v2_prices(
            crop_id="tomato_firm_ripe",
            market_id="missing-market",
        )
    market_client.fetch_last_week_prices.assert_not_called()

    weather_client = Mock()
    with pytest.raises(PermissionError, match="market_weather_fetch"):
        get_weather_for_origin(
            conn=seeded_conn,
            client=weather_client,
            actor=viewer,
            latitude=13.1,
            longitude=78.1,
            now_utc=datetime.now(timezone.utc),
        )
    weather_client.fetch_hourly_forecast.assert_not_called()
    assert seeded_conn.execute("SELECT COUNT(*) FROM mandi_prices").fetchone()[0] == 0
    assert seeded_conn.execute(
        "SELECT COUNT(*) FROM weather_observations"
    ).fetchone()[0] == 0


def test_market_price_repository_denies_direct_writes_without_permission(seeded_conn):
    repository = MandiPriceRepository(seeded_conn)

    with pytest.raises(PermissionError, match="market_weather_fetch"):
        repository.upsert(Mock())
    with pytest.raises(PermissionError, match="market_weather_fetch"):
        repository.upsert_many([])

    assert seeded_conn.execute("SELECT COUNT(*) FROM mandi_prices").fetchone()[0] == 0


def test_user_management_denies_viewer_without_mutation(seeded_conn):
    viewer = create_test_context(seeded_conn, username="user_viewer", role=Role.VIEWER)
    operator = create_test_context(seeded_conn, username="user_operator", role=Role.OPERATOR)
    org_admin = create_test_context(seeded_conn, username="user_admin", role=Role.ORG_ADMIN)
    existing_users = seeded_conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]

    with pytest.raises(PermissionError, match="user_manage"):
        create_user(
            seeded_conn,
            actor=viewer,
            username="unauthorized_new_user",
            display_name="Unauthorized",
            password="NewUserPassword#2026",
        )
    with pytest.raises(PermissionError, match="user_manage"):
        assign_organization_role(
            seeded_conn,
            actor=viewer,
            target_user_id=operator.user_id,
            organization_id=DEFAULT_PILOT_ORG_ID,
            role=Role.HUMAN_REVIEWER,
        )
    with pytest.raises(PermissionError, match="user_deactivate"):
        deactivate_user(seeded_conn, operator.user_id, actor=viewer)
    with pytest.raises(PermissionError, match="bootstrap"):
        create_user(
            seeded_conn,
            actor=org_admin,
            username="unauthorized_platform_admin",
            display_name="Unauthorized Platform Admin",
            password="NewAdminPassword#2026",
            is_admin=True,
        )

    assert seeded_conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == existing_users
    assert seeded_conn.execute(
        "SELECT COUNT(*) FROM auth_events WHERE event_type = 'authorization_denied'"
    ).fetchone()[0] == 4


def test_stale_authorization_context_denied_after_revocation_or_org_suspension(seeded_conn):
    from harvestshield.authz import require_permission

    admin = create_test_context(
        seeded_conn, username="membership_admin", role=Role.ORG_ADMIN
    )
    operator = create_test_context(
        seeded_conn, username="revoked_operator", role=Role.OPERATOR
    )
    assert revoke_organization_role(
        seeded_conn,
        actor=admin,
        target_user_id=operator.user_id,
        organization_id=DEFAULT_PILOT_ORG_ID,
    )

    with pytest.raises(PermissionError, match="batch_register"):
        require_permission(operator, Permission.BATCH_REGISTER, conn=seeded_conn)

    active_operator = create_test_context(
        seeded_conn, username="suspended_operator", role=Role.OPERATOR
    )
    with seeded_conn:
        seeded_conn.execute(
            "UPDATE organizations SET status = 'suspended' WHERE org_id = ?",
            (DEFAULT_PILOT_ORG_ID,),
        )
    with pytest.raises(PermissionError, match="batch_register"):
        require_permission(
            active_operator,
            Permission.BATCH_REGISTER,
            conn=seeded_conn,
        )


def test_dispatch_tenant_isolation_blocks_cross_org_optimize_and_save(seeded_conn):
    from harvestshield.domain.crop_registry import CropRegistry
    from harvestshield.engine.models import (
        BatchInput,
        CostConfigInput,
        DispatchCandidateInput,
        DispatchRunResult,
        MarketQuoteInput,
        PriceAdjustmentConfig,
        WeatherSegment,
    )

    with seeded_conn:
        seeded_conn.execute(
            "INSERT INTO organizations (org_id, slug, name, status) VALUES ('org-b', 'org-b', 'FPO B', 'active')"
        )
        seeded_conn.execute(
            """
            INSERT INTO market_locations (
                market_id, market_name, agmarknet_market_name, district, state,
                latitude, longitude, default_commission_pct, default_cess_pct, is_verified
            ) VALUES ('mkt_iso', 'Kolar APMC', 'Kolar', 'Kolar', 'Karnataka', 13.13, 78.13, 0.0, 0.0, 1)
            """
        )
        seeded_conn.execute(
            """
            INSERT INTO harvest_batches (
                batch_id, organization_id, crop_id, batch_label, harvest_timestamp, initial_weight_kg,
                origin_label, origin_lat, origin_lon, effective_quality_factor
            ) VALUES ('batch-org-b', 'org-b', 'onion_cured_dry', 'Org B Lot', '2026-12-10T06:00:00Z', 500.0,
                      'Kolar', 13.1367, 78.1292, 0.90)
            """
        )

    from authz_test_utils import create_test_admin_context
    from harvestshield.auth import authenticate_user
    from harvestshield.authz import resolve_authorization_context
    from argon2 import PasswordHasher, Type

    fast_hasher = PasswordHasher(time_cost=1, memory_cost=8192, parallelism=1, type=Type.ID)
    admin_ctx = create_test_admin_context(seeded_conn)
    actor_a = create_test_context(seeded_conn, username="op_org_a", role=Role.OPERATOR)
    user_b = create_user(
        seeded_conn,
        actor=admin_ctx,
        username="op_org_b",
        display_name="Op Org B",
        password="OrgBPassword#2026",
        hasher=fast_hasher,
    )
    assign_organization_role(
        seeded_conn,
        actor=admin_ctx,
        target_user_id=user_b.user_id,
        organization_id="org-b",
        role=Role.OPERATOR,
    )
    sess_b = authenticate_user(
        seeded_conn, username="op_org_b", password="OrgBPassword#2026", hasher=fast_hasher
    ).session
    actor_b = resolve_authorization_context(seeded_conn, sess_b, organization_id="org-b")
    assert actor_b is not None and actor_b.organization_id == "org-b"
    entry = CropRegistry.get_active_entry(seeded_conn, "onion_cured_dry")
    batch_b = BatchInput(
        batch_id="batch-org-b",
        crop_id="onion_cured_dry",
        initial_weight_kg=500.0,
        origin_lat=13.1367,
        origin_lon=78.1292,
        effective_quality_factor=0.90,
        defect_severity="none",
    )
    cost_cfg = CostConfigInput(
        pack_cost_per_kg=1.0,
        precool_cost_per_kg=0.5,
        loading_cost_per_kg=0.25,
        unloading_cost_per_kg=0.25,
        hub_transfer_cost_per_kg=0.3,
        transport_base_inr=500.0,
        transport_rate_per_km=18.0,
    )
    candidates = [
        DispatchCandidateInput(
            strategy_type="direct_dispatch",
            market=MarketQuoteInput(
                market_id="mkt_iso",
                market_name="Kolar APMC",
                latitude=13.13,
                longitude=78.13,
                modal_price_inr_per_kg=25.0,
                base_price_source="observed_agmarknet",
                price_observed_at="2026-12-10",
                commission_pct=0.0,
                cess_pct=0.0,
            ),
            ambient_segments=[WeatherSegment(duration_hours=2.0, air_temp_c=26.0, relative_humidity_pct=60.0)],
        )
    ]
    price_adj = PriceAdjustmentConfig(tier2_multiplier=0.90, tier3_multiplier=0.70, is_calibrated=False)
    eval_time = datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc)

    # 1. Org A actor cannot optimize Org B's batch when conn is supplied.
    with pytest.raises(KeyError, match="active organization"):
        run_dispatch_optimization(
            actor=actor_a,
            conn=seeded_conn,
            batch=batch_b,
            profile=entry.profile,
            params=entry.parameters,
            crop_param_id=entry.param_id,
            candidates=candidates,
            cost_config=cost_cfg,
            price_adj=price_adj,
            evaluation_time=eval_time,
        )

    # 2. Org B actor can optimize Org B's batch.
    result_b = run_dispatch_optimization(
        actor=actor_b,
        conn=seeded_conn,
        batch=batch_b,
        profile=entry.profile,
        params=entry.parameters,
        crop_param_id=entry.param_id,
        candidates=candidates,
        cost_config=cost_cfg,
        price_adj=price_adj,
        evaluation_time=eval_time,
    )
    assert len(result_b.ranked_feasible_options) == 1

    # 3. Org A actor cannot save recommendations for Org B's batch (non-empty or empty options).
    with pytest.raises(KeyError, match="active organization"):
        save_recommendation_run(seeded_conn, result_b, actor=actor_a)

    empty_result_b = DispatchRunResult(
        run_id="empty-cross-org-run",
        batch_id="batch-org-b",
        crop_id="onion_cured_dry",
        crop_param_id=entry.param_id,
        evaluated_at=eval_time.isoformat(),
        engine_version=result_b.engine_version,
        ranked_feasible_options=[],
        blocked_options=[],
        input_snapshot_json="{}",
    )
    with pytest.raises(KeyError, match="active organization"):
        save_recommendation_run(seeded_conn, empty_result_b, actor=actor_a)

    assert seeded_conn.execute("SELECT COUNT(*) FROM dispatch_recommendations").fetchone()[0] == 0

    # 4. Org B actor can save for Org B's batch and organization_id matches.
    saved_ids = save_recommendation_run(seeded_conn, result_b, actor=actor_b)
    assert len(saved_ids) == 1
    saved_row = seeded_conn.execute(
        "SELECT organization_id, batch_id FROM dispatch_recommendations WHERE rec_id = ?",
        (saved_ids[0],),
    ).fetchone()
    assert saved_row["organization_id"] == "org-b"
    assert saved_row["batch_id"] == "batch-org-b"


def test_dispatch_denies_platform_admin_and_suspended_org(seeded_conn):
    from harvestshield.authz import AuthorizationContext
    from harvestshield.domain.crop_registry import CropRegistry
    from harvestshield.engine.models import (
        BatchInput,
        CostConfigInput,
        DispatchCandidateInput,
        DispatchRunResult,
        MarketQuoteInput,
        PriceAdjustmentConfig,
        WeatherSegment,
    )

    with seeded_conn:
        seeded_conn.execute(
            """
            INSERT INTO harvest_batches (
                batch_id, organization_id, crop_id, batch_label, harvest_timestamp, initial_weight_kg,
                origin_label, origin_lat, origin_lon, effective_quality_factor
            ) VALUES ('batch-org-a', ?, 'onion_cured_dry', 'Org A Lot', '2026-12-10T06:00:00Z', 500.0,
                      'Kolar', 13.1367, 78.1292, 0.90)
            """,
            (DEFAULT_PILOT_ORG_ID,),
        )

    from authz_test_utils import create_test_admin_context

    padmin = create_test_admin_context(seeded_conn)
    op_a = create_test_context(seeded_conn, username="op_disp_a", role=Role.OPERATOR)
    entry = CropRegistry.get_active_entry(seeded_conn, "onion_cured_dry")
    batch_a = BatchInput(
        batch_id="batch-org-a",
        crop_id="onion_cured_dry",
        initial_weight_kg=500.0,
        origin_lat=13.1367,
        origin_lon=78.1292,
        effective_quality_factor=0.90,
        defect_severity="none",
    )
    cost_cfg = CostConfigInput(
        pack_cost_per_kg=1.0,
        precool_cost_per_kg=0.5,
        loading_cost_per_kg=0.25,
        unloading_cost_per_kg=0.25,
        hub_transfer_cost_per_kg=0.3,
        transport_base_inr=500.0,
        transport_rate_per_km=18.0,
    )
    candidates = [
        DispatchCandidateInput(
            strategy_type="direct_dispatch",
            market=MarketQuoteInput(
                market_id="mkt_iso",
                market_name="Kolar APMC",
                latitude=13.13,
                longitude=78.13,
                modal_price_inr_per_kg=25.0,
                base_price_source="observed_agmarknet",
                price_observed_at="2026-12-10",
                commission_pct=0.0,
                cess_pct=0.0,
            ),
            ambient_segments=[WeatherSegment(duration_hours=2.0, air_temp_c=26.0, relative_humidity_pct=60.0)],
        )
    ]
    price_adj = PriceAdjustmentConfig(tier2_multiplier=0.90, tier3_multiplier=0.70, is_calibrated=False)
    eval_time = datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc)
    dummy_result = DispatchRunResult(
        run_id="denied-run",
        batch_id="batch-org-a",
        crop_id="onion_cured_dry",
        crop_param_id=entry.param_id,
        evaluated_at=eval_time.isoformat(),
        engine_version="v1",
        ranked_feasible_options=[],
        blocked_options=[],
        input_snapshot_json="{}",
    )

    # Platform Admin denied (both with conn and without conn).
    with pytest.raises(PermissionError):
        run_dispatch_optimization(
            actor=padmin,
            conn=None,
            batch=batch_a,
            profile=entry.profile,
            params=entry.parameters,
            crop_param_id=entry.param_id,
            candidates=candidates,
            cost_config=cost_cfg,
            price_adj=price_adj,
            evaluation_time=eval_time,
        )
    with pytest.raises(PermissionError):
        save_recommendation_run(seeded_conn, dummy_result, actor=padmin)

    # Suspended organization denied (both stale context and DB-revalidated).
    suspended_ctx = AuthorizationContext(
        user_id=op_a.user_id,
        username=op_a.username,
        session_id=op_a.session_id,
        is_platform_admin=False,
        organization_id=DEFAULT_PILOT_ORG_ID,
        organization_status="suspended",
        role=Role.OPERATOR,
    )
    with pytest.raises(PermissionError):
        run_dispatch_optimization(
            actor=suspended_ctx,
            conn=None,
            batch=batch_a,
            profile=entry.profile,
            params=entry.parameters,
            crop_param_id=entry.param_id,
            candidates=candidates,
            cost_config=cost_cfg,
            price_adj=price_adj,
            evaluation_time=eval_time,
        )
    with seeded_conn:
        seeded_conn.execute(
            "UPDATE organizations SET status = 'suspended' WHERE org_id = ?",
            (DEFAULT_PILOT_ORG_ID,),
        )
    with pytest.raises(PermissionError, match="dispatch_run"):
        run_dispatch_optimization(
            actor=op_a,
            conn=seeded_conn,
            batch=batch_a,
            profile=entry.profile,
            params=entry.parameters,
            crop_param_id=entry.param_id,
            candidates=candidates,
            cost_config=cost_cfg,
            price_adj=price_adj,
            evaluation_time=eval_time,
        )
    with pytest.raises(PermissionError, match="dispatch_run"):
        save_recommendation_run(seeded_conn, dummy_result, actor=op_a)

    assert seeded_conn.execute("SELECT COUNT(*) FROM dispatch_recommendations").fetchone()[0] == 0


def test_register_batch_and_pending_vision_enforce_organization_scope(seeded_conn):
    from authz_test_utils import create_test_admin_context
    from harvestshield.ui.batches import register_batch
    from harvestshield.ui.vision import list_batches_pending_vision

    admin_ctx = create_test_admin_context(seeded_conn)
    op_ctx = create_test_context(seeded_conn, username="scope_op", role=Role.OPERATOR)

    # 1. PLATFORM_ADMIN is denied by require_organization_scope.
    with pytest.raises(PermissionError):
        register_batch(
            seeded_conn,
            actor=admin_ctx,
            crop_id="onion_cured_dry",
            batch_label="Blocked Admin Lot",
            harvest_timestamp="2026-12-10T08:00:00+05:30",
            initial_weight_kg=100.0,
            origin_label="Kolar",
            origin_lat=13.13,
            origin_lon=78.13,
        )
    with pytest.raises(PermissionError):
        list_batches_pending_vision(seeded_conn, actor=admin_ctx)

    # 2. Suspended organization is denied by require_organization_scope.
    with seeded_conn:
        seeded_conn.execute(
            "UPDATE organizations SET status = 'suspended' WHERE org_id = ?",
            (DEFAULT_PILOT_ORG_ID,),
        )
    try:
        with pytest.raises(PermissionError):
            register_batch(
                seeded_conn,
                actor=op_ctx,
                crop_id="onion_cured_dry",
                batch_label="Blocked Suspended Lot",
                harvest_timestamp="2026-12-10T08:00:00+05:30",
                initial_weight_kg=100.0,
                origin_label="Kolar",
                origin_lat=13.13,
                origin_lon=78.13,
            )
        with pytest.raises(PermissionError):
            list_batches_pending_vision(seeded_conn, actor=op_ctx)
    finally:
        with seeded_conn:
            seeded_conn.execute(
                "UPDATE organizations SET status = 'active' WHERE org_id = ?",
                (DEFAULT_PILOT_ORG_ID,),
            )

    # 3. Legitimate operator succeeds.
    batch_id = register_batch(
        seeded_conn,
        actor=op_ctx,
        crop_id="onion_cured_dry",
        batch_label="Valid Lot",
        harvest_timestamp="2026-12-10T08:00:00+05:30",
        initial_weight_kg=100.0,
        origin_label="Kolar",
        origin_lat=13.13,
        origin_lon=78.13,
    )
    pending = list_batches_pending_vision(seeded_conn, actor=op_ctx)
    assert [row["batch_id"] for row in pending] == [batch_id]


def test_overview_page_handles_permission_and_database_errors_safely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, auth_token_factory
):
    from pathlib import Path as _Path
    from streamlit.testing.v1 import AppTest
    from harvestshield.db.schema import initialize_database
    from harvestshield.ui.auth_gate import SESSION_TOKEN_STATE_KEY

    db_path = tmp_path / "overview_err.db"
    conn = initialize_database(db_path)
    conn.close()
    monkeypatch.setenv("HARVESTSHIELD_DB_PATH", str(db_path))
    monkeypatch.delenv("HARVESTSHIELD_DATABASE_URL", raising=False)
    token = auth_token_factory(db_path, username="overview_viewer", role=Role.VIEWER)
    overview_path = str(_Path(__file__).resolve().parents[1] / "pages" / "1_Overview.py")

    # 1. Database error shows redacted warning with exception class name only.
    def _raise_db_err(*args, **kwargs):
        raise RuntimeError("secret postgresql://user:pass@host/db leaked")

    monkeypatch.setattr("harvestshield.ui.batches.list_batches", _raise_db_err)
    app_err = AppTest.from_file(overview_path, default_timeout=60)
    app_err.session_state[SESSION_TOKEN_STATE_KEY] = token
    app_err.run(timeout=60)
    assert not app_err.exception
    assert any("RuntimeError" in w.value for w in app_err.warning)
    assert not any("postgresql://" in w.value for w in app_err.warning)

    # 2. PermissionError stops with st.error rather than showing silent 0 metrics.
    def _raise_perm(*args, **kwargs):
        raise PermissionError("Authorization denied: active organization membership is required.")

    monkeypatch.setattr("harvestshield.ui.batches.list_batches", _raise_perm)
    app_perm = AppTest.from_file(overview_path, default_timeout=60)
    app_perm.session_state[SESSION_TOKEN_STATE_KEY] = token
    app_perm.run(timeout=60)
    assert not app_perm.exception
    assert any("Authorization denied" in e.value for e in app_perm.error)
    assert not app_perm.metric
