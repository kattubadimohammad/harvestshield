"""Distance and transit-time estimation helpers (explicitly labelled as proxies)."""

from __future__ import annotations

import math

EARTH_RADIUS_KM = 6371.0088


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Compute great-circle distance in kilometers between two WGS84 coordinates."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lam = math.radians(lon2 - lon1)

    a = math.sin(d_phi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * (math.sin(d_lam / 2.0) ** 2)
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))
    return EARTH_RADIUS_KM * c


def estimate_road_distance_km(
    *,
    lat1: float,
    lon1: float,
    lat2: float,
    lon2: float,
    road_tortuosity_factor: float,
) -> float:
    """Estimate road distance as Haversine great-circle distance * tortuosity factor."""
    if road_tortuosity_factor < 1.0:
        raise ValueError(f"road_tortuosity_factor must be >= 1.0, got {road_tortuosity_factor}")
    return haversine_km(lat1, lon1, lat2, lon2) * road_tortuosity_factor


def estimate_transit_hours(
    *,
    est_road_distance_km: float,
    avg_speed_kmh: float,
    transit_buffer_hours: float,
) -> float:
    """Estimate road transit hours from estimated road distance, average speed, and buffer."""
    if est_road_distance_km < 0.0:
        raise ValueError(f"est_road_distance_km must be >= 0, got {est_road_distance_km}")
    if avg_speed_kmh <= 0.0:
        raise ValueError(f"avg_speed_kmh must be > 0, got {avg_speed_kmh}")
    if transit_buffer_hours < 0.0:
        raise ValueError(f"transit_buffer_hours must be >= 0, got {transit_buffer_hours}")
    return (est_road_distance_km / avg_speed_kmh) + transit_buffer_hours
