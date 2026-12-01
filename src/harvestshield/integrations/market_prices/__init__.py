"""Public exports for the market_prices integration package.

Architecture V2.1.4 — Milestone 5.
"""

from __future__ import annotations


from harvestshield.integrations.market_prices.agmarknet_v2_client import (
    AGMARKNET_V2_PRICE_UNIT,
    AGMARKNET_V2_SOURCE_NAME,
    AgmarknetV2Client,
    AgmarknetV2Market,
    AgmarknetV2PriceObservation,
)

from harvestshield.integrations.market_prices.data_gov_client import (
    DataGovClientConfig,
    DataGovMandiClient,
)
from harvestshield.integrations.market_prices.exceptions import (
    MarketPriceApiError,
    MarketPriceAuthError,
    MarketPriceError,
    MarketPriceRateLimitError,
    MarketPriceStaleError,
    MarketPriceTimeoutError,
    MarketPriceUnavailableError,
    MarketPriceValidationError,
)
from harvestshield.integrations.market_prices.models import (
    CROP_TO_AGMARKNET_COMMODITIES,
    DATA_GOV_IN_RESOURCE_ID,
    DATA_GOV_IN_SOURCE_NAME,
    NormalizedMandiPrice,
    RawMandiRecord,
)
from harvestshield.integrations.market_prices.normalizer import normalise_record
from harvestshield.integrations.market_prices.repository import MandiPriceRepository
from harvestshield.integrations.market_prices.service import MandiPriceService

__all__ = [
    # Exceptions
    "MarketPriceError",
    "MarketPriceApiError",
    "MarketPriceAuthError",
    "MarketPriceRateLimitError",
    "MarketPriceTimeoutError",
    "MarketPriceValidationError",
    "MarketPriceStaleError",
    "MarketPriceUnavailableError",
    # Models
    "RawMandiRecord",
    "NormalizedMandiPrice",
    "CROP_TO_AGMARKNET_COMMODITIES",
    "DATA_GOV_IN_RESOURCE_ID",
    "DATA_GOV_IN_SOURCE_NAME",
    # Client
    "AgmarknetV2Client",
    "AgmarknetV2Market",
    "AgmarknetV2PriceObservation",
    "AGMARKNET_V2_SOURCE_NAME",
    "AGMARKNET_V2_PRICE_UNIT",
    "DataGovClientConfig",
    "DataGovMandiClient",
    # Normalizer
    "normalise_record",
    # Repository
    "MandiPriceRepository",
    # Service
    "MandiPriceService",
]
