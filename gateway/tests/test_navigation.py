import asyncio
from collections.abc import Callable

import pytest

from lens_gateway import navigation

START = {"latitude": 37.7, "longitude": -122.4}
TURN = {"latitude": 37.701, "longitude": -122.4}
END = {"latitude": 37.701, "longitude": -122.399}
DESTINATION = {"place_id": "cafe-1"}


def route(start=START):
    return {"distance_m": 199, "duration_s": 145, "destination": END, "warnings": ["Walking route"],
            "steps": [{"distance_m": 111, "duration_s": 80, "points": [start, TURN],
                       "maneuver": "STRAIGHT", "instruction": "Head north"},
                      {"distance_m": 88, "duration_s": 65, "points": [TURN, END],
                       "maneuver": "TURN_RIGHT", "instruction": "Turn right"}]}


class Clock:
    now = 100.0

    def tick(self, seconds=1):
        self.now += seconds

    def fix(self, point):
        return {**point, "accuracy": 3.0, "timestamp": self.timestamp() * 1000}

    def timestamp(self):
        return 1_800_000_000 + self.now


class Harness:
    def __init__(self):
        self.packets = []
        self.routes = []
        self.tiles = []
        self.release_route = asyncio.Event()
        self.release_route.set()
        self.nav = navigation.Navigation(send=self.send, compute=self.compute, tiles=self.map_view)

    async def send(self, packet):
        self.packets.append(packet)

    async def compute(self, origin, destination, mode):
        self.routes.append((origin, destination, mode))
        await self.release_route.wait()
        return route(origin)

    async def map_view(self, center, zoom):
        self.tiles.append((center, zoom))
        return {"tiles": [], "zoom": zoom, "attribution": "Google Maps"}

    async def until(self, predicate: Callable, seconds=1):
        async with asyncio.timeout(seconds):
            while not predicate():
                await asyncio.sleep(0)


@pytest.fixture
async def harness(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(navigation, "time", clock.timestamp)
    monkeypatch.setattr(navigation, "monotonic", lambda: clock.now)
    fixture = Harness()
    try:
        yield fixture, clock
    finally:
        await fixture.nav.stop()


async def test_tracks_route_turn_arrival_and_releases_phone(harness):
    h, clock = harness
    nav = h.nav
    await nav.start(DESTINATION, "Cafe 1", "walk")
    nav_id = nav.navigation_id
    assert nav_id
    assert h.packets[-1] == {"type": "navigation_tracking", "navigationId": nav_id, "active": True}
    await nav.location("other", clock.fix(START))
    await nav.location(nav_id, {**clock.fix(START), "accuracy": 80})
    await nav.location(nav_id, {**clock.fix(START), "timestamp": 100})
    assert not h.routes

    await nav.location(nav_id, clock.fix(START))
    await h.until(lambda: h.packets[-1]["type"] == "navigation_map")
    assert h.routes == [(START, DESTINATION, "walk")]
    assert h.packets[-1]["routeRevision"] == 1
    assert h.packets[-1]["map"]["zoom"] == 17
    assert nav.last_state["path"] == [START, TURN, END]
    assert nav.last_state["warnings"] == ["Walking route"]

    clock.tick(5)
    near_turn = {"latitude": 37.7003, "longitude": -122.4}
    await nav.location(nav_id, clock.fix(near_turn))
    assert nav.last_state["stepIndex"] == 0
    assert nav.last_state["maneuver"] == "TURN_RIGHT"
    assert nav.last_state["turnPosition"] == TURN
    assert 70 < nav.last_state["distance_m"] < 90

    clock.tick(15)
    after_turn = {"latitude": 37.701, "longitude": -122.3998}
    await nav.location(nav_id, clock.fix(after_turn))
    assert nav.last_state["stepIndex"] == 1
    assert nav.last_state["remaining_m"] < 88

    clock.tick(13)
    await nav.location(nav_id, clock.fix(END))
    assert nav.active
    clock.tick()
    await nav.location(nav_id, clock.fix(END))
    assert not nav.active
    assert h.packets[-2] == {"type": "navigation_tracking", "navigationId": nav_id, "active": False}
    assert h.packets[-1]["status"] == "arrived"
    assert "position" not in h.packets[-1]


async def test_reroutes_only_on_three_deviations_and_coalesces_samples(harness):
    h, clock = harness
    nav = h.nav
    await nav.start(DESTINATION, "Cafe 1", "bicycle")
    nav_id = nav.navigation_id
    await nav.location(nav_id, clock.fix(START))
    await h.until(lambda: nav.last_state["status"] == "active")

    far = {"latitude": 37.701, "longitude": -122.403}
    clock.tick(31)
    await nav.location(nav_id, clock.fix(far))
    assert nav.last_state["status"] == "waiting"
    clock.tick()
    await nav.location(nav_id, clock.fix(START))
    assert nav.last_state["status"] == "active"
    assert len(h.routes) == 1

    h.release_route.clear()
    for _ in range(3):
        clock.tick()
        await nav.location(nav_id, clock.fix(far))
    await h.until(lambda: len(h.routes) == 2)
    assert nav.last_state["status"] == "rerouting"
    clock.tick()
    await nav.location(nav_id, clock.fix(far))
    assert len(h.routes) == 2
    h.release_route.set()
    await h.until(lambda: nav.last_state["routeRevision"] == 2)
    assert nav.last_state["status"] == "active"
    assert len(h.routes) == 2


async def test_reconnect_requires_fresh_fix_and_permission_failure_ends_navigation(harness):
    h, clock = harness
    nav = h.nav
    await nav.start(DESTINATION, "Cafe 1", "walk")
    nav_id = nav.navigation_id
    old = clock.fix(START)
    await nav.location(nav_id, old)
    await h.until(lambda: nav.last_state["status"] == "active")
    await nav.detach()
    assert nav.last_state["status"] == "waiting"
    assert "position" not in nav.last_state
    await nav.attach()
    assert h.packets[-1]["active"]
    await nav.location(nav_id, old)
    assert nav.last_state["status"] == "waiting"
    clock.tick(2)
    await nav.location(nav_id, clock.fix(START))
    assert nav.last_state["status"] == "active"
    await nav.tracking_result("unrelated", False)
    assert nav.active
    await nav.tracking_result(nav_id, False)
    assert not nav.active
    assert nav.last_state["reason"] == "location_unavailable"


async def test_unavailable_map_preserves_text_navigation_and_bad_fix_pauses(harness):
    h, clock = harness
    nav = h.nav

    async def unavailable(*_):
        raise RuntimeError("unavailable")

    nav._tiles = unavailable
    await nav.start(DESTINATION, "Cafe 1", "walk")
    nav_id = nav.navigation_id
    await nav.location(nav_id, clock.fix(START))
    await h.until(lambda: h.packets[-1]["type"] == "navigation_map")
    assert h.packets[-1]["map"] is None
    assert nav.last_state["status"] == "active"

    clock.tick()
    await nav.location(nav_id, {**clock.fix(START), "accuracy": 100})
    assert nav.last_state["status"] == "waiting"
    assert "position" not in nav.last_state
    clock.tick()
    await nav.location(nav_id, clock.fix(START))
    assert nav.last_state["status"] == "active"
