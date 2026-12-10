"""Device location explicitly requested through a tool and scoped to one turn."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TypedDict

import aiohttp


class Coordinates(TypedDict):
    latitude: float
    longitude: float


def coordinates(point: object) -> Coordinates | None:
    if not isinstance(point, dict):
        return None
    lat, lon = point.get("latitude"), point.get("longitude")
    if type(lat) not in (int, float) or type(lon) not in (int, float):
        return None
    if -90 <= lat <= 90 and -180 <= lon <= 180:
        return {"latitude": lat, "longitude": lon}
    return None


@dataclass
class LocationTurn:
    request: Callable[[], Awaitable[Coordinates | None]]
    point: Coordinates | None = None
    report: str | None = None


TURN: ContextVar[LocationTurn | None] = ContextVar("location_turn", default=None)


def current_position() -> Coordinates:
    turn = TURN.get()
    if turn is None or turn.point is None:
        raise ValueError("Call get_location first. If unavailable, ask for a city or landmark.")
    return turn.point


_COMPONENT_TYPES = {
    "city": ("locality",),
    "street": ("route",),
    "neighborhood": ("neighborhood", "sublocality", "sublocality_level_1", "sublocality_level_2",
                     "sublocality_level_3", "sublocality_level_4", "sublocality_level_5"),
}


async def reverse_place_name(
    http: aiohttp.ClientSession, point: Coordinates, key: str, language: str, detail: str,
) -> tuple[str, str] | None:
    component_types = _COMPONENT_TYPES[detail]
    params = {"location.latitude": point["latitude"], "location.longitude": point["longitude"],
              "languageCode": language}
    if detail == "city":
        params["types"] = "locality"
    try:
        async with http.get(
            "https://geocode.googleapis.com/v4/geocode/location",
            params=params,
            headers={"X-Goog-Api-Key": key, "X-Goog-FieldMask": "results.addressComponents"},
            timeout=aiohttp.ClientTimeout(total=1.4),
            allow_redirects=False,
        ) as response:
            if response.status != 200:
                return None
            data = await response.json()
    except (TimeoutError, aiohttp.ClientError, ValueError):
        return None
    results = data.get("results") if isinstance(data, dict) else None
    if not isinstance(results, list):
        return None
    names: dict[str, str] = {}
    for result in results:
        components = result.get("addressComponents") if isinstance(result, dict) else None
        if not isinstance(components, list):
            continue
        for component in components:
            if not isinstance(component, dict):
                continue
            name, kinds = component.get("longText"), component.get("types")
            if isinstance(name, str) and name.strip() and isinstance(kinds, list):
                for kind in component_types:
                    if kind in kinds:
                        names.setdefault(kind, name.strip())
    for kind in component_types:
        if kind in names:
            return ("sublocality" if kind.startswith("sublocality") else kind), names[kind]
    return None
