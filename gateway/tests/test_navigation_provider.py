import base64
import time
from urllib.parse import urlsplit

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from lens_agent import navigation_provider as google

ORIGIN = {"latitude": 38.5, "longitude": -120.2}
DESTINATION = {"latitude": 43.252, "longitude": -126.453}


async def test_route_uses_google_walking_or_cycling_and_preserves_steps(monkeypatch):
    monkeypatch.setattr(google, "_google_key", lambda: "example-key")
    private_headers = {}

    async def routes(_http, method, url, product, **kwargs):
        assert (method, url) == ("POST", "https://routes.googleapis.com/directions/v2:computeRoutes")
        private_headers.update(kwargs["headers"])
        payload = kwargs["json"]
        assert payload["origin"] == {"location": {"latLng": ORIGIN}}
        assert payload["destination"] == {"placeId": "ChIJ-target"}
        assert payload["travelMode"] == "BICYCLE"
        assert payload["polylineQuality"] == "HIGH_QUALITY"
        return {"routes": [{
            "distanceMeters": 180,
            "duration": "40.5s",
            "warnings": ["Cycling coverage varies"],
            "legs": [{"steps": [{
                "distanceMeters": 180,
                "staticDuration": "39s",
                "polyline": {"encodedPolyline": "_p~iF~ps|U_ulLnnqC_mqNvxq" + chr(96) + "@"},
                "endLocation": {"latLng": DESTINATION},
                "navigationInstruction": {"maneuver": "TURN_RIGHT", "instructions": "Turn right"},
            }]}],
        }]}

    monkeypatch.setattr(google, "_request", routes)
    route = await google.compute_route(ORIGIN, {"place_id": "ChIJ-target"}, "cycling")
    assert route == {
        "distance_m": 180,
        "duration_s": 40.5,
        "destination": DESTINATION,
        "warnings": ["Cycling coverage varies"],
        "steps": [{
            "distance_m": 180,
            "duration_s": 39.0,
            "maneuver": "TURN_RIGHT",
            "instruction": "Turn right",
            "points": [ORIGIN, {"latitude": 40.7, "longitude": -120.95}, DESTINATION],
        }],
    }
    assert private_headers["X-Goog-Api-Key"] == "example-key"
    assert "routes.legs.steps.polyline.encodedPolyline" in private_headers["X-Goog-FieldMask"]


async def test_route_reports_missing_and_malformed_provider_routes(monkeypatch):
    monkeypatch.setattr(google, "_google_key", lambda: "example-key")
    response = {}

    async def routes(_http, method, url, product, **kwargs):
        assert kwargs["json"]["destination"] == {"address": "Example St"}
        assert kwargs["json"]["travelMode"] == "WALK"
        return response

    monkeypatch.setattr(google, "_request", routes)
    with pytest.raises(google.NavigationProviderError, match="no route"):
        await google.compute_route(ORIGIN, {"address": " Example St  "}, "walk")

    response["routes"] = [{"legs": [{"steps": [{"polyline": {"encodedPolyline": "?"}}]}]}]
    with pytest.raises(google.NavigationProviderError, match="invalid route geometry"):
        await google.compute_route(ORIGIN, {"address": "Example St"}, "walk")
    with pytest.raises(ValueError, match="walking or cycling"):
        await google.compute_route(ORIGIN, {"address": "Example St"}, "drive")
    with pytest.raises(ValueError, match="Place ID"):
        await google.compute_route(ORIGIN, {"place_id": "../unsafe"}, "walk")
    with pytest.raises(ValueError, match="coordinates"):
        await google.compute_route({"latitude": 100, "longitude": 0}, {"address": "Example St"}, "walk")


async def test_name_lookup_returns_only_bounded_choice_fields(monkeypatch):
    monkeypatch.setattr(google, "_google_key", lambda: "example-key")

    async def places(_http, method, url, product, **kwargs):
        assert (method, url) == ("POST", "https://places.googleapis.com/v1/places:searchText")
        payload = kwargs["json"]
        assert payload["textQuery"] == "Coffee"
        assert payload["locationBias"]["circle"]["center"] == ORIGIN
        assert payload["maxResultCount"] == 5
        return {"places": [{"id": f"ChIJ-{i}", "displayName": {"text": f"Cafe {i}"},
                            "formattedAddress": "1 Example St", "unused": "extra"}
                           for i in range(7)]}

    monkeypatch.setattr(google, "_request", places)
    candidates = await google.find_destinations(" Coffee ", ORIGIN)
    assert len(candidates) == 5
    assert candidates[0] == {"place_id": "ChIJ-0", "label": "Cafe 0", "address": "1 Example St"}


async def test_map_viewport_bounds_wrap_and_requests_attribution(monkeypatch):
    monkeypatch.setattr(google, "_google_key", lambda: "example-key")
    monkeypatch.setattr(google, "_tile_session", None)
    requests = []
    image = b"\x89PNG\r\n\x1a\nexample"

    async def tiles(_http, method, url, product, **kwargs):
        path = urlsplit(url).path
        requests.append(path)
        assert kwargs["params"]["key"] == "example-key"
        if path.endswith("createSession"):
            assert kwargs["json"]["imageFormat"] == "png"
            return {"session": "tile-session", "expiry": str(time.time() + 3600),
                    "tileWidth": 256, "tileHeight": 256}
        assert kwargs["params"]["session"] == "tile-session"
        if path.endswith("viewport"):
            assert kwargs["params"]["west"] > 170
            assert kwargs["params"]["east"] < -170
            return {"copyright": "Map data © Google, Example contributors"}
        assert kwargs["binary"]
        assert 0 <= int(path.split("/")[-2]) < 2 ** 16
        return image

    monkeypatch.setattr(google, "_request", tiles)
    view = await google.map_viewport({"latitude": 0, "longitude": 180}, 16)
    assert view["attribution"] == "Map data © Google, Example contributors"
    assert view["tile_size"] == 256 and view["zoom"] == 16
    assert len(view["tiles"]) == 4
    assert {tile["x"] for tile in view["tiles"]} == {65535, 65536}
    assert all(base64.b64decode(tile["data"]) == image for tile in view["tiles"])
    assert requests[:2] == ["/v1/createSession", "/tile/v1/viewport"]
    assert any("/2dtiles/16/0/" in path for path in requests)
    await google.map_viewport({"latitude": 0, "longitude": -180}, 16)
    assert requests.count("/v1/createSession") == 1


async def test_google_errors_do_not_echo_the_key_or_follow_redirects():
    async def denied(request):
        return web.json_response({"error": f"Invalid key {request.query['key']}"}, status=403)

    async def redirect(_request):
        raise web.HTTPFound("/denied?key=private-test-key")

    app = web.Application()
    app.router.add_get("/denied", denied)
    app.router.add_get("/redirect", redirect)
    async with TestServer(app) as server, aiohttp.ClientSession() as http:
        with pytest.raises(google.NavigationProviderError) as caught:
            await google._request(http, "GET", str(server.make_url("/denied")), "Google Map Tiles",
                                  params={"key": "private-test-key"})
        assert str(caught.value) == "Google Map Tiles HTTP 403"
        with pytest.raises(google.NavigationProviderError, match="HTTP 302"):
            await google._request(http, "GET", str(server.make_url("/redirect")), "Google Map Tiles")
