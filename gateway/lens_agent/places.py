"""Google Places lookup with device-scoped, one-turn presentation data."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
import math
import os

import aiohttp

from .storage import secret
from .device_location import coordinates, current_position


@dataclass
class PlacesTurn:
    publish: Callable[[dict], Awaitable[None]]
    hud: str = ""


TURN: ContextVar[PlacesTurn | None] = ContextVar("places_turn", default=None)


def distance_meters(start, end):
    lat1, lat2 = map(math.radians, (start["latitude"], end["latitude"]))
    delta_lon = math.radians(end["longitude"] - start["longitude"])
    a = math.sin((lat2-lat1)/2)**2 + math.cos(lat1)*math.cos(lat2)*math.sin(delta_lon/2)**2
    return round(12_742_000 * math.asin(math.sqrt(min(1, a))))


async def request_places(http, key, method, fields, payload):
    headers = {"X-Goog-Api-Key": key, "X-Goog-FieldMask": fields}
    async with http.post("https://places.googleapis.com/v1/places:" + method,
                         headers=headers, json=payload) as response:
        if response.status != 200:
            raise ValueError(f"Google Places HTTP {response.status}")
        return (await response.json()).get("places", [])


async def nearby(args):
    ctx = TURN.get()
    if ctx is None:
        raise ValueError("Place search is unavailable for this turn")
    key = secret("LENS_GOOGLE_PLACES_KEY")
    if not key:
        raise ValueError("尚未配置 Google Places 密钥 / Google Places key missing")
    category = args["category"]
    radius = args.get("radius_m", 1000)
    count = args.get("count", 3)
    if category not in ("cafe", "restaurant") or not 1 <= count <= 20 or not 1 <= radius <= 50000:
        raise ValueError("Expected cafe/restaurant, 1–20 places and a 1–50000 m radius")
    area = args.get("area", "").strip()
    use_current = args.get("use_current_location", False)
    if area and use_current:
        raise ValueError("Choose a named area or the current device location.")
    if not area and not use_current:
        raise ValueError("Specify an area, or call get_location and pass use_current_location=true.")
    center = current_position() if use_current else None
    language = os.getenv("LENS_AGENT_LOCALE", "zh")
    timeout = aiohttp.ClientTimeout(total=6)
    async with aiohttp.ClientSession(timeout=timeout) as http:
        if area:
            matches = await request_places(http, key, "searchText", "places.location",
                                          {"textQuery": area, "maxResultCount": 1, "languageCode": language})
            center = coordinates(matches[0].get("location")) if matches else None
        if not center:
            raise ValueError("请告诉我具体街区或地标。 Please specify a neighborhood or landmark.")
        places = await request_places(http, key, "searchNearby",
                                      "places.id,places.displayName,places.location,places.formattedAddress,places.attributions",
                                      {"includedTypes": [category], "rankPreference": "DISTANCE",
                                       "maxResultCount": count, "languageCode": language,
                                       "locationRestriction": {"circle": {"center": center, "radius": radius}}})
    rows = []
    for place in places[:count]:
        location = coordinates(place.get("location"))
        name = place.get("displayName", {}).get("text")
        if location and name:
            rows.append({"id": place.get("id", ""), "name": name, "address": place.get("formattedAddress", ""),
                         "location": location, "distance": distance_meters(center, location),
                         "providers": [a["provider"] for a in place.get("attributions", []) if a.get("provider")]})
    rows.sort(key=lambda item: item["distance"])
    await ctx.publish({"items": rows})
    lines = [f"{p['name']} · {p['distance']} m" for p in rows]
    providers = dict.fromkeys(a for p in rows for a in p["providers"])
    ctx.hud = "\n".join([*lines, "Google Maps", *providers]) if rows else ""
    return (f"Google Places returned {len(rows)} nearby results, sorted by straight-line distance. "
            "The device displays the results directly; do not invent names. "
            "If empty, offer to broaden the search.")
