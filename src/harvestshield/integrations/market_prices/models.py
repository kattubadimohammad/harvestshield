"""Pydantic models for AGMARKNET mandi price records, normalised prices, and freshness.

Architecture V2.1.4 — Milestone 5.

Currency and unit notes
-----------------------
AGMARKNET (via data.gov.in) reports prices in **INR per quintal** (1 quintal = 100 kg).
Conversion to INR/kg: price_inr_per_kg = price_inr_per_quintal / 100.
The original quintal values and unit label are always preserved alongside the
normalized INR/kg values so that no information is lost and the conversion is
fully auditable.  Converted values are NEVER treated as new source observations.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, model_validator

# ---------------------------------------------------------------------------
# Literals / type aliases
# ---------------------------------------------------------------------------

PriceFreshnessStatus = Literal["fresh", "usable", "stale", "missing", "invalid"]
PriceValidationStatus = Literal[
    "valid",
    "modal_price_missing",
    "price_range_violated",
    "negative_price",
    "zero_modal_price",
    "non_finite_price",
]
CommodityMappingStatus = Literal["matched", "unmatched", "ambiguous"]

# Official dataset provenance constants
DATA_GOV_IN_RESOURCE_ID = "9ef84268-d588-465a-a308-a864a43d0070"
DATA_GOV_IN_SOURCE_NAME = (
    "Directorate of Marketing and Inspection, "
    "Ministry of Agriculture and Farmers Welfare, Government of India — "
    "data.gov.in Current Daily Price Dataset"
)
PRICE_UNIT_RAW = "INR/quintal"
PRICE_UNIT_NORMALISED = "INR/kg"
QUINTAL_TO_KG_DIVISOR: float = 100.0  # 1 quintal = 100 kg

# ---------------------------------------------------------------------------
# Commodity → AGMARKNET commodity name mapping
# ---------------------------------------------------------------------------

CROP_TO_AGMARKNET_COMMODITIES: dict[str, list[str]] = {
    "tomato_firm_ripe": ["Tomato"],
    "tomato_mature_green": ["Tomato"],
    "onion_cured_dry": ["Onion", "Onion(Dry)", "Onion Big(Desi)", "Onion Small"],
    "mango_mature_green": ["Mango", "Mango Totapuri", "Mango (Raw-Ripe)"],
    "spinach_fresh_leafy": ["Spinach", "Spinach(Palak)"],
}

# Reverse lookup: AGMARKNET commodity name → list of crop_ids it may map to
AGMARKNET_TO_CROP_IDS: dict[str, list[str]] = {}
for _crop_id, _commodities in CROP_TO_AGMARKNET_COMMODITIES.items():
    for _c in _commodities:
        AGMARKNET_TO_CROP_IDS.setdefault(_c, []).append(_crop_id)


# ---------------------------------------------------------------------------
# Raw API record (fields returned by data.gov.in)
# ---------------------------------------------------------------------------


class RawMandiRecord(BaseModel):
    """Verbatim fields from one data.gov.in API record — no unit conversion applied yet."""

    state: str = Field(min_length=1)
    district: str = Field(min_length=1)
    market: str = Field(min_length=1)
    commodity: str = Field(min_length=1)
    variety: str = Field(default="Other")
    grade: str = Field(default="FAQ")
    arrival_date: str = Field(min_length=1)  # e.g. "29/11/2026"
    min_price: float | None = Field(default=None)   # INR/quintal
    max_price: float | None = Field(default=None)   # INR/quintal
    modal_price: float | None = Field(default=None)  # INR/quintal


# ---------------------------------------------------------------------------
# Normalised (validated + converted) record ready for the optimizer
# ---------------------------------------------------------------------------


class NormalizedMandiPrice(BaseModel):
    """Validated, unit-converted mandi price record with full provenance.

    All original quintal values are preserved.  Normalised INR/kg values are
    computed deterministically and must never be treated as independent source
    observations.
    """

    # Provenance
    source_name: str = DATA_GOV_IN_SOURCE_NAME
    resource_id: str = DATA_GOV_IN_RESOURCE_ID
    source_identifier: str = DATA_GOV_IN_RESOURCE_ID
    source_endpoint: str = (
        "https://api.data.gov.in/resource/9ef84268-d588-465a-a308-a864a43d0070"
    )

    # Location (populated by normaliser from raw API records; may be empty
    # when reconstructed from DB rows where location is tracked via FK joins)
    state: str = Field(default="")
    district: str = Field(default="")
    agmarknet_market_name: str = Field(default="")
    market_id: str | None = Field(default=None)  # resolved from market_locations table

    # Commodity (may be empty when reconstructed from DB)
    agmarknet_commodity: str = Field(default="")
    variety: str = Field(default="Other")
    grade: str = Field(default="FAQ")
    crop_id: str | None = Field(default=None)      # resolved from CROP_TO_AGMARKNET_COMMODITIES
    commodity_mapping_status: CommodityMappingStatus = "unmatched"

    # Arrival date as recorded (original string), plus parsed date
    arrival_date_raw: str                           # e.g. "29/11/2026"
    arrival_date_iso: str                           # e.g. "2026-11-29"

    # Original prices in INR/quintal (preserved verbatim from API)
    min_price_inr_per_quintal: float | None = None
    max_price_inr_per_quintal: float | None = None
    modal_price_inr_per_quintal: float | None = None  # None for legacy rows whose raw source value was not stored

    # Normalised prices in INR/kg (computed: original / 100)
    min_price_inr_per_kg: float | None = None
    max_price_inr_per_kg: float | None = None
    modal_price_inr_per_kg: float                  # modal_price_inr_per_quintal / 100

    price_unit_raw: str = PRICE_UNIT_RAW
    price_unit_normalised: str = PRICE_UNIT_NORMALISED

    # Timestamps
    fetch_timestamp_utc: datetime

    # Status
    validation_status: PriceValidationStatus = "valid"
    freshness_status: PriceFreshnessStatus = "fresh"

    @model_validator(mode="after")
    def _check_price_bounds(self) -> NormalizedMandiPrice:
        modal = self.modal_price_inr_per_kg
        if modal <= 0.0:
            raise ValueError(
                f"modal_price_inr_per_kg must be > 0, got {modal}. "
                "Missing or zero modal prices must not be normalised."
            )
        if self.min_price_inr_per_kg is not None and self.min_price_inr_per_kg > modal:
            raise ValueError(
                f"min_price_inr_per_kg ({self.min_price_inr_per_kg}) "
                f"exceeds modal_price_inr_per_kg ({modal})."
            )
        if self.max_price_inr_per_kg is not None and self.max_price_inr_per_kg < modal:
            raise ValueError(
                f"max_price_inr_per_kg ({self.max_price_inr_per_kg}) "
                f"is less than modal_price_inr_per_kg ({modal})."
            )
        return self

    def to_audit_dict(self) -> dict[str, object]:
        """Return a serialisable snapshot for inclusion in optimizer audit trails."""
        return {
            "source_name": self.source_name,
            "resource_id": self.resource_id,
            "source_identifier": self.source_identifier,
            "source_endpoint": self.source_endpoint,
            "state": self.state,
            "district": self.district,
            "agmarknet_market_name": self.agmarknet_market_name,
            "market_id": self.market_id,
            "crop_id": self.crop_id,
            "agmarknet_commodity": self.agmarknet_commodity,
            "variety": self.variety,
            "grade": self.grade,
            "arrival_date_raw": self.arrival_date_raw,
            "arrival_date_iso": self.arrival_date_iso,
            "min_price_inr_per_quintal": self.min_price_inr_per_quintal,
            "modal_price_inr_per_quintal": self.modal_price_inr_per_quintal,
            "max_price_inr_per_quintal": self.max_price_inr_per_quintal,
            "min_price_inr_per_kg": self.min_price_inr_per_kg,
            "modal_price_inr_per_kg": self.modal_price_inr_per_kg,
            "max_price_inr_per_kg": self.max_price_inr_per_kg,
            "price_unit_raw": self.price_unit_raw,
            "price_unit_normalised": self.price_unit_normalised,
            "conversion_formula": "INR/kg = INR/quintal / 100",
            "fetch_timestamp_utc": self.fetch_timestamp_utc.isoformat(),
            "freshness_status": self.freshness_status,
            "validation_status": self.validation_status,
            "commodity_mapping_status": self.commodity_mapping_status,
        }
