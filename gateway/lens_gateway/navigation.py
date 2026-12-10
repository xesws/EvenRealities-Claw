"""Per-device navigation and route progress, independent of chat turns."""

from __future__ import annotations

import asyncio
import logging
import math
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from time import monotonic, time

from lens_agent.device_location import Coordinates, coordinates

log = logging.getLogger(__name__)

Send = Callable[[dict], Awaitable[None]]
Compute = Callable[[Coordinates, dict, str], Awaitable[dict]]
Tiles = Callable[[Coordinates, int], Awaitable[dict]]
MAX_ACCURACY_M = 35
FIX_TTL_S = 10
RECONNECT_TTL_S = 120
INITIAL_FIX_TIMEOUT_S = 30
REROUTE_COOLDOWN_S = 30
TERMINAL_STATES = ("stopped", "error", "arrived")


@dataclass(frozen=True)
class _Fix:
    point: Coordinates
    accuracy: float
    timestamp: float

    @classmethod
    def parse(cls, sample: dict) -> _Fix | None:
        point = coordinates(sample)
        if point is None:
            return None
        accuracy = sample.get("accuracy")
        stamp = sample.get("timestamp")
        if type(accuracy) not in (int, float) or not 0 <= accuracy <= MAX_ACCURACY_M:
            return None
        if type(stamp) not in (int, float) or not 0 < stamp < 100_000_000_000_000:
            return None
        if stamp > 10_000_000_000:  # Browser timestamps are milliseconds. Some native bridges use seconds.
            stamp /= 1000
        age = time() - stamp
        if -5 <= age <= FIX_TTL_S:
            return cls(point, accuracy, stamp)
        return None


@dataclass(frozen=True)
class _Step:
    distance: float
    duration: float
    instruction: str
    maneuver: str
    points: tuple[Coordinates, ...]
    offsets: tuple[float, ...]


@dataclass(frozen=True)
class _Route:
    steps: tuple[_Step, ...]
    destination: Coordinates
    warnings: tuple[str, ...]
    path: tuple[Coordinates, ...]

    @classmethod
    def parse(cls, raw: dict) -> _Route:
        steps = []
        path = []
        for item in raw.get("steps", ()):
            points = tuple(point for value in item["points"] if (point := coordinates(value)) is not None)
            if len(points) < 2:
                continue
            offsets = [0.0]
            for begin, end in zip(points, points[1:]):
                offsets.append(offsets[-1] + _distance(begin, end))
            if offsets[-1] <= 0:
                continue
            distance = item["distance_m"]
            duration = item["duration_s"]
            if not math.isfinite(distance) or distance < 0 or not math.isfinite(duration) or duration < 0:
                raise ValueError("Invalid route step")
            steps.append(_Step(distance or offsets[-1], duration, item["instruction"],
                               item["maneuver"], points, tuple(offsets)))
            path.extend(points[1:] if path and points[0] == path[-1] else points)
        destination = coordinates(raw.get("destination"))
        if not steps or destination is None:
            raise ValueError("Route has no usable steps")
        return cls(tuple(steps), destination, tuple(raw.get("warnings") or ()), tuple(path))


def _xy(origin: Coordinates, point: Coordinates) -> tuple[float, float]:
    """Local east/north distances in metres, including antimeridian crossings."""
    lat_delta = point["latitude"] - origin["latitude"]
    lon_delta = (point["longitude"] - origin["longitude"] + 180) % 360 - 180
    scale = math.pi * 6_371_008.8 / 180
    return (lon_delta * scale * math.cos(math.radians(origin["latitude"])), lat_delta * scale)


def _distance(first: Coordinates, second: Coordinates) -> float:
    return math.hypot(*_xy(first, second))


def _project(step: _Step, point: Coordinates) -> tuple[float, float]:
    """Return perpendicular distance to the step and fraction along its path."""
    best_distance, progress = math.inf, 0.0
    for i, (start, end) in enumerate(zip(step.points, step.points[1:])):
        dx, dy = _xy(start, end)
        length_squared = dx * dx + dy * dy
        if not length_squared:
            continue
        px, py = _xy(start, point)
        fraction = max(0.0, min(1.0, (px * dx + py * dy) / length_squared))
        distance = math.hypot(px - fraction * dx, py - fraction * dy)
        if distance < best_distance:
            best_distance = distance
            progress = step.offsets[i] + fraction * (step.offsets[i + 1] - step.offsets[i])
    return best_distance, progress / step.offsets[-1]


@dataclass
class _Run:
    id: str
    destination: dict
    label: str
    mode: str
    started_at: float
    connected: bool = True
    detached_at: float | None = None
    route: _Route | None = None
    revision: int = 0
    status: str = "locating"
    fix: _Fix | None = None
    fix_at: float = -math.inf
    last_fix_timestamp: float = -math.inf
    step_index: int = 0
    progress: float = 0
    progress_at: float = 0
    off_route: int = 0
    arrival_hits: int = 0
    last_request: float = -math.inf
    last_state: float = -math.inf
    last_map: float = -math.inf
    map_center: Coordinates | None = None
    route_task: asyncio.Task | None = None
    map_task: asyncio.Task | None = None
    watchdog: asyncio.Task | None = None


class Navigation:
    """Track navigation using fixes from one authenticated device connection."""

    def __init__(self, *, send: Send, compute: Compute, tiles: Tiles) -> None:
        self._send = send
        self._compute = compute
        self._tiles = tiles
        self._run: _Run | None = None
        self._commands = asyncio.Lock()
        self._frames = asyncio.Lock()
        self.last_state: dict | None = None

    @property
    def active(self) -> bool:
        return self._run is not None

    @property
    def navigation_id(self) -> str | None:
        return self._run.id if self._run is not None else None

    async def start(self, destination: dict, label: str, mode: str) -> None:
        if mode not in ("walk", "bicycle"):
            raise ValueError("Expected walking or bicycle navigation")
        async with self._commands:
            if self._run is not None:
                await self._finish(self._run, "stopped")
            run = _Run(uuid.uuid4().hex, destination.copy(), label, mode, monotonic())
            self._run = run
            run.watchdog = asyncio.create_task(self._watch(run))
            await self._publish(run, "locating", force=True)
            await self._tracking(run, True)

    async def stop(self) -> None:
        async with self._commands:
            if self._run is not None:
                await self._finish(self._run, "stopped")

    async def tracking_result(self, navigation_id: str, ok: bool) -> None:
        run = self._run
        if run is not None and run.id == navigation_id and run.connected and not ok:
            await self._finish(run, "error", reason="location_unavailable")

    async def attach(self) -> None:
        """Resubscribe after the authenticated device receives its hello packet."""
        async with self._commands:
            run = self._run
            if run is None or run.connected:
                return
            run.connected = True
            run.detached_at = None
            if run.route is None:
                run.started_at = monotonic()
            await self._publish(run, "waiting" if run.route else "locating", force=True, path=True)
            await self._tracking(run, True)

    async def detach(self) -> None:
        async with self._commands:
            run = self._run
            if run is None:
                return
            run.connected = False
            run.detached_at = monotonic()
            run.fix = None
            run.fix_at = -math.inf
            run.arrival_hits = run.off_route = 0
            self._cancel(run.route_task, run.map_task)
            run.route_task = run.map_task = None
            run.map_center = None
            await self._publish(run, "waiting", force=True)

    async def location(self, navigation_id: str, fix: dict) -> None:
        run = self._run
        if run is None or not run.connected or navigation_id != run.id:
            return
        now = monotonic()
        sample = _Fix.parse(fix)
        if sample is None:
            run.arrival_hits = run.off_route = 0
            if run.status == "active":
                await self._publish(run, "waiting")
            return
        if sample.timestamp <= run.last_fix_timestamp:
            return
        if now - run.fix_at > FIX_TTL_S:
            run.arrival_hits = run.off_route = 0
        run.fix, run.fix_at = sample, now - max(0, time() - sample.timestamp)
        run.last_fix_timestamp = sample.timestamp
        if run.route_task is not None and not run.route_task.done():
            return
        if run.route is None:
            self._schedule_route(run, sample.point)
            return
        await self._advance(run, sample)

    async def _advance(self, run: _Run, sample: _Fix, *, new_route: bool = False) -> None:
        route = run.route
        if route is None:
            return
        # Looking only at the next two steps avoids jumping ahead where a route crosses itself.
        window = range(run.step_index, min(run.step_index + 3, len(route.steps)))
        distance, index, fraction = min(
            (distance, index, fraction)
            for index in window
            for distance, fraction in (_project(route.steps[index], sample.point),)
        )
        if distance > max(35, 2 * sample.accuracy):
            run.arrival_hits = 0
            run.off_route += 1
            if run.off_route >= 3:
                if monotonic() - run.last_request >= REROUTE_COOLDOWN_S:
                    self._schedule_route(run, sample.point)
                else:
                    await self._publish(run, "waiting", reason="off_route", path=new_route, force=new_route)
                return
            await self._publish(run, "waiting", reason="off_route", path=new_route, force=new_route)
            return
        run.off_route = 0
        if index > run.step_index or fraction > run.progress:
            distance_ahead = route.steps[index].distance * fraction
            if index == run.step_index:
                distance_ahead -= route.steps[index].distance * run.progress
            else:
                distance_ahead += route.steps[run.step_index].distance * (1 - run.progress)
                distance_ahead += sum(s.distance for s in route.steps[run.step_index + 1:index])
            speed_limit = 7 if run.mode == "walk" else 18
            plausible = max(45, speed_limit * (monotonic() - run.progress_at) + 2 * sample.accuracy)
            if distance_ahead <= plausible:
                run.step_index, run.progress = index, fraction
                run.progress_at = monotonic()
        if run.step_index == len(route.steps) - 1 and _distance(sample.point, route.destination) <= max(
            12, min(22, sample.accuracy)
        ) and route.steps[-1].distance * (1 - run.progress) <= 25:
            run.arrival_hits += 1
            if run.arrival_hits >= 2:
                await self._finish(run, "arrived")
                return
        else:
            run.arrival_hits = 0
        await self._publish(run, "active", path=new_route, force=new_route)
        self._schedule_map(run, sample.point)

    def _schedule_route(self, run: _Run, point: Coordinates) -> None:
        run.last_request = monotonic()
        run.route_task = asyncio.create_task(self._fetch_route(run, point))

    async def _fetch_route(self, run: _Run, point: Coordinates) -> None:
        rerouting = run.route is not None
        await self._publish(run, "rerouting" if rerouting else "routing", force=True)
        try:
            async with asyncio.timeout(12):
                route = _Route.parse(await self._compute(point, run.destination, run.mode))
        except (ValueError, TypeError, KeyError, TimeoutError, ConnectionError, RuntimeError):
            if self._run is run and run.route_task is asyncio.current_task():
                if rerouting:
                    await self._publish(run, "waiting", force=True, reason="reroute_failed")
                else:
                    await self._finish(run, "error", reason="route_unavailable")
            return
        if self._run is not run or not run.connected or run.route_task is not asyncio.current_task():
            return
        self._cancel(run.map_task)
        run.map_task = None
        run.map_center = None
        run.last_map = -math.inf
        run.route = route
        run.revision += 1
        run.step_index, run.progress = 0, 0.0
        run.off_route = run.arrival_hits = 0
        run.progress_at = run.last_request
        if self._fresh(run) and run.fix is not None:
            await self._advance(run, run.fix, new_route=True)
        else:
            await self._publish(run, "waiting", path=True, force=True)

    def _schedule_map(self, run: _Run, point: Coordinates) -> None:
        if self._run is not run or not run.connected:
            return
        if run.map_task is not None and not run.map_task.done():
            return
        if monotonic() - run.last_map < (8 if run.map_center is None else 2):
            return
        if run.map_center is not None and _distance(run.map_center, point) < (28 if run.mode == "walk" else 50):
            return
        run.last_map = monotonic()
        run.map_task = asyncio.create_task(self._fetch_map(run, point, run.revision))

    async def _fetch_map(self, run: _Run, point: Coordinates, revision: int) -> None:
        try:
            async with asyncio.timeout(8):
                image = await self._tiles(point, 17 if run.mode == "walk" else 16)
        except (ValueError, TypeError, KeyError, TimeoutError, ConnectionError, RuntimeError):
            image = None
        if (self._run is run and run.connected and run.revision == revision
                and run.map_task is asyncio.current_task()):
            run.map_center = point if image else None
            await self._deliver({"type": "navigation_map", "navigationId": run.id,
                                 "routeRevision": revision, "map": image})

    async def _watch(self, run: _Run) -> None:
        while self._run is run:
            await asyncio.sleep(1)
            if self._run is not run:
                return
            now = monotonic()
            if run.detached_at is not None:
                if now - run.detached_at >= RECONNECT_TTL_S:
                    await self._finish(run, "stopped")
                continue
            if self._fresh(run):
                continue
            if (run.route is None and (run.route_task is None or run.route_task.done())
                    and now - run.started_at >= INITIAL_FIX_TIMEOUT_S):
                await self._finish(run, "error", reason="location_unavailable")
            elif run.status == "active":
                await self._publish(run, "waiting", reason="location_stale")

    @staticmethod
    def _fresh(run: _Run) -> bool:
        return run.fix is not None and monotonic() - run.fix_at <= FIX_TTL_S

    def _state(self, run: _Run, status: str, *, path: bool = False, reason: str | None = None) -> dict:
        packet = {"type": "navigation_state", "navigationId": run.id, "status": status,
                  "mode": run.mode, "label": run.label, "routeRevision": run.revision}
        if reason is not None:
            packet["reason"] = reason
        if run.route is not None and status not in TERMINAL_STATES:
            route = run.route
            packet["warnings"] = list(route.warnings)
            if path:
                packet["path"] = list(route.path)
            if status == "active" and run.fix is not None:
                index = run.step_index
                current = route.steps[index]
                later = route.steps[index + 1:]
                distance_left = current.distance * (1 - run.progress)
                if current.distance * run.progress < 6:
                    instruction, maneuver, turn = current.instruction, current.maneuver, current.points[0]
                    to_maneuver = 0.0
                elif later:
                    instruction, maneuver, turn = later[0].instruction, later[0].maneuver, later[0].points[0]
                    to_maneuver = distance_left
                else:
                    instruction, maneuver, turn = "", "ARRIVE", route.destination
                    to_maneuver = distance_left
                packet.update(position=run.fix.point, stepIndex=index, instruction=instruction,
                              maneuver=maneuver, turnPosition=turn, distance_m=round(to_maneuver),
                              remaining_m=round(distance_left + sum(s.distance for s in later)),
                              remaining_s=round(current.duration * (1 - run.progress) +
                                                sum(s.duration for s in later)))
        return packet

    async def _publish(self, run: _Run, status: str, *, force: bool = False,
                       path: bool = False, reason: str | None = None) -> None:
        if self._run is not run:
            return
        elapsed = monotonic() - run.last_state
        if not force and status == run.status and (status != "active" or elapsed < 1):
            return
        run.status, run.last_state = status, monotonic()
        self.last_state = self._state(run, status, path=path, reason=reason)
        if run.connected:
            await self._deliver(self.last_state)

    async def _tracking(self, run: _Run, active: bool) -> None:
        await self._deliver({"type": "navigation_tracking", "navigationId": run.id, "active": active})

    async def _finish(self, run: _Run, status: str, *, reason: str | None = None) -> None:
        if self._run is not run:
            return
        self._run = None
        self._cancel(run.route_task, run.map_task, run.watchdog)
        state = self._state(run, status, reason=reason)
        self.last_state = state
        if run.connected:
            await self._tracking(run, False)
            await self._deliver(state)

    async def _deliver(self, packet: dict) -> None:
        async with self._frames:
            run = self._run
            if run is not None:
                if packet["navigationId"] != run.id or not run.connected:
                    return
            elif (packet.get("status") not in TERMINAL_STATES
                  and packet.get("active") is not False):
                return
            try:
                await self._send(packet)
            except (ConnectionError, RuntimeError, TimeoutError):
                log.debug("Navigation frame could not be sent")

    @staticmethod
    def _cancel(*tasks: asyncio.Task | None) -> None:
        current = asyncio.current_task()
        for task in tasks:
            if task is not None and task is not current and not task.done():
                task.cancel()
