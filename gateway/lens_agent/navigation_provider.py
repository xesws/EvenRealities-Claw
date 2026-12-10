"""Google Maps requests for Lens navigation. All provider credentials stay on the agent."""
from __future__ import annotations

import asyncio
import base64
import json
import math
import os
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, TypedDict

import aiohttp

from .device_location import Coordinates, coordinates
from .storage import secret

_ROUTES_URL = "https://routes.googleapis.com/directions/v2:computeRoutes"
_PLACES_URL = "https://places.googleapis.com/v1/places:searchText"
_TILES_HOST = "https://tile.googleapis.com"
_TILE_SIZE = 256
_VIEW_WIDTH = 256
_VIEW_HEIGHT = 128
_MERCATOR_LIMIT = 85.05112878
_MAX_JSON_BYTES = 1024 * 1024
_MAX_TILE_BYTES = 256 * 1024
_MAX_ROUTE_POINTS = 18000
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_ROUTE_FIELDS = ",".join((
    "routes.distanceMeters", "routes.duration", "routes.warnings",
    "routes.legs.steps.distanceMeters", "routes.legs.steps.staticDuration",
    "routes.legs.steps.navigationInstruction", "routes.legs.steps.polyline.encodedPolyline",
    "routes.legs.steps.startLocation", "routes.legs.steps.endLocation",
))
_TRAVEL_MODES = {
    "walk": "WALK", "walking": "WALK", "bike": "BICYCLE",
    "bicycle": "BICYCLE", "cycling": "BICYCLE",
}


class DestinationCandidate(TypedDict):
    place_id: str
    label: str
    address: str


class RouteStep(TypedDict):
    distance_m: int
    duration_s: float
    instruction: str
    maneuver: str
    points: list[Coordinates]


class NavigationRoute(TypedDict):
    distance_m: int
    duration_s: float
    steps: list[RouteStep]
    destination: Coordinates
    warnings: list[str]


class MapTile(TypedDict):
    x: int
    y: int
    data: str


class MapViewport(TypedDict):
    origin_x: int
    origin_y: int
    zoom: int
    tile_size: int
    attribution: str
    tiles: list[MapTile]


class NavigationProviderError(RuntimeError):
    """A provider error whose message is safe to return to the device."""


def _google_key() -> str:
    key = secret("LENS_GOOGLE_PLACES_KEY")
    if not key:
        raise NavigationProviderError("Google Maps API key is not configured")
    return key


def _language() -> str:
    return "zh-CN" if os.getenv("LENS_AGENT_LOCALE", "zh") == "zh" else "en-US"


def _point(value: Mapping[str, Any]) -> Coordinates:
    point = coordinates(dict(value)) if isinstance(value, Mapping) else None
    if not point:
        raise ValueError("Invalid navigation coordinates")
    return point


def _waypoint(destination: Mapping[str, Any]) -> dict[str, str]:
    if not isinstance(destination, Mapping):
        raise ValueError("Invalid navigation destination")
    if set(destination) == {"place_id"}:
        place_id = destination["place_id"]
        if isinstance(place_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,256}", place_id):
            return {"placeId": place_id}
    if set(destination) == {"address"}:
        address = destination["address"]
        if isinstance(address, str) and 1 <= len(address.strip()) <= 300:
            return {"address": address.strip()}
    raise ValueError("Destination must be a Place ID or address")


async def _request(
    http: aiohttp.ClientSession,
    method: str,
    url: str,
    product: str,
    *,
    binary: bool = False,
    **kwargs: Any,
) -> Any:
    limit = _MAX_TILE_BYTES if binary else _MAX_JSON_BYTES
    try:
        async with http.request(method, url, allow_redirects=False, **kwargs) as response:
            if response.status != 200:
                raise NavigationProviderError(f"{product} HTTP {response.status}")
            body = bytearray()
            async for chunk in response.content.iter_chunked(16384):
                body.extend(chunk)
                if len(body) > limit:
                    raise NavigationProviderError(f"{product} returned an oversized response")
            return bytes(body) if binary else json.loads(body)
    except asyncio.TimeoutError:
        raise NavigationProviderError(f"{product} timed out") from None
    except (aiohttp.ClientError, ValueError):
        raise NavigationProviderError(f"{product} response unavailable") from None


def _decode_polyline(encoded: str, limit: int) -> list[Coordinates]:
    """Decode Google's signed, delta-encoded E5 coordinates."""
    cursor = latitude = longitude = 0
    points: list[Coordinates] = []
    while cursor < len(encoded):
        deltas = []
        for _ in range(2):
            number = shift = 0
            while cursor < len(encoded):
                value = ord(encoded[cursor]) - 63
                cursor += 1
                if not 0 <= value <= 63 or shift > 30:
                    raise ValueError("Invalid polyline component")
                number |= (value & 31) << shift
                if value < 32:
                    break
                shift += 5
            else:
                raise ValueError("Truncated polyline component")
            deltas.append(~(number >> 1) if number & 1 else number >> 1)
        latitude += deltas[0]
        longitude += deltas[1]
        point = _point({"latitude": latitude / 100000, "longitude": longitude / 100000})
        points.append(point)
        if len(points) > limit:
            raise ValueError("Route exceeds point budget")
    if not points:
        raise ValueError("Empty route geometry")
    return points


def _duration(raw: str) -> float:
    if not isinstance(raw, str) or not raw.endswith("s"):
        raise ValueError("Invalid route duration")
    seconds = float(raw[:-1])
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError("Invalid route duration")
    return seconds


def _normalize_route(data: Any) -> NavigationRoute:
    if not isinstance(data, dict) or not data.get("routes"):
        raise NavigationProviderError("Google Routes found no route")
    try:
        route = data["routes"][0]
        steps: list[RouteStep] = []
        destination = None
        remaining_points = _MAX_ROUTE_POINTS
        for leg in route["legs"]:
            for step in leg["steps"]:
                end = coordinates(step.get("endLocation", {}).get("latLng"))
                encoded = step.get("polyline", {}).get("encodedPolyline")
                if encoded:
                    points = _decode_polyline(encoded, remaining_points)
                else:
                    start = coordinates(step.get("startLocation", {}).get("latLng"))
                    if start is None or end is None or remaining_points < 2:
                        raise ValueError("Missing route step endpoints")
                    points = [start, end]
                destination = end or points[-1]
                remaining_points -= len(points)
                instruction = step.get("navigationInstruction", {})
                steps.append({
                    "distance_m": max(0, int(step.get("distanceMeters", 0))),
                    "duration_s": _duration(step.get("staticDuration", "0s")),
                    "instruction": str(instruction.get("instructions", ""))[:320],
                    "maneuver": str(instruction.get("maneuver", "MANEUVER_UNSPECIFIED"))[:40],
                    "points": points,
                })
        if destination is None:
            raise ValueError("No route steps")
        return {
            "distance_m": max(0, int(route.get("distanceMeters", 0))),
            "duration_s": _duration(route.get("duration", "0s")),
            "steps": steps,
            "destination": destination,
            "warnings": [warning for warning in route.get("warnings", []) if isinstance(warning, str)],
        }
    except (AttributeError, KeyError, IndexError, OverflowError, TypeError, ValueError):
        raise NavigationProviderError("Google Routes returned invalid route geometry") from None


async def compute_route(
    origin: Mapping[str, Any], destination: Mapping[str, Any], mode: str
) -> NavigationRoute:
    """Fetch and validate a single walking or cycling route."""
    travel_mode = _TRAVEL_MODES.get(mode.lower()) if isinstance(mode, str) else None
    if not travel_mode:
        raise ValueError("Navigation mode must be walking or cycling")
    payload = {
        "origin": {"location": {"latLng": _point(origin)}},
        "destination": _waypoint(destination),
        "travelMode": travel_mode,
        "languageCode": _language(),
        "polylineQuality": "HIGH_QUALITY",
    }
    headers = {"X-Goog-Api-Key": _google_key(), "X-Goog-FieldMask": _ROUTE_FIELDS}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as http:
        response = await _request(http, "POST", _ROUTES_URL, "Google Routes", headers=headers, json=payload)
    return _normalize_route(response)


async def find_destinations(
    query: str, origin: Mapping[str, Any] | None = None
) -> list[DestinationCandidate]:
    """Return at most five selectable Google Places from a destination search."""
    if not isinstance(query, str) or not 1 <= len(query.strip()) <= 300:
        raise ValueError("Destination search requires a place name or address")
    payload: dict[str, Any] = {"textQuery": query.strip(), "maxResultCount": 5, "languageCode": _language()}
    if origin is not None:
        payload["locationBias"] = {"circle": {"center": _point(origin), "radius": 10000}}
    headers = {
        "X-Goog-Api-Key": _google_key(),
        "X-Goog-FieldMask": "places.id,places.displayName,places.formattedAddress",
    }
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=6)) as http:
        data = await _request(http, "POST", _PLACES_URL, "Google Places", headers=headers, json=payload)
    if not isinstance(data, dict) or not isinstance(data.get("places", []), list):
        raise NavigationProviderError("Google Places returned invalid destination results")
    results: list[DestinationCandidate] = []
    for item in data.get("places", [])[:5]:
        if not isinstance(item, dict) or not isinstance(item.get("displayName"), dict):
            continue
        name = item["displayName"].get("text")
        place_id = item.get("id")
        if isinstance(name, str) and name and isinstance(place_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,256}", place_id):
            address = item.get("formattedAddress")
            results.append({"place_id": place_id, "label": name[:160],
                            "address": address[:240] if isinstance(address, str) else ""})
    return results


@dataclass(frozen=True)
class _TileSession:
    token: str
    expiry: float
    signature: tuple[str, str, str]


_tile_session: _TileSession | None = None
_tile_session_lock = asyncio.Lock()


async def _map_session(http: aiohttp.ClientSession, key: str) -> str:
    global _tile_session
    region = os.getenv("LENS_GOOGLE_MAP_REGION", "US").strip().upper()
    if not re.fullmatch(r"[A-Z]{2}", region):
        raise ValueError("Google Maps region must be a two-letter region code")
    signature = (key, _language(), region)
    async with _tile_session_lock:
        if _tile_session and _tile_session.signature == signature and _tile_session.expiry > time.time() + 60:
            return _tile_session.token
        payload = {"mapType": "roadmap", "language": _language(), "region": region, "imageFormat": "png"}
        data = await _request(http, "POST", _TILES_HOST + "/v1/createSession", "Google Map Tiles",
                              params={"key": key}, json=payload)
        try:
            token = data["session"]
            expiry = float(data["expiry"])
            if not isinstance(token, str) or not token or not math.isfinite(expiry):
                raise ValueError("Invalid Map Tiles token")
            if data["tileWidth"] != _TILE_SIZE or data["tileHeight"] != _TILE_SIZE:
                raise ValueError("Unsupported tile size")
        except (KeyError, TypeError, ValueError):
            raise NavigationProviderError("Google Map Tiles returned an invalid session") from None
        _tile_session = _TileSession(token, expiry, signature)
        return token


def _world_pixels(point: Coordinates, world: int) -> tuple[float, float]:
    latitude = math.radians(max(-_MERCATOR_LIMIT, min(_MERCATOR_LIMIT, point["latitude"])))
    return (
        world * (point["longitude"] + 180) / 360,
        world * (1 - math.asinh(math.tan(latitude)) / math.pi) / 2,
    )


def _viewport_box(center: Coordinates, world: int) -> tuple[int, int, dict[str, float]]:
    px, py = _world_pixels(center, world)
    left = round(px - _VIEW_WIDTH / 2)
    top = max(0, min(world - _VIEW_HEIGHT, round(py - _VIEW_HEIGHT / 2)))

    def longitude(x: int) -> float:
        return (x % world) / world * 360 - 180

    def latitude(y: int) -> float:
        return math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / world))))

    return left, top, {
        "west": longitude(left), "east": longitude(left + _VIEW_WIDTH),
        "north": latitude(top), "south": latitude(top + _VIEW_HEIGHT),
    }


async def map_viewport(center: Mapping[str, Any], zoom: int) -> MapViewport:
    """Fetch only visible 256×256 PNG tiles and attribution for the HUD viewport."""
    if type(zoom) is not int or not 4 <= zoom <= 20:
        raise ValueError("Navigation map zoom must be between 4 and 20")
    point, key = _point(center), _google_key()
    tile_count = 1 << zoom
    world = tile_count * _TILE_SIZE
    origin_x, origin_y, bounds = _viewport_box(point, world)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=4)) as http:
        session = await _map_session(http, key)
        params = {"session": session, "key": key}
        data = await _request(http, "GET", _TILES_HOST + "/tile/v1/viewport", "Google Map Tiles attribution",
                              params={**params, **bounds, "zoom": zoom})
        attribution = data.get("copyright") if isinstance(data, dict) else None
        if not isinstance(attribution, str) or not attribution.strip():
            raise NavigationProviderError("Google Map Tiles attribution unavailable")

        async def tile(x: int, y: int) -> MapTile:
            url = f"{_TILES_HOST}/v1/2dtiles/{zoom}/{x % tile_count}/{y}"
            png = await _request(http, "GET", url, "Google Map Tiles", params=params, binary=True)
            if not png.startswith(_PNG_SIGNATURE):
                raise NavigationProviderError("Google Map Tiles returned an invalid image")
            return {"x": x, "y": y, "data": base64.b64encode(png).decode("ascii")}

        first_x, last_x = origin_x // _TILE_SIZE, (origin_x + _VIEW_WIDTH - 1) // _TILE_SIZE
        first_y, last_y = origin_y // _TILE_SIZE, (origin_y + _VIEW_HEIGHT - 1) // _TILE_SIZE
        tiles = await asyncio.gather(*(tile(x, y) for y in range(first_y, last_y + 1)
                                     for x in range(first_x, last_x + 1)))
    return {
        "tiles": tiles, "tile_size": _TILE_SIZE, "origin_x": origin_x, "origin_y": origin_y,
        "zoom": zoom, "attribution": attribution,
    }
