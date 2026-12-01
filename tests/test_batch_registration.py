"""Tests for the validated Streamlit batch-registration adapter."""

from datetime import datetime, timezone

import pytest

from harvestshield.db.schema import initialize_database
from harvestshield.domain.crop_registry import CropRegistry
from harvestshield.ui.batches import BatchRegistrationError, register_batch


def test_register_batch_persists_once_with_pending_review(tmp_path):
    conn = initialize_database(tmp_path / "batch.db")
    try:
        CropRegistry.seed_defaults(conn)
        batch_id = register_batch(
            conn,
            crop_id="tomato_mature_green",
            batch_label="Kolar lot 01",
            harvest_timestamp=datetime(2026, 12, 1, 8, tzinfo=timezone.utc).isoformat(),
            initial_weight_kg=120,
            origin_label="Kolar, Karnataka",
            origin_lat=13.1367,
            origin_lon=78.1292,
        )
        row = conn.execute(
            "SELECT * FROM harvest_batches WHERE batch_id = ?", (batch_id,)
        ).fetchone()
        assert row is not None
        assert row["initial_weight_kg"] == 120
        assert row["human_review_status"] == "pending_review"
        assert row["effective_quality_factor"] == 1.0
        assert conn.execute("SELECT COUNT(*) FROM harvest_batches").fetchone()[0] == 1
    finally:
        conn.close()


@pytest.mark.parametrize(
    "overrides",
    [
        {"batch_label": "   "},
        {"origin_label": " "},
        {"initial_weight_kg": 0},
        {"origin_lat": 91},
        {"origin_lon": 181},
    ],
)
def test_invalid_batch_is_rejected_without_persisting(tmp_path, overrides):
    conn = initialize_database(tmp_path / "invalid.db")
    try:
        CropRegistry.seed_defaults(conn)
        values = {
            "crop_id": "tomato_mature_green",
            "batch_label": "Valid batch",
            "harvest_timestamp": datetime(2026, 12, 1, 8, tzinfo=timezone.utc).isoformat(),
            "initial_weight_kg": 10,
            "origin_label": "Kolar",
            "origin_lat": 13.1,
            "origin_lon": 78.1,
        }
        values.update(overrides)
        with pytest.raises(BatchRegistrationError):
            register_batch(conn, **values)
        assert conn.execute("SELECT COUNT(*) FROM harvest_batches").fetchone()[0] == 0
    finally:
        conn.close()


def test_register_batch_rejects_naive_timestamp(tmp_path):
    conn = initialize_database(tmp_path / "naive.db")
    try:
        CropRegistry.seed_defaults(conn)
        with pytest.raises(BatchRegistrationError):
            register_batch(
                conn,
                crop_id="tomato_mature_green",
                batch_label="Kolar lot",
                harvest_timestamp="2026-12-01T08:00:00",
                initial_weight_kg=10,
                origin_label="Kolar",
                origin_lat=13.1,
                origin_lon=78.1,
            )
        assert conn.execute("SELECT COUNT(*) FROM harvest_batches").fetchone()[0] == 0
    finally:
        conn.close()
