import asyncio
import json
from contextlib import asynccontextmanager

import pytest
from aiohttp.test_utils import TestClient, TestServer

from lens_agent import device_location, places, tools
from lens_agent.llm.base import LLMReply
from lens_agent.server import LensAgentServer
from lens_gateway.providers.lens import LensAgentClient
from lens_gateway.session import DeviceSession
from tests.test_device import make_config
from tests.test_session import FakeAsr, FakeClaw
from tests.test_personal_skills import Sequence, call


@pytest.fixture
def geocoder(monkeypatch):
    class Reply:
        status = 200
        results = []

        async def json(self):
            return {"results": self.results}

    reply = Reply()
    calls = []

    class GeocodingHttp:
        @asynccontextmanager
        async def get(self, url, *, params, headers, **kwargs):
            assert url == "https://geocode.googleapis.com/v4/geocode/location"
            assert headers["X-Goog-Api-Key"] == "fixture"
            assert headers["X-Goog-FieldMask"] == "results.addressComponents"
            calls.append(params)
            yield reply

    monkeypatch.setattr(tools, "_http", lambda: GeocodingHttp())
    monkeypatch.setenv("LENS_GOOGLE_PLACES_KEY", "fixture")
    monkeypatch.delenv("LENS_GOOGLE_PLACES_KEY_FILE", raising=False)
    return reply, calls


@pytest.mark.parametrize("geocoding_status", [None, 200, 403])
async def test_same_device_fix_and_delivery_over_real_agent_rpc(tmp_path, monkeypatch, geocoder, geocoding_status):
    monkeypatch.setenv("LENS_AGENT_MODE", "personal")
    monkeypatch.setenv("LENS_SKILLS_DIR", str(tmp_path / "skills"))
    point = {"latitude": 38., "longitude": -122.}
    geocoding, geocoding_calls = geocoder
    if geocoding_status is not None:
        geocoding.status = geocoding_status
    geocoding.results = [{"addressComponents": [{"longText": "Main Street", "types": ["route"]}]}]
    location = call("get_location", detail="street") if geocoding_status is not None else call("get_location")
    street = "Main Street" if geocoding_status == 200 else tools._t("未能核实附近街道名", "Nearby street could not be verified")

    async def fake_search(http, key, method, fields, body):
        assert method == "searchNearby"
        assert body["locationRestriction"]["circle"] == {"center": point, "radius": 1000}
        assert body["maxResultCount"] == 3 and body["includedTypes"] == ["cafe"]
        return [{"displayName": {"text": "Fixture Coffee"}, "location": point, "formattedAddress": "A St"}]
    monkeypatch.setattr(places, "request_places", fake_search)
    llm = Sequence(location, call("places_nearby", category="cafe", use_current_location=True),
                   LLMReply(text=street if geocoding_status is not None else "已显示"))
    server = LensAgentServer(llm)
    cfg = make_config()
    async with TestServer(server.build_app()) as backend:
        cfg.agent.url = str(backend.make_url("/")).replace("http:", "ws:")
        provider = LensAgentClient(cfg.agent)
        try:
            device = DeviceSession("A", cfg, FakeAsr(), provider)
            other = DeviceSession("B", cfg, FakeAsr(), provider)
            messages = []
            async def send(obj):
                messages.append(obj)
                if obj.get("cmd") == "location":
                    await other.handle_text({"type":"cmd_result","id":obj["id"],"ok":True,"data":{}})
                    await device.handle_text({"type":"cmd_result","id":obj["id"],"ok":True,"data":point})
            device.attach(send)
            async def locate(key):
                assert key == "lens:A"
                return await device.request_location()
            async def publish(key, items):
                assert key == "lens:A"
                await device.show_places(items)
            provider.on_location = locate
            provider.on_places = publish
            final = asyncio.get_running_loop().create_future()
            async def reply(kind, text, extra):
                if kind == "final":
                    final.set_result(text)
            request = "我在哪条街？顺便找附近的咖啡厅。" if geocoding_status is not None else "附近的咖啡厅"
            await provider.chat_send("lens:A", request, reply)
            result = await asyncio.wait_for(final, 5)
            assert "Fixture Coffee · 0 m" in result
            if geocoding_status is None:
                assert not geocoding_calls
            else:
                assert street in result
                assert street in json.dumps(llm.calls[-1][0], ensure_ascii=False)
                assert len(geocoding_calls) == 1 and "types" not in geocoding_calls[0]
            assert any(m.get("type") == "places" and m["items"] and m["items"][0]["address"] == "A St" for m in messages)
            assert "Fixture Coffee" not in json.dumps(llm.calls[-1][0])
            assert "-122.0" not in json.dumps(llm.calls[-1][0])
            assert sum(m.get("cmd") == "location" for m in messages) == 1
            device.detach()
        finally:
            await provider.close()


async def test_place_failures_and_landmark(tmp_path, monkeypatch):
    monkeypatch.delenv("LENS_GOOGLE_PLACES_KEY_FILE", raising=False)
    monkeypatch.delenv("LENS_GOOGLE_PLACES_KEY", raising=False)
    async def denied():
        return None
    emitted = []
    async def publish(data):
        emitted.append(data)
    token = places.TURN.set(places.PlacesTurn(publish))
    fix_token = device_location.TURN.set(device_location.LocationTurn(denied))
    try:
        with pytest.raises(ValueError, match="key missing"):
            await places.nearby({"category":"cafe"})
        monkeypatch.setenv("LENS_GOOGLE_PLACES_KEY", "fixture")
        with pytest.raises(ValueError, match="get_location"):
            await places.nearby({"category": "cafe", "use_current_location": True})
        denied_result = await tools.invoke("get_location", "location", "{}")
        assert not denied_result.ok
        visited = []
        async def search(http, key, method, fields, body):
            visited.append(method)
            if method == "searchText":
                return [{"location":{"latitude":1.0,"longitude":2.0}}]
            return []
        monkeypatch.setattr(places, "request_places", search)
        result = await places.nearby({"category":"restaurant","area":"The Ferry Building"})
        assert visited == ["searchText","searchNearby"] and "0 nearby" in result
        assert emitted == [{"items":[]}]
    finally:
        places.TURN.reset(token)
        device_location.TURN.reset(fix_token)


async def test_provider_rejects_invalid_key_and_reports_timeout(monkeypatch):
    import aiohttp
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    async def denied(request):
        assert request.headers['X-Goog-Api-Key'] == 'fixture'
        assert request.headers['X-Goog-FieldMask'] == 'places.location'
        assert (await request.json())['textQuery'] == 'Downtown'
        return web.json_response({}, status=403)

    app = web.Application()
    app.router.add_post('/v1/places:searchText', denied)
    async with TestServer(app) as endpoint, aiohttp.ClientSession() as http:
        class LocalTransport:
            def post(self, url, **kwargs):
                assert url == 'https://places.googleapis.com/v1/places:searchText'
                return http.post(endpoint.make_url('/v1/places:searchText'), **kwargs)

        with pytest.raises(ValueError, match='403'):
            await places.request_places(LocalTransport(), 'fixture', 'searchText', 'places.location',
                                        {'textQuery': 'Downtown'})

    async def timeout(*args):
        raise TimeoutError()

    async def locate():
        return {'latitude': 0, 'longitude': 0}

    async def publish(_):
        pytest.fail('A failed query must not publish map results')

    monkeypatch.setattr(places, 'request_places', timeout)
    monkeypatch.setenv('LENS_GOOGLE_PLACES_KEY', 'fixture')
    monkeypatch.delenv('LENS_GOOGLE_PLACES_KEY_FILE', raising=False)
    token = places.TURN.set(places.PlacesTurn(publish))
    fix_token = device_location.TURN.set(device_location.LocationTurn(locate))
    try:
        assert (await tools.invoke("get_location", "location", "{}")).ok
        failed = await tools.invoke("places_nearby", "t", '{"category":"cafe","use_current_location":true}')
        assert not failed.ok and ('超时' in failed.content or 'timed out' in failed.content)
    finally:
        places.TURN.reset(token)
        device_location.TURN.reset(fix_token)


async def test_weather_consumes_fix_without_requesting_it(monkeypatch):
    from contextlib import asynccontextmanager

    device_requests = []
    forecasts = []
    point = {"latitude": 37.75, "longitude": -122.4}
    atlanta = {"latitude": 33.75, "longitude": -84.39, "name": "Atlanta", "country": "United States"}
    monkeypatch.setitem(tools._GEO_CACHE, "atlanta", atlanta)

    class WeatherResponse:
        async def json(self):
            return {"current": {"temperature_2m": 19}}

    class WeatherHttp:
        @asynccontextmanager
        async def get(self, url, *, params):
            assert url == tools._FORECAST_URL
            forecasts.append((params["latitude"], params["longitude"]))
            yield WeatherResponse()

    monkeypatch.setattr(tools, "_http", lambda: WeatherHttp())

    async def locate():
        device_requests.append(True)
        return point

    token = device_location.TURN.set(device_location.LocationTurn(locate))
    try:
        def current_weather():
            return tools.invoke("weather", "weather", '{"use_current_location":true}')

        assert not (await current_weather()).ok
        city = await tools.invoke("weather", "weather", '{"location":"Atlanta"}')
        assert city.ok and "Atlanta" in city.content
        assert not device_requests
        assert (await tools.invoke("get_location", "location", "{}")).ok
        assert (await current_weather()).ok
        assert device_requests == [True]
        assert forecasts == [(33.75, -84.39), (37.75, -122.4)]
    finally:
        device_location.TURN.reset(token)

    assert not (await current_weather()).ok


async def test_location_details_are_requested_explicitly_and_survive_city_denial(geocoder):
    point = {"latitude": 37.7955, "longitude": -122.3937}
    requests = []

    async def locate():
        requests.append(True)
        return point

    response, lookups = geocoder
    response.results = [{"addressComponents": [
        {"longText": "California", "types": ["administrative_area_level_1"]},
        {"longText": "San Francisco", "types": ["locality"]},
    ]}]
    token = device_location.TURN.set(device_location.LocationTurn(locate))

    async def locate_with(args):
        result = await tools.invoke("get_location", "location", json.dumps(args))
        assert result.ok
        return result.content

    try:
        status = await locate_with({})
        assert "37.79550" not in status
        coordinates = await locate_with({"detail": "coordinates"})
        assert "37.79550, -122.39370" in coordinates
        assert not lookups

        city = await locate_with({"detail": "city"})
        assert "San Francisco" in city and "37.79550" not in city
        response.status = 403
        denied = await locate_with({"detail": "both"})
        assert "37.79550, -122.39370" in denied and "San Francisco" not in denied
        assert "未能核实城市名" in denied or "City could not be verified" in denied
        assert requests == [True]
        assert [(p["types"], p["location.latitude"], p["location.longitude"]) for p in lookups] == [
            ("locality", 37.7955, -122.3937),
        ] * 2
    finally:
        device_location.TURN.reset(token)


async def test_location_report_does_not_ask_model_to_infer_city(tmp_path, monkeypatch):
    monkeypatch.setenv("LENS_AGENT_MODE", "personal")
    monkeypatch.setenv("LENS_SKILLS_DIR", str(tmp_path / "skills"))
    monkeypatch.delenv("LENS_GOOGLE_PLACES_KEY", raising=False)
    monkeypatch.delenv("LENS_GOOGLE_PLACES_KEY_FILE", raising=False)
    model = Sequence(call("get_location", detail="both", report_only=True))
    agent = LensAgentServer(model)
    cfg = make_config()
    async with TestServer(agent.build_app()) as backend:
        cfg.agent.url = str(backend.make_url("/")).replace("http:", "ws:")
        provider = LensAgentClient(cfg.agent)
        try:
            async def locate(_key):
                return {"latitude": 37.7955, "longitude": -122.3937}

            final = asyncio.get_running_loop().create_future()

            async def reply(kind, text, extra):
                if kind == "final":
                    final.set_result(text)

            provider.on_location = locate
            await provider.chat_send("lens:fixture", "我现在在哪个城市？给我经纬度。", reply)
            result = await asyncio.wait_for(final, 5)
            assert "37.79550, -122.39370" in result
            assert "未能核实城市名" in result or "City could not be verified" in result
            assert len(model.calls) == 1
        finally:
            await provider.close()


@pytest.mark.parametrize(("detail", "components", "expected"), [
    ("street", [("10", "street_number"), ("Main Street", "route")], ("附近街道：Main Street", "Nearby street: Main Street")),
    ("neighborhood", [("Wider Area", "sublocality"), ("Old Town", "neighborhood")],
     ("街区：Old Town", "Neighborhood: Old Town")),
    ("neighborhood", [("Wider Area", "sublocality_level_1")], ("片区：Wider Area", "Area: Wider Area")),
    ("street", [("San Francisco", "locality")], ("未能核实附近街道名。", "Nearby street could not be verified.")),
    ("neighborhood", [], ("未能核实街区或片区名。", "Neighborhood or area could not be verified.")),
])
async def test_location_tool_reports_only_requested_detail(geocoder, detail, components, expected):
    response, lookups = geocoder
    response.results = [{"types": ["point_of_interest"], "addressComponents": [{"longText": name, "types": [kind]}]}
                        for name, kind in components]

    async def locate():
        return {"latitude": 37.7955, "longitude": -122.3937}

    turn = device_location.LocationTurn(locate)
    token = device_location.TURN.set(turn)
    try:
        result = await tools.invoke("get_location", "location", json.dumps({"detail": detail, "report_only": True}))
        assert result.ok
        assert turn.report == tools._t(*expected)
        assert len(lookups) == 1 and "types" not in lookups[0]
    finally:
        device_location.TURN.reset(token)
