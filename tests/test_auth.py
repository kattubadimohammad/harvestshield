"""Phase 3B tests: Argon2id passwords, auth service, throttling, sessions, and migration 0002."""

from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from argon2 import PasswordHasher, Type

from harvestshield.auth import (
    GENERIC_LOGIN_ERROR,
    AuthServiceConfig,
    authenticate_user,
    bootstrap_initial_admin,
    consume_password_reset_token,
    create_user as _create_user,
    deactivate_user as _deactivate_user,
    get_user_by_username,
    hash_password,
    hash_token,
    issue_password_reset_token,
    needs_rehash,
    revoke_session,
    validate_session,
    verify_password,
)
from authz_test_utils import create_test_admin_context
from harvestshield.auth.bootstrap_admin import main as bootstrap_cli_main
from harvestshield.db.postgres_schema import (
    POSTGRES_AUTH_MIGRATION_VERSION,
    POSTGRES_AUTH_STATEMENTS,
    POSTGRES_INITIAL_MIGRATION_VERSION,
    apply_postgres_migrations,
)
from harvestshield.db.schema import (
    AUTH_TABLES,
    RBAC_SCHEMA_SQL,
    SCHEMA_SQL,
    initialize_database,
    migrate_database,
)
from harvestshield.domain.crop_registry import CropRegistry

_FAST_HASHER = PasswordHasher(time_cost=1, memory_cost=8192, parallelism=1, type=Type.ID)
_UPGRADED_HASHER = PasswordHasher(time_cost=2, memory_cost=16384, parallelism=1, type=Type.ID)


def create_user(conn, **kwargs):
    kwargs.setdefault("actor", create_test_admin_context(conn))
    return _create_user(conn, **kwargs)


def deactivate_user(conn, user_id, **kwargs):
    kwargs.setdefault("actor", create_test_admin_context(conn))
    return _deactivate_user(conn, user_id, **kwargs)


def test_argon2id_hash_verify_rehash_and_malformed_hashes() -> None:
    pw = "HarvestShield-Strong-Pass!2026"
    h1 = hash_password(pw, hasher=_FAST_HASHER)
    h2 = hash_password(pw, hasher=_FAST_HASHER)

    assert h1.startswith("$argon2id$")
    assert h1 != h2  # unique per-password random salt
    assert verify_password(h1, pw, hasher=_FAST_HASHER) is True
    assert verify_password(h1, "wrong-password", hasher=_FAST_HASHER) is False

    assert needs_rehash(h1, hasher=_FAST_HASHER) is False
    assert needs_rehash(h1, hasher=_UPGRADED_HASHER) is True

    # Malformed hashes and empty inputs fail closed without raising.
    for bad_hash in ("", "not-an-argon2-hash", "$2b$12$invalid", "$argon2id$corrupted"):
        assert verify_password(bad_hash, pw, hasher=_FAST_HASHER) is False
        assert needs_rehash(bad_hash, hasher=_FAST_HASHER) is False

    with pytest.raises(ValueError, match="empty"):
        hash_password("   ", hasher=_FAST_HASHER)
    with pytest.raises(ValueError, match="at least"):
        hash_password("short", hasher=_FAST_HASHER)


def test_login_throttling_lockout_and_counter_reset_with_concurrent_attempts(tmp_path: Path) -> None:
    db_path = tmp_path / "auth_throttle.db"
    conn = initialize_database(db_path)
    try:
        create_user(
            conn,
            username="operator1",
            display_name="Operator One",
            password="CorrectPassword#123",
            hasher=_FAST_HASHER,
        )
    finally:
        conn.close()

    cfg = AuthServiceConfig(max_failed_attempts=5, lockout_minutes=15)
    t0 = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)

    # Simulate 4 concurrent failed login attempts from independent connections.
    barrier = threading.Barrier(4)
    results = []
    res_lock = threading.Lock()

    def _fail_worker() -> None:
        c = sqlite3.connect(db_path, timeout=10.0)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys = ON;")
        try:
            barrier.wait(timeout=5)
            r = authenticate_user(
                c,
                username="operator1",
                password="WrongPassword#999",
                now_utc=t0,
                hasher=_FAST_HASHER,
                config=cfg,
            )
            with res_lock:
                results.append(r)
        finally:
            c.close()

    threads = [threading.Thread(target=_fail_worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert len(results) == 4
    assert all(not r.succeeded for r in results)

    conn2 = initialize_database(db_path)
    try:
        user_after_4 = get_user_by_username(conn2, "operator1")
        assert user_after_4 is not None
        assert user_after_4.failed_login_attempts == 4
        assert user_after_4.locked_until is None

        # 5th failed attempt triggers 15-minute lockout.
        fifth = authenticate_user(
            conn2,
            username="operator1",
            password="WrongPassword#999",
            now_utc=t0 + timedelta(seconds=1),
            hasher=_FAST_HASHER,
            config=cfg,
        )
        assert not fifth.succeeded
        assert fifth.failure_reason == "account_locked"
        assert fifth.locked_until == t0 + timedelta(seconds=1, minutes=15)

        # Even the correct password is rejected while locked.
        during_lock = authenticate_user(
            conn2,
            username="operator1",
            password="CorrectPassword#123",
            now_utc=t0 + timedelta(minutes=5),
            hasher=_FAST_HASHER,
            config=cfg,
        )
        assert not during_lock.succeeded
        assert during_lock.failure_reason == "account_locked"

        # After lockout expires, valid login succeeds and resets failure counter + rehashes if upgraded.
        after_lock = authenticate_user(
            conn2,
            username="operator1",
            password="CorrectPassword#123",
            now_utc=t0 + timedelta(minutes=16),
            hasher=_UPGRADED_HASHER,
            config=cfg,
        )
        assert after_lock.succeeded is True
        assert after_lock.user is not None
        assert after_lock.user.failed_login_attempts == 0
        assert after_lock.user.locked_until is None
    finally:
        conn2.close()


def test_session_issuance_validation_expiry_revocation_and_deactivation(tmp_path: Path) -> None:
    db_path = tmp_path / "auth_sessions.db"
    conn = initialize_database(db_path)
    try:
        user = create_user(
            conn,
            username="reviewer1",
            display_name="Reviewer One",
            password="ReviewerPassword#123",
            hasher=_FAST_HASHER,
        )
        t0 = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
        cfg = AuthServiceConfig(session_ttl_hours=12, idle_timeout_minutes=60)

        auth_res = authenticate_user(
            conn,
            username="reviewer1",
            password="ReviewerPassword#123",
            now_utc=t0,
            hasher=_FAST_HASHER,
            config=cfg,
        )
        assert auth_res.succeeded is True
        assert auth_res.raw_token is not None
        assert auth_res.raw_token not in repr(auth_res)

        # Only the SHA-256 token hash is stored in user_sessions.
        sess_row = conn.execute(
            "SELECT token_hash FROM user_sessions WHERE session_id = ?",
            (auth_res.session.session_id,),  # type: ignore[union-attr]
        ).fetchone()
        assert sess_row is not None
        assert sess_row["token_hash"] == hash_token(auth_res.raw_token)
        assert sess_row["token_hash"] != auth_res.raw_token

        # Valid within idle window.
        v1 = validate_session(conn, auth_res.raw_token, now_utc=t0 + timedelta(minutes=30), config=cfg)
        assert v1.valid is True
        assert v1.user is not None and v1.user.user_id == user.user_id

        # Idle timeout expires session after 61 minutes of inactivity.
        v_idle = validate_session(conn, auth_res.raw_token, now_utc=t0 + timedelta(minutes=95), config=cfg)
        assert v_idle.valid is False
        assert v_idle.failure_reason == "session_expired"

        # Issue a fresh session and test explicit revocation (logout).
        auth2 = authenticate_user(
            conn,
            username="reviewer1",
            password="ReviewerPassword#123",
            now_utc=t0 + timedelta(hours=2),
            hasher=_FAST_HASHER,
            config=cfg,
        )
        assert auth2.raw_token is not None
        assert revoke_session(conn, auth2.raw_token, now_utc=t0 + timedelta(hours=2, minutes=5)) is True
        v_revoked = validate_session(conn, auth2.raw_token, now_utc=t0 + timedelta(hours=2, minutes=6), config=cfg)
        assert v_revoked.valid is False
        assert v_revoked.failure_reason == "session_revoked"

        # Issue a third session, then deactivate the user -> session immediately invalid & login blocked.
        auth3 = authenticate_user(
            conn,
            username="reviewer1",
            password="ReviewerPassword#123",
            now_utc=t0 + timedelta(hours=3),
            hasher=_FAST_HASHER,
            config=cfg,
        )
        assert auth3.raw_token is not None
        deactivate_user(conn, user.user_id, now_utc=t0 + timedelta(hours=3, minutes=10))
        v_deactivated = validate_session(conn, auth3.raw_token, now_utc=t0 + timedelta(hours=3, minutes=11), config=cfg)
        assert v_deactivated.valid is False
        assert v_deactivated.failure_reason == "account_inactive"

        login_after_deact = authenticate_user(
            conn,
            username="reviewer1",
            password="ReviewerPassword#123",
            now_utc=t0 + timedelta(hours=3, minutes=12),
            hasher=_FAST_HASHER,
            config=cfg,
        )
        assert login_after_deact.succeeded is False
        assert login_after_deact.failure_reason == "account_inactive"
    finally:
        conn.close()


def test_bootstrap_initial_admin_and_cli_refuses_non_empty_users(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path = tmp_path / "bootstrap.db"
    conn = initialize_database(db_path)
    try:
        admin = bootstrap_initial_admin(
            conn,
            username="admin_root",
            display_name="Root Admin",
            password="BootstrapStrong#2026",
            hasher=_FAST_HASHER,
        )
        assert admin.is_admin is True
        assert admin.is_active is True

        with pytest.raises(RuntimeError, match="already contains accounts"):
            bootstrap_initial_admin(
                conn,
                username="second_admin",
                display_name="Second Admin",
                password="AnotherStrong#2026",
                hasher=_FAST_HASHER,
            )
    finally:
        conn.close()

    # Verify CLI refuses when users already exist and never prints passwords/hashes.
    db_path2 = tmp_path / "bootstrap_cli.db"
    monkeypatch.setenv("HARVESTSHIELD_DB_PATH", str(db_path2))
    monkeypatch.delenv("HARVESTSHIELD_DATABASE_URL", raising=False)
    secret_pw = "CliBootstrapSecret#2026"
    monkeypatch.setattr("getpass.getpass", lambda _prompt: secret_pw)

    rc1 = bootstrap_cli_main(["--username", "cli_admin", "--display-name", "CLI Admin"])
    assert rc1 == 0
    captured = capsys.readouterr()
    assert "cli_admin" in captured.out
    assert secret_pw not in captured.out
    assert "$argon2id$" not in captured.out

    rc2 = bootstrap_cli_main(["--username", "cli_admin_2", "--display-name", "CLI Admin 2"])
    assert rc2 == 1


def test_migration_0002_preserves_existing_records_and_postgres_parity(tmp_path: Path) -> None:
    # 1. Legacy SQLite DB with existing batch data before auth tables exist.
    legacy_db = tmp_path / "legacy_pre_auth.db"
    raw_conn = sqlite3.connect(legacy_db)
    raw_conn.row_factory = sqlite3.Row
    raw_conn.execute("PRAGMA foreign_keys = ON;")
    raw_conn.executescript(SCHEMA_SQL)
    raw_conn.executescript(RBAC_SCHEMA_SQL)
    CropRegistry.seed_defaults(raw_conn)
    raw_conn.execute(
        """
        INSERT INTO harvest_batches (
            batch_id, organization_id, crop_id, batch_label, harvest_timestamp, initial_weight_kg,
            origin_label, origin_lat, origin_lon, human_review_status, effective_quality_factor
        ) VALUES ('HS-PROD-TEST-001', 'pilot-default', 'tomato_firm_ripe', 'Existing Batch',
                  '2026-12-06T08:00:00+05:30', 100.0, 'Kolar', 13.13, 78.13, 'pending_review', 1.0)
        """
    )
    raw_conn.commit()

    applied = migrate_database(raw_conn)
    assert "harvest_batches.created_by_user_id" in applied
    assert "harvest_batches.ai_assessed_by_user_id" in applied
    assert "harvest_batches.human_reviewer_user_id" in applied

    tables = {
        row["name"]
        for row in raw_conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    for auth_tbl in AUTH_TABLES:
        assert auth_tbl in tables

    preserved = raw_conn.execute(
        "SELECT batch_id, created_by_user_id FROM harvest_batches WHERE batch_id = 'HS-PROD-TEST-001'"
    ).fetchone()
    assert preserved is not None
    assert preserved["created_by_user_id"] is None
    raw_conn.close()

    # 2. PostgreSQL migration 0002 runs cleanly after 0001 and covers all auth tables.
    pg_ddl_blob = "\n".join(POSTGRES_AUTH_STATEMENTS)
    for auth_tbl in AUTH_TABLES:
        assert auth_tbl in pg_ddl_blob
    assert "created_by_user_id" in pg_ddl_blob
    assert "ai_assessed_by_user_id" in pg_ddl_blob
    assert "human_reviewer_user_id" in pg_ddl_blob

    executed_sql: list[str] = []

    class _FakeResult:
        def __init__(self, rows: list[dict[str, str]]) -> None:
            self._rows = rows

        def fetchall(self) -> list[dict[str, str]]:
            return self._rows

    class _FakePgConn:
        backend = "postgresql"

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_val, exc_tb) -> bool:
            return False

        def execute(self, sql: str, params: tuple[object, ...] = ()):
            executed_sql.append(sql)
            if "SELECT version FROM schema_migrations" in sql:
                return _FakeResult([{"version": POSTGRES_INITIAL_MIGRATION_VERSION}])
            return _FakeResult([])

    applied_pg = apply_postgres_migrations(_FakePgConn())  # type: ignore[arg-type]
    assert POSTGRES_AUTH_MIGRATION_VERSION in applied_pg
    assert any("CREATE TABLE IF NOT EXISTS users" in s for s in executed_sql)
    assert "CHECK (username = LOWER(username))" in pg_ddl_blob
    assert "trg_auth_events_append_only" in pg_ddl_blob


def test_concurrent_bootstrap_initial_admin_serialized_by_advisory_lock() -> None:
    import threading

    advisory_lock = threading.Lock()
    committed_users: dict[str, dict[str, object]] = {}
    barrier = threading.Barrier(2)

    class _FakeResult:
        def __init__(self, row: dict[str, object] | None = None) -> None:
            self._row = row

        def fetchone(self):
            return self._row

    class _ConcurrentPgBootstrapConn:
        backend = "postgresql"

        def __init__(self) -> None:
            self._locked = False
            self._pending: dict[str, dict[str, object]] = {}

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_val, exc_tb) -> bool:
            if exc_type is None:
                committed_users.update(self._pending)
            self._pending.clear()
            if self._locked:
                self._locked = False
                advisory_lock.release()
            return False

        def execute(self, sql: str, params: tuple[object, ...] = ()):
            if "pg_advisory_xact_lock" in sql:
                advisory_lock.acquire()
                self._locked = True
                return _FakeResult()
            if "SELECT COUNT(*) AS cnt FROM users" in sql:
                return _FakeResult({"cnt": len(committed_users)})
            if "INSERT INTO users" in sql:
                uid = str(params[0])
                self._pending[uid] = {
                    "user_id": uid,
                    "username": params[1],
                    "display_name": params[2],
                    "is_active": 1,
                    "is_admin": 1,
                    "failed_login_attempts": 0,
                    "locked_until": None,
                    "deactivated_at": None,
                    "last_login_at": None,
                    "created_at": params[4],
                }
                return _FakeResult()
            if "FROM users" in sql and "WHERE user_id = %s" in sql:
                return _FakeResult(committed_users.get(str(params[0])))
            return _FakeResult()

    successes: list[str] = []
    errors: list[Exception] = []
    lock = threading.Lock()

    def _worker(idx: int) -> None:
        barrier.wait(timeout=5)
        try:
            u = bootstrap_initial_admin(
                _ConcurrentPgBootstrapConn(),
                username=f"admin_{idx}",
                display_name=f"Admin {idx}",
                password="StrongBootstrap#2026",
                hasher=_FAST_HASHER,
            )
            with lock:
                successes.append(u.username)
        except Exception as exc:
            with lock:
                errors.append(exc)

    t1 = threading.Thread(target=_worker, args=(1,))
    t2 = threading.Thread(target=_worker, args=(2,))
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert len(successes) == 1
    assert len(errors) == 1
    assert "already contains accounts" in str(errors[0])


def test_postgres_authenticate_uses_for_update_and_generic_error_messages() -> None:
    seen_sql: list[str] = []

    class _FakeResult:
        def fetchone(self):
            return None

    class _FakePgConn:
        backend = "postgresql"

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_val, exc_tb) -> bool:
            return False

        def execute(self, sql: str, params: tuple[object, ...] = ()):
            seen_sql.append(sql)
            return _FakeResult()

    res = authenticate_user(
        _FakePgConn(),
        username="unknown_user",
        password="WrongPassword#123",
        hasher=_FAST_HASHER,
    )
    assert res.succeeded is False
    assert res.public_message == GENERIC_LOGIN_ERROR
    assert any("FOR UPDATE" in s for s in seen_sql)


def test_password_reset_lifecycle_and_session_invalidation(tmp_path: Path) -> None:
    db_path = tmp_path / "reset_lifecycle.db"
    conn = initialize_database(db_path)
    try:
        user = create_user(
            conn,
            username="operator_reset",
            display_name="Operator Reset",
            password="OldPassword#1234",
            hasher=_FAST_HASHER,
        )
        t0 = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)

        # Create an active session before password reset.
        login1 = authenticate_user(
            conn,
            username="operator_reset",
            password="OldPassword#1234",
            now_utc=t0,
            hasher=_FAST_HASHER,
        )
        assert login1.succeeded and login1.raw_token is not None

        # Issue reset token; only hash stored in DB.
        issued = issue_password_reset_token(conn, user_id=user.user_id, ttl_minutes=30, now_utc=t0)
        assert issued.issued and issued.raw_token is not None
        assert issued.raw_token not in repr(issued)
        row = conn.execute(
            "SELECT token_hash, used_at FROM password_reset_tokens WHERE reset_id = ?",
            (issued.reset_id,),
        ).fetchone()
        assert row is not None
        assert row["token_hash"] == hash_token(issued.raw_token)
        assert row["used_at"] is None

        # Invalid token rejected.
        assert (
            consume_password_reset_token(
                conn,
                raw_token="nonexistent-token",
                new_password="NewPassword#5678",
                now_utc=t0 + timedelta(minutes=5),
                hasher=_FAST_HASHER,
            )
            is False
        )

        # Expired token is rejected and marked used_at.
        expired_tok = issue_password_reset_token(conn, user_id=user.user_id, ttl_minutes=5, now_utc=t0)
        assert expired_tok.raw_token is not None
        assert (
            consume_password_reset_token(
                conn,
                raw_token=expired_tok.raw_token,
                new_password="NewPassword#5678",
                now_utc=t0 + timedelta(minutes=10),
                hasher=_FAST_HASHER,
            )
            is False
        )
        exp_row = conn.execute(
            "SELECT used_at FROM password_reset_tokens WHERE reset_id = ?",
            (expired_tok.reset_id,),
        ).fetchone()
        assert exp_row is not None and exp_row["used_at"] is not None

        # Issue fresh valid token, consume once -> succeeds, revokes prior session, blocks reuse.
        valid_tok = issue_password_reset_token(
            conn, user_id=user.user_id, ttl_minutes=30, now_utc=t0 + timedelta(minutes=11)
        )
        assert valid_tok.raw_token is not None
        assert (
            consume_password_reset_token(
                conn,
                raw_token=valid_tok.raw_token,
                new_password="NewPassword#5678",
                now_utc=t0 + timedelta(minutes=15),
                hasher=_FAST_HASHER,
            )
            is True
        )
        # Reuse of same token fails.
        assert (
            consume_password_reset_token(
                conn,
                raw_token=valid_tok.raw_token,
                new_password="AnotherPassword#999",
                now_utc=t0 + timedelta(minutes=16),
                hasher=_FAST_HASHER,
            )
            is False
        )
        # Old session was revoked on password reset.
        old_sess = validate_session(conn, login1.raw_token, now_utc=t0 + timedelta(minutes=17))
        assert old_sess.valid is False
        assert old_sess.failure_reason == "session_revoked"
        # New password works.
        login2 = authenticate_user(
            conn,
            username="operator_reset",
            password="NewPassword#5678",
            now_utc=t0 + timedelta(minutes=18),
            hasher=_FAST_HASHER,
        )
        assert login2.succeeded is True
    finally:
        conn.close()


def test_session_absolute_12h_expiry_and_last_active_debounce(tmp_path: Path) -> None:
    db_path = tmp_path / "session_debounce.db"
    conn = initialize_database(db_path)
    try:
        create_user(
            conn,
            username="debounce_user",
            display_name="Debounce User",
            password="DebouncePassword#123",
            hasher=_FAST_HASHER,
        )
        t0 = datetime(2026, 12, 7, 0, 0, tzinfo=timezone.utc)
        cfg = AuthServiceConfig(
            session_ttl_hours=12,
            idle_timeout_minutes=120,
            last_active_debounce_seconds=60,
        )
        auth = authenticate_user(
            conn,
            username="debounce_user",
            password="DebouncePassword#123",
            now_utc=t0,
            hasher=_FAST_HASHER,
            config=cfg,
        )
        assert auth.succeeded and auth.raw_token is not None

        # Within 60s debounce window (+30s): last_active_at in DB stays at t0.
        v_30s = validate_session(conn, auth.raw_token, now_utc=t0 + timedelta(seconds=30), config=cfg)
        assert v_30s.valid is True
        assert v_30s.session is not None and v_30s.session.last_active_at == t0

        # Beyond 60s debounce window (+65s): last_active_at updates.
        v_65s = validate_session(conn, auth.raw_token, now_utc=t0 + timedelta(seconds=65), config=cfg)
        assert v_65s.valid is True
        assert v_65s.session is not None and v_65s.session.last_active_at == t0 + timedelta(seconds=65)

        # Keep activity recent every 90m up to 11h30m, then verify 12h01m still fails absolute expiry.
        for mins in (90, 180, 270, 360, 450, 540, 630, 690):
            v_active = validate_session(
                conn, auth.raw_token, now_utc=t0 + timedelta(minutes=mins), config=cfg
            )
            assert v_active.valid is True
        v_12h01 = validate_session(
            conn, auth.raw_token, now_utc=t0 + timedelta(hours=12, minutes=1), config=cfg
        )
        assert v_12h01.valid is False
        assert v_12h01.failure_reason == "session_expired"
    finally:
        conn.close()


def test_username_lowercase_constraint_and_auth_events_immutability(tmp_path: Path) -> None:
    db_path = tmp_path / "integrity_constraints.db"
    conn = initialize_database(db_path)
    try:
        # Mixed-case username normalized to lowercase on creation.
        u = create_user(
            conn,
            username="  MixedCase.User  ",
            display_name="Mixed Case",
            password="ValidPassword#123",
            hasher=_FAST_HASHER,
        )
        assert u.username == "mixedcase.user"

        # Direct SQL insert with uppercase username rejected by CHECK constraint.
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO users (user_id, username, display_name, password_hash)
                VALUES ('u-bad', 'UpperCase', 'Bad', 'hash')
                """
            )

        # Trigger an auth_event, then verify UPDATE and DELETE are blocked by triggers.
        authenticate_user(
            conn,
            username="mixedcase.user",
            password="ValidPassword#123",
            hasher=_FAST_HASHER,
        )
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            conn.execute("UPDATE auth_events SET event_type = 'logout'")
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            conn.execute("DELETE FROM auth_events")
    finally:
        conn.close()
