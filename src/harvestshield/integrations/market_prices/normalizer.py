"""Validation and normalisation of raw AGMARKNET records.

Architecture V2.1.4 — Milestone 5.

Responsibilities
----------------
1. Parse the arrival_date string from data.gov.in (DD/MM/YYYY) → ISO 8601.
2. Validate price bounds (positive, min ≤ modal ≤ max).
3. Convert INR/quintal → INR/kg (÷ 100) with explicit labelling.
4. Resolve commodity name → crop_id using the canonical mapping.
5. Build a NormalizedMandiPrice with full provenance fields.

What this module does NOT do
----------------------------
- It does not round any prices; full precision is preserved throughout.
- It does not substitute zero for missing values.
- It does not guess crop_id when the commodity is unmatched.
"""

from __future__ import annotations

from datetime import datetime, timezone
import math
from typing import Literal

from harvestshield.integrations.market_prices.exceptions import MarketPriceValidationError
from harvestshield.integrations.market_prices.models import (
    AGMARKNET_TO_CROP_IDS,
    QUINTAL_TO_KG_DIVISOR,
    CommodityMappingStatus,
    NormalizedMandiPrice,
    PriceValidationStatus,
    RawMandiRecord,
)

# Accepted date formats from data.gov.in (most common first)
_ARRIVAL_DATE_FORMATS: tuple[str, ...] = (
    "%d/%m/%Y",   # 29/11/2026  (most common on data.gov.in)
    "%Y-%m-%d",   # 2026-11-29
    "%d-%m-%Y",   # 29-11-2026
    "%d-%b-%Y",   # 29-Nov-2026
)


def _parse_arrival_date(raw: str) -> str:
    """Parse a data.gov.in arrival_date string to ISO 8601 (YYYY-MM-DD).

    Raises MarketPriceValidationError on unrecognised format.
    """
    cleaned = raw.strip()
    for fmt in _ARRIVAL_DATE_FORMATS:
        try:
            dt = datetime.strptime(cleaned, fmt)
            return dt.strftime("%Y-%m-%d")
        except ValueError:
            continue
    raise MarketPriceValidationError(
        f"Cannot parse arrival_date {raw!r}. "
        f"Accepted formats: {', '.join(_ARRIVAL_DATE_FORMATS)}."
    )


def _validate_prices(
    *,
    min_q: float | None,
    modal_q: float,
    max_q: float | None,
) -> PriceValidationStatus:
    """Return the validation status for the INR/quintal price triple.

    Zero modal price is explicitly rejected — it must not be treated as
    "free" produce.  Missing min/max are permitted (data.gov.in sometimes
    omits them).
    """
    if not math.isfinite(modal_q) or (min_q is not None and not math.isfinite(min_q)) or (max_q is not None and not math.isfinite(max_q)):
        return "non_finite_price"
    if modal_q <= 0.0:
        return "zero_modal_price"
    if min_q is not None and min_q < 0.0:
        return "negative_price"
    if max_q is not None and max_q < 0.0:
        return "negative_price"
    if min_q is not None and min_q > modal_q:
        return "price_range_violated"
    if max_q is not None and max_q < modal_q:
        return "price_range_violated"
    return "valid"


def _resolve_commodity_mapping(
    agmarknet_commodity: str,
) -> tuple[str | None, CommodityMappingStatus]:
    """Return (crop_id, mapping_status) for an AGMARKNET commodity name.

    - ``matched``   — exactly one crop_id found.
    - ``ambiguous`` — multiple crop_ids share this commodity (e.g. "Tomato").
    - ``unmatched`` — no crop_id registered for this commodity.

    When ambiguous, None is returned for crop_id; callers must handle
    disambiguation externally (e.g. by specifying crop_id explicitly).
    """
    candidates = AGMARKNET_TO_CROP_IDS.get(agmarknet_commodity, [])
    if not candidates:
        return None, "unmatched"
    if len(candidates) == 1:
        return candidates[0], "matched"
    # Multiple crop_ids for the same commodity (e.g. tomato_firm_ripe and
    # tomato_mature_green both map to "Tomato").
    return None, "ambiguous"


def normalise_record(
    raw: RawMandiRecord,
    *,
    fetch_timestamp_utc: datetime | None = None,
    target_crop_id: str | None = None,
    market_id: str | None = None,
) -> NormalizedMandiPrice | None:
    """Convert a RawMandiRecord to a NormalizedMandiPrice.

    Parameters
    ----------
    raw:
        The raw API record to normalise.
    fetch_timestamp_utc:
        When the API request was made (UTC); defaults to now if not supplied.
    target_crop_id:
        When fetching for a specific crop, pass its id here to bypass
        ambiguity resolution and set commodity_mapping_status = "matched".
    market_id:
        The HarvestShield market_id resolved from market_locations for this
        mandi, if already known.

    Returns
    -------
    NormalizedMandiPrice | None
        None if validation fails (e.g. zero/missing modal price).
        Callers should log the rejection reason separately.
    """
    if fetch_timestamp_utc is None:
        fetch_timestamp_utc = datetime.now(tz=timezone.utc)
    if fetch_timestamp_utc.tzinfo is None:
        fetch_timestamp_utc = fetch_timestamp_utc.replace(tzinfo=timezone.utc)

    modal_q = raw.modal_price
    if modal_q is None:
        return None  # modal_price is required

    validation_status = _validate_prices(
        min_q=raw.min_price,
        modal_q=modal_q,
        max_q=raw.max_price,
    )
    if validation_status != "valid":
        # Return a record with invalid status so the caller can log it,
        # but do not raise — invalid records must not silently succeed.
        # We still return None here: a price that fails validation must
        # not enter the database as a usable price.
        return None

    # Parse arrival date
    try:
        arrival_date_iso = _parse_arrival_date(raw.arrival_date)
    except MarketPriceValidationError:
        return None

    # Convert INR/quintal → INR/kg (explicit, labelled)
    modal_kg = modal_q / QUINTAL_TO_KG_DIVISOR
    min_kg = raw.min_price / QUINTAL_TO_KG_DIVISOR if raw.min_price is not None else None
    max_kg = raw.max_price / QUINTAL_TO_KG_DIVISOR if raw.max_price is not None else None

    # Commodity mapping
    if target_crop_id is not None:
        crop_id = target_crop_id
        mapping_status: CommodityMappingStatus = "matched"
    else:
        crop_id, mapping_status = _resolve_commodity_mapping(raw.commodity)

    return NormalizedMandiPrice(
        state=raw.state,
        district=raw.district,
        agmarknet_market_name=raw.market,
        market_id=market_id,
        agmarknet_commodity=raw.commodity,
        variety=raw.variety,
        grade=raw.grade,
        crop_id=crop_id,
        commodity_mapping_status=mapping_status,
        arrival_date_raw=raw.arrival_date,
        arrival_date_iso=arrival_date_iso,
        min_price_inr_per_quintal=raw.min_price,
        max_price_inr_per_quintal=raw.max_price,
        modal_price_inr_per_quintal=modal_q,
        min_price_inr_per_kg=min_kg,
        max_price_inr_per_kg=max_kg,
        modal_price_inr_per_kg=modal_kg,
        fetch_timestamp_utc=fetch_timestamp_utc,
        validation_status=validation_status,
        freshness_status="fresh",  # set by repository after DB insertion
    )
