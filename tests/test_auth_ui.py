"""Phase 3C tests: centralized Streamlit auth gate, page protection, and separation of duties."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from argon2 import PasswordHasher, Type
from streamlit.testing.v1 import AppTest

from authz_test_utils import create_test_admin_context, create_test_context
from harvestshield.auth import (
    authenticate_user,
    create_user,
    deactivate_user,
    get_user_by_username,
    validate_session,
)
from harvestshield.authz import (
    DEFAULT_PILOT_ORG_ID,
    Role,
    assign_organization_role,
)
from harvestshield.db.schema import initialize_database
from harvestshield.domain.crop_registry import CropRegistry
from harvestshield.integrations.vision.models import HumanQualityReview
from harvestshield.integrations.vision.repository import apply_human_vision_review
from harvestshield.ui.auth_gate import (
    ACTIVE_ORGANIZATION_REQUEST_KEY,
    ACTIVE_ORGANIZATION_SESSION_KEY,
    SESSION_TOKEN_STATE_KEY,
)

_FAST_HASHER = PasswordHasher(time_cost=1, memory_cost=8192, parallelism=1, type=Type.ID)
_REPO_ROOT = Path(__file__).resolve().parents[1]
_TEST_USER_PASSWORD = "AuthorizationTestUser#2026"


def _seed_pending_review_batch(
    db_path: Path,
    *,
    batch_id: str = "batch-3c-001",
    created_by_user_id: str | None = None,
    ai_assessed_by_user_id: str | None = None,
) -> None:
    conn = initialize_database(db_path)
    try:
        CropRegistry.seed_defaults(conn)
        payload = {
            "assessment": {
                "human_review_required": False,
                "crop_match_status": "matched",
                "raw_assessment": {"defect_severity": "low"},
            },
            "q_eff_proposal": {"auto_apply_blocked": False, "proposed_q_eff": 0.90},
        }
        conn.execute(
            """
            INSERT INTO harvest_batches (
                batch_id, organization_id, crop_id, batch_label, harvest_timestamp, initial_weight_kg,
                origin_label, origin_lat, origin_lon, ai_assessment_id,
                ai_quality_factor, ai_confidence, ai_defect_severity, ai_assessment_json,
                human_review_status, effective_quality_factor,
                created_by_user_id, ai_assessed_by_user_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending_review', ?, ?, ?)
            """,
            (
                batch_id,
                DEFAULT_PILOT_ORG_ID,
                "tomato_firm_ripe",
                "Phase 3C Lot",
                "2026-12-07T08:00:00+05:30",
                100.0,
                "Kolar, Karnataka",
                13.1367,
                78.1292,
                f"assess-{batch_id}",
                0.90,
                0.88,
                "low",
                json.dumps(payload),
                1.0,
                created_by_user_id,
                ai_assessed_by_user_id,
            ),
        )
        conn.commit()
    finally:
        conn.close()


@pytest.mark.parametrize(
    "page_rel",
    [
        "pages/1_Overview.py",
        "pages/2_Register_Batch.py",
        "pages/3_Quality_Assessment.py",
        "pages/4_Market_Weather.py",
        "pages/5_Dispatch_Optimizer.py",
        "pages/6_Reports_History.py",
        "pages/7_Human_Review.py",
    ],
)
def test_unauthenticated_direct_page_access_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, page_rel: str
) -> None:
    db_path = tmp_path / "gate_block.db"
    initialize_database(db_path).close()
    monkeypatch.setenv("HARVESTSHIELD_DB_PATH", str(db_path))
    monkeypatch.delenv("HARVESTSHIELD_DATABASE_URL", raising=False)

    app = AppTest.from_file(str(_REPO_ROOT / page_rel), default_timeout=60).run(timeout=60)
    assert not app.exception
    assert any("Sign in to HarvestShield" in sh.value for sh in app.subheader)
    assert not app.dataframe
    assert not app.metric


def test_app_login_logout_revocation_expiry_and_deactivation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "app_auth_flow.db"
    conn = initialize_database(db_path)
    try:
        admin_context = create_test_admin_context(conn)
        user = create_user(
            conn,
            actor=admin_context,
            username="pilot_op",
            display_name="Pilot Operator",
            password="PilotStrongPass#2026",
        )
        assign_organization_role(
            conn,
            actor=admin_context,
            target_user_id=user.user_id,
            organization_id=DEFAULT_PILOT_ORG_ID,
            role=Role.OPERATOR,
        )
    finally:
        conn.close()

    monkeypatch.setenv("HARVESTSHIELD_DB_PATH", str(db_path))
    monkeypatch.delenv("HARVESTSHIELD_DATABASE_URL", raising=False)
    monkeypatch.delenv("HARVESTSHIELD_PUBLIC_DEMO", raising=False)

    # 1. Unauthenticated app.py shows login form and hides operational pages.
    app = AppTest.from_file(str(_REPO_ROOT / "app.py"), default_timeout=60).run(timeout=60)
    assert not app.exception
    assert any("Sign in to HarvestShield" in sh.value for sh in app.subheader)

    # 2. Invalid login displays generic error message.
    app.text_input(key="harvestshield_login_username").input("pilot_op")
    app.text_input(key="harvestshield_login_password").input("WrongPassword#999")
    app.button[0].click().run(timeout=60)
    assert not app.exception
    assert any("Invalid username or password." in err.value for err in app.error)

    # 3. Valid login authenticates, sets session token, and unlocks Overview.
    app.text_input(key="harvestshield_login_username").input("pilot_op")
    app.text_input(key="harvestshield_login_password").input("PilotStrongPass#2026")
    app.button[0].click().run(timeout=60)
    assert not app.exception
    token = app.session_state[SESSION_TOKEN_STATE_KEY]
    assert isinstance(token, str) and len(token) > 16
    assert any("Overview" in t.value for t in app.title)
    assert any("pilot_op" in c.value for c in app.sidebar.caption)

    # 4. Logout revokes the server-side session and clears local state.
    app.button(key="auth_sidebar_sign_out").click().run(timeout=60)
    assert not app.exception
    assert SESSION_TOKEN_STATE_KEY not in app.session_state
    assert ACTIVE_ORGANIZATION_REQUEST_KEY not in app.session_state
    assert ACTIVE_ORGANIZATION_SESSION_KEY not in app.session_state
    assert any("Sign in to HarvestShield" in sh.value for sh in app.subheader)
    conn2 = initialize_database(db_path)
    try:
        assert validate_session(conn2, token).valid is False
    finally:
        conn2.close()

    # 5. Expired session token is rejected on next rerun.
    conn3 = initialize_database(db_path)
    try:
        past_res = authenticate_user(
            conn3,
            username="pilot_op",
            password="PilotStrongPass#2026",
            now_utc=datetime.now(timezone.utc) - timedelta(hours=24),
        )
        assert past_res.raw_token is not None
        expired_token = past_res.raw_token
    finally:
        conn3.close()

    exp_app = AppTest.from_file(str(_REPO_ROOT / "pages" / "1_Overview.py"), default_timeout=60)
    exp_app.session_state[SESSION_TOKEN_STATE_KEY] = expired_token
    exp_app.run(timeout=60)
    assert not exp_app.exception
    assert any("Sign in to HarvestShield" in sh.value for sh in exp_app.subheader)

    # 6. Deactivated user's active session is immediately rejected.
    conn4 = initialize_database(db_path)
    try:
        live_res = authenticate_user(
            conn4,
            username="pilot_op",
            password="PilotStrongPass#2026",
        )
        assert live_res.raw_token is not None
        deactivate_user(
            conn4,
            user.user_id,
            actor=create_test_admin_context(conn4),
        )
        deactivated_token = live_res.raw_token
    finally:
        conn4.close()

    deact_app = AppTest.from_file(str(_REPO_ROOT / "pages" / "1_Overview.py"), default_timeout=60)
    deact_app.session_state[SESSION_TOKEN_STATE_KEY] = deactivated_token
    deact_app.run(timeout=60)
    assert not deact_app.exception
    assert any("Sign in to HarvestShield" in sh.value for sh in deact_app.subheader)


def test_active_organization_selection_and_session_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "active_organization_ui.db"
    conn = initialize_database(db_path)
    try:
        admin_context = create_test_admin_context(conn)
        multi_user = create_user(
            conn,
            actor=admin_context,
            username="multi_org_ui",
            display_name="Multi Org UI",
            password="MultiOrgUiPass#2026",
            hasher=_FAST_HASHER,
        )
        conn.execute(
            """
            INSERT INTO organizations (org_id, slug, name, status)
            VALUES ('org-ui-b', 'org-ui-b', 'UI FPO B', 'active')
            """
        )
        assign_organization_role(
            conn,
            actor=admin_context,
            target_user_id=multi_user.user_id,
            organization_id=DEFAULT_PILOT_ORG_ID,
            role=Role.OPERATOR,
        )
        assign_organization_role(
            conn,
            actor=admin_context,
            target_user_id=multi_user.user_id,
            organization_id="org-ui-b",
            role=Role.OPERATOR,
        )
        multi_auth = authenticate_user(
            conn,
            username="multi_org_ui",
            password="MultiOrgUiPass#2026",
            hasher=_FAST_HASHER,
        )
        assert multi_auth.raw_token is not None and multi_auth.session is not None

        single_user = create_user(
            conn,
            actor=admin_context,
            username="single_org_ui",
            display_name="Single Org UI",
            password="SingleOrgUiPass#2026",
            hasher=_FAST_HASHER,
        )
        assign_organization_role(
            conn,
            actor=admin_context,
            target_user_id=single_user.user_id,
            organization_id=DEFAULT_PILOT_ORG_ID,
            role=Role.VIEWER,
        )
        single_auth = authenticate_user(
            conn,
            username="single_org_ui",
            password="SingleOrgUiPass#2026",
            hasher=_FAST_HASHER,
        )
        assert single_auth.raw_token is not None and single_auth.session is not None
    finally:
        conn.close()

    monkeypatch.setenv("HARVESTSHIELD_DB_PATH", str(db_path))
    monkeypatch.delenv("HARVESTSHIELD_DATABASE_URL", raising=False)
    app = AppTest.from_file(str(_REPO_ROOT / "pages" / "1_Overview.py"), default_timeout=60)
    app.session_state[SESSION_TOKEN_STATE_KEY] = multi_auth.raw_token
    app.run(timeout=60)
    assert not app.exception
    assert app.selectbox
    assert set(app.selectbox[0].options) == {
        "Default Pilot FPO (pilot-default)",
        "UI FPO B (org-ui-b)",
    }
    assert ACTIVE_ORGANIZATION_REQUEST_KEY not in app.session_state

    app.session_state[ACTIVE_ORGANIZATION_REQUEST_KEY] = "forged-organization"
    app.session_state[ACTIVE_ORGANIZATION_SESSION_KEY] = multi_auth.session.session_id
    app.run(timeout=60)
    assert not app.exception
    assert ACTIVE_ORGANIZATION_REQUEST_KEY not in app.session_state
    assert any("previous organization selection is no longer active" in w.value for w in app.warning)

    app.run(timeout=60)
    assert not app.exception
    assert app.selectbox
    app.selectbox[0].select("UI FPO B (org-ui-b)").run(timeout=60)
    assert not app.exception
    assert app.session_state[ACTIVE_ORGANIZATION_REQUEST_KEY] == "org-ui-b"
    assert (
        app.session_state[ACTIVE_ORGANIZATION_SESSION_KEY]
        == multi_auth.session.session_id
    )
    assert app.metric

    app.selectbox[0].select("Default Pilot FPO (pilot-default)").run(timeout=60)
    assert not app.exception
    assert app.session_state[ACTIVE_ORGANIZATION_REQUEST_KEY] == DEFAULT_PILOT_ORG_ID

    app.session_state[SESSION_TOKEN_STATE_KEY] = single_auth.raw_token
    app.run(timeout=60)
    assert not app.exception
    assert app.session_state[ACTIVE_ORGANIZATION_SESSION_KEY] == single_auth.session.session_id
    assert app.session_state[ACTIVE_ORGANIZATION_REQUEST_KEY] == DEFAULT_PILOT_ORG_ID
    assert not app.selectbox


def test_authenticated_operational_page_denies_user_without_membership(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "no_active_org_page.db"
    conn = initialize_database(db_path)
    try:
        admin_context = create_test_admin_context(conn)
        user = create_user(
            conn,
            actor=admin_context,
            username="unassigned_ui_user",
            display_name="Unassigned UI User",
            password="UnassignedUiPass#2026",
            hasher=_FAST_HASHER,
        )
        auth = authenticate_user(
            conn,
            username="unassigned_ui_user",
            password="UnassignedUiPass#2026",
            hasher=_FAST_HASHER,
        )
        assert auth.raw_token is not None
    finally:
        conn.close()

    monkeypatch.setenv("HARVESTSHIELD_DB_PATH", str(db_path))
    monkeypatch.delenv("HARVESTSHIELD_DATABASE_URL", raising=False)
    app = AppTest.from_file(str(_REPO_ROOT / "pages" / "1_Overview.py"), default_timeout=60)
    app.session_state[SESSION_TOKEN_STATE_KEY] = auth.raw_token
    app.run(timeout=60)
    assert not app.exception
    assert any("No active organization membership" in warning.value for warning in app.warning)
    assert not app.metric


def test_human_review_separation_of_duties_and_legacy_review_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "sod_review.db"
    conn = initialize_database(db_path)
    try:
        operator_context = create_test_context(
            conn, username="field_operator", role=Role.OPERATOR
        )
        reviewer_context = create_test_context(
            conn, username="qa_reviewer", role=Role.HUMAN_REVIEWER
        )
        operator = get_user_by_username(conn, "field_operator")
        reviewer = get_user_by_username(conn, "qa_reviewer")
        assert operator is not None and reviewer is not None
        op_token = authenticate_user(
            conn,
            username="field_operator",
            password=_TEST_USER_PASSWORD,
            hasher=_FAST_HASHER,
        ).raw_token
        rev_token = authenticate_user(
            conn,
            username="qa_reviewer",
            password=_TEST_USER_PASSWORD,
            hasher=_FAST_HASHER,
        ).raw_token
    finally:
        conn.close()

    # Seed: (a) created by operator, (b) AI-assessed by operator, (c) legacy NULL attribution.
    _seed_pending_review_batch(db_path, batch_id="batch-created-op", created_by_user_id=reviewer.user_id)
    _seed_pending_review_batch(db_path, batch_id="batch-assessed-op", ai_assessed_by_user_id=reviewer.user_id)
    _seed_pending_review_batch(db_path, batch_id="batch-legacy-null", created_by_user_id=None, ai_assessed_by_user_id=None)

    # Server-side separation of duties blocks both creator and AI assessor.
    conn_check = initialize_database(db_path)
    try:
        review = HumanQualityReview(
            reviewer_id="field_operator",
            decision="accept_unmodified",
            effective_quality_factor=0.90,
            defect_severity="low",
            notes="Attempting self approval",
            reviewed_at=datetime.now(timezone.utc).isoformat(),
        )
        with pytest.raises(PermissionError, match="batch creator"):
            apply_human_vision_review(
                conn_check,
                actor=reviewer_context,
                batch_id="batch-created-op",
                review=review,
            )
        with pytest.raises(PermissionError, match="AI assessment operator"):
            apply_human_vision_review(
                conn_check,
                actor=reviewer_context,
                batch_id="batch-assessed-op",
                review=review,
            )
    finally:
        conn_check.close()

    # UI test: legacy st.secrets["reviewers"] inputs are gone; authenticated reviewer can approve.
    monkeypatch.setenv("HARVESTSHIELD_DB_PATH", str(db_path))
    monkeypatch.delenv("HARVESTSHIELD_DATABASE_URL", raising=False)
    monkeypatch.setattr(
        "streamlit.secrets",
        {"reviewers": {"legacy_reviewer": "5e884898da28047151d0e56f8dc6292773603d0d6aabbdd62a11ef721d1542d8"}},
    )

    # Operator sees separation-of-duties error and cannot submit self-review.
    op_app = AppTest.from_file(str(_REPO_ROOT / "pages" / "7_Human_Review.py"), default_timeout=60)
    op_app.session_state[SESSION_TOKEN_STATE_KEY] = op_token
    op_app.run(timeout=60)
    assert not op_app.exception
    assert not any("Reviewer passphrase" in w.label for w in op_app.text_input)
    assert any("Authorization denied" in e.value for e in op_app.error)

    # Distinct authenticated reviewer can review remaining pending batch.
    rev_app = AppTest.from_file(str(_REPO_ROOT / "pages" / "7_Human_Review.py"), default_timeout=60)
    rev_app.session_state[SESSION_TOKEN_STATE_KEY] = rev_token
    rev_app.run(timeout=60)
    assert not rev_app.exception
    legacy_option = next(
        option for option in rev_app.selectbox[0].options
        if "batch-le" in option
    )
    rev_app.selectbox[0].select(legacy_option).run(timeout=60)
    rev_app.text_area[0].input("Approved by independent QA reviewer")
    save_btn = next(b for b in rev_app.button if b.label == "Save human review")
    save_btn.click().run(timeout=60)
    assert not rev_app.exception

    conn_verify = initialize_database(db_path)
    try:
        approved_count = conn_verify.execute(
            "SELECT COUNT(*) FROM harvest_batches WHERE human_review_status = 'accepted_unmodified'"
        ).fetchone()[0]
        assert approved_count == 1
    finally:
        conn_verify.close()


def test_public_demo_mode_isolates_operational_db_and_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "public_demo_isolated.db"
    _seed_pending_review_batch(db_path, batch_id="secret-fpo-batch")

    monkeypatch.setenv("HARVESTSHIELD_DB_PATH", str(db_path))
    monkeypatch.delenv("HARVESTSHIELD_DATABASE_URL", raising=False)
    monkeypatch.setenv("HARVESTSHIELD_PUBLIC_DEMO", "true")

    app = AppTest.from_file(str(_REPO_ROOT / "app.py"), default_timeout=60).run(timeout=60)
    assert not app.exception
    assert any("Demo Walkthrough" in t.value for t in app.title)
    assert not any("secret-fpo-batch" in str(el.value) for el in app.info)
    assert not any("Phase 3C Lot" in str(el.value) for el in app.dataframe)
