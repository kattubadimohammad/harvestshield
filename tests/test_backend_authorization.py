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
