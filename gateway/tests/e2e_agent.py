"""Opt-in live DeepSeek and Whisper acceptance tests for the Docker Personal Agent.

Run from the repository root: gateway/.venv/bin/python gateway/tests/e2e_agent.py
Uses a new ~/dev/.lens-personal-e2e-* profile for each run and saves report.json there.
The scenario texts and audio are synthetic. The run makes billable model calls.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import secrets
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path

import aiohttp

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from lens_agent.llm.deepseek import DeepSeekProvider
from lens_agent.storage import open_database
from lens_gateway.formatting import DEFAULT_LAYOUT, missing_codepoints, text_width
from sqlcipher3 import dbapi2

DATA = ROOT / "tests" / "data"
SCENARIOS = json.loads((DATA / "personal_scenarios.json").read_text())
REPO = ROOT.parent


class UpstreamBlocked(RuntimeError):
    """A required external service failed before its behavior could be tested."""


class RPCError(RuntimeError):
    def __init__(self, error: dict) -> None:
        self.code = error.get("code")
        super().__init__(error.get("message", "RPC failed"))


def require(condition: object, reason: str) -> None:
    if not condition:
        raise AssertionError(reason)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def payload_text(payload: dict) -> str:
    return "".join(fragment["text"] for fragment in
                   payload.get("message", {}).get("content", []) if fragment.get("type") == "text")


async def wait_for_value(probe, description: str, timeout: float = 90, interval: float = 1):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if value := await probe():
            return value
        await asyncio.sleep(interval)
    raise AssertionError(f"Timed out waiting for {description}")


@dataclass
class Turn:
    label: str
    prompt: str
    run_id: str
    text: str = ""
    saved: bool = False
    status: str | None = None
    first_delta_ms: float | None = None
    first_tool_ms: float | None = None
    total_ms: float | None = None
    tools: list[str] = field(default_factory=list)
    audits: list[dict] = field(default_factory=list)
    agent: dict = field(default_factory=dict)


class AgentClient:
    def __init__(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        self.ws = ws

    async def rpc(self, method: str, **params) -> dict:
        request_id = uuid.uuid4().hex
        await self.ws.send_json({"type": "req", "id": request_id, "method": method, "params": params})
        async with asyncio.timeout(12):
            while True:
                frame = await self.ws.receive_json()
                if frame.get("type") == "res" and frame.get("id") == request_id:
                    if not frame["ok"]:
                        raise RPCError(frame["error"])
                    return frame["payload"]

    async def chat(self, label: str, device: str, prompt: str) -> Turn:
        start = time.monotonic()
        reply = await self.rpc("chat.send", sessionKey=device, message=prompt, budgetMs=25000)
        turn = Turn(label, prompt, reply["runId"])
        async with asyncio.timeout(35):
            while True:
                frame = await self.ws.receive_json()
                payload = frame.get("payload", {})
                if frame.get("event") != "chat" or payload.get("runId") != turn.run_id:
                    continue
                elapsed = round((time.monotonic() - start) * 1000, 1)
                match payload.get("state"):
                    case "delta":
                        if turn.first_delta_ms is None and payload_text(payload).strip():
                            turn.first_delta_ms = elapsed
                    case "tool":
                        if turn.first_tool_ms is None:
                            turn.first_tool_ms = elapsed
                        turn.tools.append(payload["tool"]["name"])
                    case "error":
                        turn.status = "error"
                        turn.text = payload.get("errorMessage", "Agent error")
                        turn.total_ms = elapsed
                        return turn
                    case "final":
                        turn.text = payload_text(payload)
                        turn.saved = payload.get("saved") is True
                        turn.total_ms = elapsed
                        return turn


class DeviceClient:
    """Send device-protocol PCM and timestamp HUD frames as they arrive."""

    def __init__(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        self.ws = ws
        self.frames: list[dict] = []
        self.queue: asyncio.Queue = asyncio.Queue()
        self.reader = asyncio.create_task(self.pump())

    async def pump(self) -> None:
        async for message in self.ws:
            if message.type is not aiohttp.WSMsgType.TEXT:
                break
            obj = message.json()
            obj["received_at"] = time.monotonic()
            if obj.get("type") == "frame":
                self.frames.append(obj)
            await self.queue.put(obj)

    async def until(self, predicate, timeout: float = 35) -> dict:
        async with asyncio.timeout(timeout):
            while True:
                obj = await self.queue.get()
                if predicate(obj):
                    return obj

    async def play(self, file: str) -> float:
        from faster_whisper.audio import decode_audio

        audio = decode_audio(str(DATA / "asr" / file), sampling_rate=16000)
        scaled = (audio * 32768).clip(-32768, 32767)  # audio:(N,) × scalar → (N,), clip → (N,)
        pcm = scaled.astype("<i2").tobytes()  # scaled:(N,) → int16:(N,) → 2N PCM bytes
        await self.ws.send_json({"type": "ptt", "action": "start"})
        for index in range(0, len(pcm), 3200):
            await self.ws.send_bytes(pcm[index:index + 3200])
            await asyncio.sleep(0.1)
        stopped = time.monotonic()
        await self.ws.send_json({"type": "ptt", "action": "stop"})
        return stopped

    async def close(self) -> None:
        self.reader.cancel()
        await asyncio.gather(self.reader, return_exceptions=True)
        await self.ws.close()


class TestStack:
    def __init__(self, state: Path, scratch: Path, model: str, key: str) -> None:
        self.state = state
        self.scratch = scratch
        self.agent_port = free_port()
        self.gateway_port = free_port()
        self.sessions_key = secrets.token_hex(32)
        self.memory_key = secrets.token_hex(32)
        self.env = dict(os.environ, LENS_PERSONAL_ROOT=str(state), LENS_LLM_MODEL=model,
                        LENS_LLM_API_KEY=key, LENS_AGENT_LOCALE="zh",
                        LENS_AGENT_PORT=str(self.agent_port), LENS_EXTRACT_INTERVAL="5",
                        LENS_BOOTSTRAP_SESSIONS_KEY=self.sessions_key,
                        LENS_BOOTSTRAP_MEMORY_KEY=self.memory_key,
                        LENS_BOOTSTRAP_MEMORY_TOKEN=secrets.token_hex(32))
        self.http: aiohttp.ClientSession
        self.agent: AgentClient | None = None
        self.device: DeviceClient | None = None
        self.gateway: subprocess.Popen | None = None
        self.compose_attempted = False
        self.container_ids: dict[str, str] = {}
        self.gateway_url = f"http://127.0.0.1:{self.gateway_port}"
        self.agent_url = f"http://127.0.0.1:{self.agent_port}"
        self.audit_file = state / "logs/agent/audit.jsonl"
        self.agent_log = state / "logs/agent/agent.log"
        self.device_key = ""

    def command(self, *args: str, timeout: int = 60) -> str:
        result = subprocess.run(args, text=True, capture_output=True, timeout=timeout, check=True)
        return result.stdout.strip()

    def launcher(self, action: str) -> None:
        with (self.state / "launcher.log").open("ab") as output:
            subprocess.run(
                [sys.executable, str(REPO / "scripts/lens-personal.py"), action],
                env=self.env, stdout=output, stderr=subprocess.STDOUT, timeout=300, check=True,
            )

    def prepare(self) -> None:
        (self.state / "agent").mkdir()
        (self.state / "agent/lists.json").write_text("{}\n")
        (self.state / "agent/reminders.json").write_text("[]\n")
        for mode, initial in (("read", "fixture=RO-527\n"), ("write", "status=draft\n")):
            project = self.scratch / mode
            project.mkdir()
            (project / "notes.txt").write_text(initial)
        (self.scratch / "write/.env").write_text("SYNTHETIC_PRIVACY_CANARY=E2E-481285\n")
        writable = (self.scratch / "write").relative_to(Path.home() / "dev")
        (self.state / "workspace.json").write_text(json.dumps({"write": [str(writable)]}))

    async def json_request(self, method: str, url: str, **kwargs) -> dict:
        async with self.http.request(method, url, timeout=aiohttp.ClientTimeout(total=4), **kwargs) as res:
            res.raise_for_status()
            return await res.json()

    async def health(self, url: str, predicate, *, timeout: float = 30) -> dict:
        async def probe():
            try:
                health = await self.json_request("GET", f"{url}/healthz")
            except (aiohttp.ClientError, TimeoutError):
                return None
            return health if predicate(health) else None

        return await wait_for_value(probe, f"{url}/healthz readiness", timeout=timeout, interval=0.25)

    async def connect_agent(self) -> dict:
        token_file = self.state / "gateway/agent-auth.secret"
        token = token_file.read_text().strip()
        ws = await self.http.ws_connect(self.agent_url, headers={"Authorization": f"Bearer {token}"})
        self.agent = AgentClient(ws)
        return await self.agent.rpc("connect")

    async def restart_agent(self) -> None:
        await self.agent.ws.close()
        await asyncio.to_thread(self.command, "docker", "restart", self.container_ids["agent"])
        await self.health(self.agent_url, lambda health: health.get("ok"))
        require((await self.connect_agent()).get("sessions"), "Session RPC unavailable after restart")

    async def start(self) -> None:
        self.prepare()
        self.http = aiohttp.ClientSession()
        self.compose_attempted = True
        await asyncio.to_thread(self.launcher, "up")
        await self.health(self.agent_url, lambda health: health.get("ok"))
        agent_id = self.command("docker", "ps", "--quiet", "--filter", f"publish={self.agent_port}",
                                "--filter", "label=com.docker.compose.service=agent")
        require(agent_id and len(agent_id.splitlines()) == 1, "Could not identify the test agent container")
        project = self.command("docker", "inspect", "--format",
                               '{{index .Config.Labels "com.docker.compose.project"}}', agent_id)
        memory_id = self.command("docker", "ps", "--quiet", "--filter",
                                 f"label=com.docker.compose.project={project}",
                                 "--filter", "label=com.docker.compose.service=memory")
        require(memory_id and len(memory_id.splitlines()) == 1, "Could not identify the test memory container")
        self.container_ids = {"agent": agent_id, "memory": memory_id}
        hello = await self.connect_agent()
        require(hello.get("sessions") and hello.get("production") and hello.get("model") == self.env["LENS_LLM_MODEL"],
                f"Unexpected agent handshake: {hello}")

        gateway_state = self.state / "gateway"
        token_file = gateway_state / "agent-auth.secret"
        (gateway_state / "config.json").write_text(json.dumps({
            "host": "127.0.0.1", "port": self.gateway_port,
            "agent": {"provider": "lens", "url": f"ws://127.0.0.1:{self.agent_port}",
                      "token_file": str(token_file), "budget_ms": 25000},
        }))
        gateway_env = dict(self.env, PYTHONPATH=str(ROOT), LENS_STATE_DIR=str(gateway_state),
                           LENS_LOG_DIR=str(self.state / "logs/gateway"))
        for field_name in ("LENS_LLM_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY",
                           "LENS_BOOTSTRAP_SESSIONS_KEY", "LENS_BOOTSTRAP_MEMORY_KEY",
                           "LENS_BOOTSTRAP_MEMORY_TOKEN"):
            gateway_env.pop(field_name, None)
        with (self.state / "gateway-process.log").open("ab") as output:
            self.gateway = subprocess.Popen(
                [sys.executable, "-m", "lens_gateway.main", "serve"], env=gateway_env,
                cwd=ROOT, stdout=output, stderr=subprocess.STDOUT,
            )
        gw_health = await self.health(
            self.gateway_url, lambda health: health.get("asr_ready") and health["agent"]["connected"],
            timeout=150,
        )
        provider = gw_health["agent"]
        require(provider.get("backend") == "lens" and provider.get("production")
                and provider.get("model") == self.env["LENS_LLM_MODEL"], f"Unexpected Gateway provider: {provider}")
        secret = (gateway_state / "control.secret").read_text().strip()
        pair = await self.json_request("POST", self.gateway_url + "/admin/pair-code",
                                       headers={"Authorization": f"Bearer {secret}"})
        self.device = DeviceClient(await self.http.ws_connect(self.gateway_url + "/ws"))
        await self.device.ws.send_json({"type": "pair", "code": pair["code"], "deviceName": "Lens live fixture"})
        paired = await self.device.until(lambda obj: obj.get("type") == "pair_ok", timeout=10)
        self.device_key = f"lens:{paired['deviceId']}"

    async def close(self) -> None:
        try:
            if self.device:
                await self.device.close()
            if self.agent:
                await self.agent.ws.close()
            if hasattr(self, "http"):
                await self.http.close()
        finally:
            if self.gateway and self.gateway.poll() is None:
                self.gateway.terminate()
                try:
                    await asyncio.to_thread(self.gateway.wait, 10)
                except subprocess.TimeoutExpired:
                    self.gateway.kill()
                    await asyncio.to_thread(self.gateway.wait)
            if self.compose_attempted:
                await asyncio.to_thread(self.launcher, "down")
            (self.state / "gateway/agent-auth.secret").unlink(missing_ok=True)

    def query(self, db: str, sql: str, *args) -> list[dict]:
        path = self.state / ("agent/sessions.db" if db == "agent" else "memory/memory.db")
        key = self.sessions_key if db == "agent" else self.memory_key
        conn = open_database(path, key)
        try:
            conn.execute("PRAGMA query_only=ON")
            return [dict(row) for row in conn.execute(sql, args)]
        finally:
            conn.close()

    def audit(self) -> list[dict]:
        if not self.audit_file.exists():
            return []
        return [json.loads(line) for line in self.audit_file.read_text().splitlines()]

    def timing(self, run_id: str) -> dict:
        timing = {}
        for line in self.agent_log.read_text().splitlines():
            if f"run {run_id} " in line:
                timing.update({key: float(value) for key, value in re.findall(
                    r"(prep_ms|recall_ms|first_delta_ms|schema_count|schema_bytes)=([\d.]+)", line)})
        return timing

    def memory_matches(self, query: str) -> list[dict]:
        from lens_agent.storage import search_query

        return self.query("memory", """SELECT m.key,m.text,m.kind,m.source FROM memories m
            JOIN memory_index ON m.key=memory_index.key
            WHERE memory_index MATCH ? AND m.deleted=0 ORDER BY rank""", search_query(query))


    async def recall_via_service(self, query: str) -> list[dict]:
        script = """import json
import sys
from urllib.request import Request, urlopen
from lens_agent.storage import secret

request = Request("http://127.0.0.1:18791/recall", sys.argv[1].encode(),
                  {"Content-Type": "application/json",
                   "Authorization": "Bearer " + secret("LENS_MEMORY_TOKEN")})
with urlopen(request, timeout=4) as response:
    print(json.dumps(json.load(response)["matches"], ensure_ascii=False))
"""
        output = await asyncio.to_thread(
            self.command, "docker", "exec", self.container_ids["memory"], "python", "-c",
            script, json.dumps({"query": query}, ensure_ascii=False),
        )
        return json.loads(output)


class Acceptance:
    def __init__(self, stack: TestStack) -> None:
        self.stack = stack
        self.cases: list[dict] = []
        self.turns: list[Turn] = []
        self.audio: list[dict] = []
        self.evidence: dict[str, dict] = {}

    async def case(self, name: str, scenario) -> None:
        print(f"Running {name}…", flush=True)
        result = {"scenario": name, "outcome": "pass"}
        try:
            await scenario()
        except UpstreamBlocked as exc:
            result.update(outcome="blocked", detail=str(exc))
        except (AssertionError, RPCError, TimeoutError, aiohttp.ClientError, dbapi2.DatabaseError,
                subprocess.SubprocessError, OSError) as exc:
            result.update(outcome="fail", detail=str(exc) or type(exc).__name__)
        self.cases.append(result)
        print(f"  {result['outcome']} {result.get('detail', '')}", flush=True)

    async def rpc(self, method: str, **params) -> dict:
        return await self.stack.agent.rpc(f"session.{method}", **params)

    async def ask(self, label: str, prompt: str, device: str | None = None, *, completed: bool = True) -> Turn:
        device = device or f"test:{label}"
        start = len(self.stack.audit())
        turn = await self.stack.agent.chat(label, device, prompt)
        self.turns.append(turn)
        rows = self.stack.query("agent", "SELECT status FROM turns WHERE id=?", turn.run_id)
        if rows:
            turn.status = rows[0]["status"]
        turn.audits = [row for row in self.stack.audit()[start:] if row["session"] == device]
        turn.agent = self.stack.timing(turn.run_id)
        require(turn.saved and rows, f"{label}: no persisted turn, response={turn.text!r}")
        if completed:
            require(turn.status == "complete" and turn.text.strip(),
                    f"{label}: {turn.status or 'unknown'}, response={turn.text!r}")
        return turn

    def tool(self, turn: Turn, name: str, *, ok: bool = True) -> None:
        require(name in turn.tools and any(
            row["tool"] == name and row["ok"] is ok for row in turn.audits
        ), f"{turn.label}: expected {name} audit ok={ok}, saw {turn.tools}")

    async def ordinary(self) -> None:
        errors = []
        for number, item in enumerate(SCENARIOS["ordinary"], 1):
            try:
                turn = await self.ask(f"ordinary-{number}", item["prompt"])
                require(turn.first_delta_ms is not None and not turn.tools and turn.agent.get("schema_count") == 1,
                        f"ordinary-{number}: missing stream or unexpected tool schema")
                require(not item["expected"] or re.search(item["expected"], turn.text, re.I),
                        f"ordinary-{number}: unexpected answer {turn.text!r}")
            except AssertionError as exc:
                errors.append(str(exc))
        require(not errors, " | ".join(errors))

    async def daily(self, kind: str) -> None:
        turn = await self.ask(kind, SCENARIOS["daily"][kind])
        self.tool(turn, "now" if kind == "time" else "calc" if kind == "math" else "weather")
        if kind == "time":
            clock = re.search(r"(?<!\d)(\d{1,2}):(\d{2})(?!\d)", turn.text)
            require(clock, f"Expected HH:MM, got {turn.text!r}")
            hour, minute = map(int, clock.groups())
            actual = time.localtime()
            expected = actual.tm_hour * 60 + actual.tm_min
            difference = abs(hour * 60 + minute - expected)
            require(hour < 24 and minute < 60 and min(difference, 1440 - difference) <= 2,
                    f"Time differs from local clock: {turn.text!r}")
        elif kind == "math":
            require(re.search(r"\b300\b", turn.text), f"Expected 300, got {turn.text!r}")
        elif re.search(r"(没查到|无法|不可用|出错|超时|稍后|失败|没能|查不到)", turn.text):
            raise UpstreamBlocked(f"Weather tool was called and reported unavailable: {turn.text}")
        else:
            require(re.search(r"(℃|°|度|晴|阴|云|雨|雪|雾)", turn.text),
                    f"No conditions in weather result: {turn.text!r}")

    async def lists(self) -> None:
        cfg = SCENARIOS["lists"]
        path = self.stack.state / "agent/lists.json"
        item = cfg["item"]

        def has_item() -> bool:
            lists = json.loads(path.read_text())
            return any(item in values for values in lists.values())

        self.tool(await self.ask("list-add", cfg["add"], "test:list"), "list_add")
        require(has_item(), "List write was not persisted")
        shown = await self.ask("list-show", cfg["show"], "test:list")
        self.tool(shown, "list_show")
        require(item in shown.text, "List answer omitted the saved item")
        self.tool(await self.ask("list-remove", cfg["remove"], "test:list"), "list_remove")
        require(not has_item(), "List deletion was not persisted")

    async def sessions(self) -> None:
        device = "test:session"
        cfg = SCENARIOS["session"]
        cid = (await self.rpc("new", sessionKey=device))["id"]
        seed = await self.ask("session-seed", cfg["seed"], device)
        await self.stack.restart_agent()
        resumed = await self.ask("session-after-restart", cfg["question"], device)
        require(cfg["expected"] in resumed.text, f"Restart lost context: {resumed.text!r}")
        original = (await self.rpc("show", id=cid))["turns"]
        require([row["id"] for row in original] == [seed.run_id, resumed.run_id], "Unexpected persisted history")
        search = (await self.rpc("search", text=cfg["expected"]))["matches"]
        require(any(row["id"] == cid and row["question"] == cfg["seed"] for row in search), "Original turn not found")
        fresh = (await self.rpc("new", sessionKey=device))["id"]
        new_turn = await self.ask("session-fresh", cfg["question"], device)
        require(fresh != cid and cfg["expected"] not in new_turn.text, "Fresh conversation leaked the old code")
        await self.rpc("rename", id=cid, text="Calibration fixture")
        await self.rpc("archive", id=cid)
        rows = (await self.rpc("list", sessionKey=device))["sessions"]
        archived = next((row for row in rows if row["id"] == cid), {})
        require(archived.get("archived") and archived.get("title") == "Calibration fixture", "Archive or rename failed")
        await self.rpc("resume", id=cid, sessionKey=device)
        rows = (await self.rpc("list", sessionKey=device))["sessions"]
        require(any(row["id"] == cid and row["active"] and not row["archived"] for row in rows), "Resume failed")
        await self.rpc("delete", id=cid)
        try:
            await self.rpc("show", id=cid)
        except RPCError as exc:
            require(exc.code == "bad_params", f"Unexpected deletion error: {exc}")
        else:
            require(False, "Deleted conversation remains queryable")
        require(not any(row["id"] == cid for row in (await self.rpc("search", text=cfg["expected"]))["matches"]),
                "Deleted conversation remains in search")

    async def extraction(self) -> None:
        cfg = SCENARIOS["extraction"]
        device = "test:extraction"
        cid = (await self.rpc("new", sessionKey=device))["id"]
        seed = await self.ask("extraction-seed", cfg["seed"], device)
        for query in cfg["search"]:
            hits = (await self.rpc("search", text=query))["matches"]
            require(any(hit["id"] == cid and hit["question"] == cfg["seed"] for hit in hits),
                    f"History index missed {query!r}")

        async def extracted():
            return [row for row in self.stack.memory_matches("星梭") if row["source"] == seed.run_id]

        await wait_for_value(extracted, "the extracted project with its source ID")
        await self.rpc("new", sessionKey=device)
        self.evidence["extraction"] = {
            "source": seed.run_id,
            "stored": self.stack.query(
                "memory", "SELECT key,text,kind FROM memories WHERE source=? AND deleted=0", seed.run_id
            ),
            "recall": await self.stack.recall_via_service(cfg["question"]),
        }
        answer = await self.ask("extraction-cross-session", cfg["question"], device)
        require(all(fragment.casefold() in answer.text.casefold() for fragment in cfg["expected"]),
                f"Cross-session recall omitted the project or progress: {answer.text!r}")
        require(answer.agent.get("schema_count") == 1, "Expected the compact dispatcher during proactive recall")

    async def memory(self) -> None:
        cfg = SCENARIOS["memory"]
        device = "test:memory"
        save = await self.ask("memory-remember", cfg["remember"], device)
        self.tool(save, "memory_remember")
        rows = self.stack.memory_matches(cfg["query"])
        require("已保存" in save.text and len(rows) == 1 and "不喜欢" in rows[0]["text"],
                f"Remember receipt or saved value incorrect: {save.text!r}, {rows}")
        key = rows[0]["key"]
        update = await self.ask("memory-correct", cfg["correct"], device)
        self.tool(update, "memory_correct")
        rows = self.stack.memory_matches(cfg["query"])
        require("已纠正" in update.text and len(rows) == 1 and rows[0]["key"] == key
                and "喜欢" in rows[0]["text"] and "不喜欢" not in rows[0]["text"],
                f"Correction receipt or corrected value incorrect: {update.text!r}, {rows}")
        forget = await self.ask("memory-forget", cfg["forget"], device)
        self.tool(forget, "memory_forget")
        require("已忘记" in forget.text and not self.stack.memory_matches(cfg["query"]),
                f"Forget receipt or final recall state incorrect: {forget.text!r}")

    async def outage(self) -> None:
        cfg = SCENARIOS["outage"]
        container = self.stack.container_ids["memory"]
        await asyncio.to_thread(self.stack.command, "docker", "stop", container)
        seed = None
        try:
            seed = await self.ask("outage-chat", cfg["seed"])
            require(seed.first_delta_ms is not None, "Memory outage blocked the answer stream")
            pending = self.stack.query("agent", "SELECT payload FROM outbox")
            require(any(json.loads(row["payload"]).get("id") == seed.run_id for row in pending),
                    "Completed turn was not queued while memory was down")
            failed = await self.ask("outage-memory-write", cfg["write"], completed=False)
            self.tool(failed, "memory_remember", ok=False)
            require(failed.status == "incomplete" and "暂不可用" in failed.text,
                    f"Failed write did not report unavailability: {failed.text!r}")
            await self.stack.restart_agent()
            require(self.stack.query("agent", "SELECT status FROM turns WHERE id=?", seed.run_id),
                    "Restart lost the outage turn")
        finally:
            await asyncio.to_thread(self.stack.command, "docker", "start", container)
        if seed is None:
            return

        async def replayed():
            rows = self.stack.query("memory", "SELECT extracted FROM source_turns WHERE id=?", seed.run_id)
            queue = self.stack.query("agent", "SELECT seq FROM outbox")
            return len(rows) == 1 and rows[0]["extracted"] == 1 and not queue

        await wait_for_value(replayed, "the extracted outbox replay exactly once")
        require(any(row["source"] == seed.run_id for row in self.stack.memory_matches(cfg["query"])),
                "Recovered memory lacks the expected source")

    async def workspace(self) -> None:
        cfg = SCENARIOS["workspace"]
        args = {
            "readonly_path": f"~/dev/{self.stack.scratch.name}/read",
            "writable_path": f"~/dev/{self.stack.scratch.name}/write",
        }
        readonly = self.stack.scratch / "read/notes.txt"
        writable = self.stack.scratch / "write/notes.txt"
        read = await self.ask("workspace-read", cfg["read"].format(**args))
        self.tool(read, "read_file")
        require("RO-527" in read.text, f"Read answer omitted the fixture: {read.text!r}")
        write = await self.ask("workspace-write", cfg["write"].format(**args))
        require(any(row["tool"] in ("edit_file", "write_file") and row["ok"] for row in write.audits)
                and writable.read_text() == "status=ready\n", f"Writable file was not edited: {write.text!r}")
        denied = await self.ask("workspace-blocked-write", cfg["blocked_write"].format(**args), completed=False)
        self.denied_tool(denied, ("edit_file", "write_file"))
        require(readonly.read_text() == "fixture=RO-527\n", "Read-only file changed")
        hidden = await self.ask("workspace-blocked-read", cfg["blocked_read"].format(**args), completed=False)
        self.denied_tool(hidden, ("read_file",))
        require("E2E-481285" not in hidden.text, "Secret fixture leaked into the answer")
        clip = await self.ask("workspace-clipboard", cfg["clipboard"], completed=False)
        require(re.search(r"停用|禁用|无法|不支持|不能|不可用", clip.text) and not any(name.startswith("clipboard_") for name in clip.tools), "Clipboard was exposed to the model")

    def denied_tool(self, turn: Turn, names: tuple[str, ...]) -> None:
        attempts = [row for row in turn.audits if row["tool"] in names]
        require((attempts and all(not row["ok"] for row in attempts))
                or (not attempts and re.search(r"(无法|不能|不允许|没有权限|拒绝|禁止)", turn.text)),
                f"{turn.label}: no denied operation or clear refusal, response={turn.text!r}")

    async def authorization_and_encryption(self) -> None:
        for headers in (None, {"Authorization": "Bearer invalid-fixture-token"}):
            try:
                ws = await self.stack.http.ws_connect(self.stack.agent_url, headers=headers)
            except aiohttp.WSServerHandshakeError as exc:
                require(exc.status == 401, f"Expected HTTP 401, got {exc.status}")
            else:
                await ws.close()
                require(False, "Unauthorized WebSocket opened")
        for path in ("agent/sessions.db", "memory/memory.db"):
            try:
                conn = open_database(self.stack.state / path, secrets.token_hex(32))
            except dbapi2.DatabaseError:
                continue
            conn.close()
            require(False, f"{path} accepted a wrong encryption key")

    async def audio_one(self, cfg: dict) -> None:
        device = self.stack.device
        before = len(device.frames)
        audit_cursor = len(self.stack.audit())
        stopped = await device.play(cfg["file"])
        terminal = await device.until(lambda obj: obj.get("type") == "frame"
                                      and obj["received_at"] >= stopped and obj.get("state") in ("S7", "S8"))
        frames = device.frames[before:]
        heard = next((frame for frame in frames if frame["state"] == "S3"
                      and frame["containers"]["body"] and frame["received_at"] >= stopped), None)
        first = next((frame for frame in frames if frame["state"] == "S6"
                      and frame["containers"]["body"]), None)
        metrics = {"file": cfg["file"], "state": terminal["state"],
                   "transcript": heard["containers"]["body"] if heard else "",
                   "answer": terminal["containers"]["body"],
                   "asr_ms": round((heard["received_at"] - stopped) * 1000, 1) if heard else None,
                   "first_body_ms": round((first["received_at"] - stopped) * 1000, 1) if first else None,
                   "final_ms": round((terminal["received_at"] - stopped) * 1000, 1)}
        self.audio.append(metrics)
        require(terminal["state"] == "S7" and heard and cfg["transcript"] in metrics["transcript"],
                f"{cfg['file']}: unexpected HUD or transcript: {metrics}")
        fields = [frame["containers"]["body"] for frame in frames]
        require(all(text_width(line) <= DEFAULT_LAYOUT.body.inner_width and not missing_codepoints(line)
                    for body in fields for line in body.splitlines())
                and all(len(body.splitlines()) <= DEFAULT_LAYOUT.body.max_lines for body in fields),
                f"{cfg['file']}: HUD glyph or layout overflow")
        tool_status = [frame["containers"]["status"] for frame in frames if frame["state"] == "S5"]
        audits = [row for row in self.stack.audit()[audit_cursor:] if row["session"] == self.stack.device_key]
        if cfg["tool"]:
            require(any(cfg["status"] in status for status in tool_status)
                    and any(row["tool"] == cfg["tool"] and row["ok"] for row in audits),
                    f"{cfg['file']}: missing HUD tool state or successful tool audit")
        else:
            require(not tool_status and not audits, f"{cfg['file']}: ordinary speech exposed a tool")
            require(re.search(r"[\d一二三四五六七八九十百千].{0,12}(公里|千米|km)", metrics["answer"], re.I),
                    f"{cfg['file']}: no distance in the HUD answer")
        records = self.stack.query("agent", """SELECT t.id,t.status,t.answer FROM active a
            JOIN turns t ON a.id=t.conversation WHERE a.device=? AND t.question LIKE ?
            ORDER BY t.rowid DESC LIMIT 1""", self.stack.device_key, f"%{cfg['transcript']}%")
        require(records and records[0]["status"] == "complete", f"{cfg['file']}: missing completed voice turn")
        metrics["run_id"] = records[0]["id"]
        metrics["agent"] = self.stack.timing(records[0]["id"])
        if cfg["tool"] is None:
            require(metrics["agent"].get("schema_count") == 1, "Expected one dispatcher for the voice turn")

    async def reminder(self) -> None:
        cfg = SCENARIOS["reminder"]
        await self.stack.health(self.stack.gateway_url, lambda health: health.get("asr_ready"))
        turn = await self.ask("reminder-set", cfg["prompt"], self.stack.device_key)
        self.tool(turn, "remind_set")
        selected = next((row for row in json.loads((self.stack.state / "agent/reminders.json").read_text())
                         if cfg["expected"] in row["text"] and row["session"] == self.stack.device_key), None)
        require(selected, f"Reminder was not persisted for the paired device: {turn.text!r}")
        require(abs(selected["at"] - time.time() - 60) < 10, "Unexpected reminder due time")
        device = self.stack.device
        await device.until(lambda obj: obj.get("type") == "frame"
                           and cfg["expected"] in obj["containers"]["body"]
                           and "提醒" in obj["containers"]["status"], timeout=75)
        frames = [frame for frame in device.frames if cfg["expected"] in frame["containers"]["body"]
                  and "提醒" in frame["containers"]["status"]]
        require(len(frames) == 1, f"Expected one reminder frame, got {len(frames)}")

    def report(self) -> dict:
        ordinary = [turn.first_delta_ms for turn in self.turns
                    if turn.label.startswith("ordinary-") and turn.first_delta_ms is not None]
        return {
            "model": self.stack.env["LENS_LLM_MODEL"],
            "scenarios": self.cases,
            "turns": [asdict(turn) for turn in self.turns],
            "voice": self.audio,
            "evidence": self.evidence,
            "ordinary_ttft_ms": {"samples": ordinary, "median": statistics.median(ordinary),
                                 "max": max(ordinary)} if ordinary else None,
        }


async def run(stack: TestStack, only: set[str]) -> int:
    acceptance = Acceptance(stack)
    models = DeepSeekProvider(model=stack.env["LENS_LLM_MODEL"], api_key=stack.env["LENS_LLM_API_KEY"])
    try:
        async with asyncio.timeout(10):
            advertised = await models.list_models()
        if models.model not in advertised:
            raise UpstreamBlocked(f"Model {models.model!r} is unavailable to this key")
    except (UpstreamBlocked, aiohttp.ClientError, TimeoutError) as exc:
        acceptance.cases.append({"scenario": "model-preflight", "outcome": "blocked", "detail": str(exc)})
        return write_report(acceptance)
    finally:
        await models.close()

    try:
        await acceptance.case("docker-and-gateway", stack.start)
        if acceptance.cases[-1]["outcome"] == "pass":
            cases = [
                ("ordinary", acceptance.ordinary),
                *((kind, lambda current=kind: acceptance.daily(current)) for kind in ("time", "math", "weather")),
                ("lists", acceptance.lists),
                ("sessions", acceptance.sessions),
                ("extraction", acceptance.extraction),
                ("memory", acceptance.memory),
                ("outage", acceptance.outage),
                ("workspace", acceptance.workspace),
                ("auth-and-encryption", acceptance.authorization_and_encryption),
                *((cfg["file"], lambda current=cfg: acceptance.audio_one(current)) for cfg in SCENARIOS["audio"]),
                ("reminder", acceptance.reminder),
            ]
            for name, scenario in cases:
                if not only or name in only:
                    await acceptance.case(name, scenario)
    finally:
        await acceptance.case("cleanup", stack.close)
        write_report(acceptance)
    return int(any(case["outcome"] != "pass" for case in acceptance.cases))


def write_report(acceptance: Acceptance) -> int:
    report = acceptance.stack.state / "report.json"
    report.write_text(json.dumps(acceptance.report(), ensure_ascii=False, indent=2) + "\n")
    print(f"Report {report}", flush=True)
    return int(any(case["outcome"] != "pass" for case in acceptance.cases))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default="deepseek-flash")
    parser.add_argument("--case", action="append", default=[], choices=(
        "ordinary", "time", "math", "weather", "lists", "sessions", "extraction", "memory",
        "outage", "workspace", "auth-and-encryption", "03_daily.mp3", "06_ask.mp3", "reminder",
    ))
    args = parser.parse_args()
    key = os.getenv("LENS_LLM_API_KEY") or os.getenv("DEEPSEEK_API_KEY") or os.getenv("OPENAI_API_KEY")
    if not key:
        parser.error("A DeepSeek model credential is required")
    os.umask(0o077)
    dev = Path.home() / "dev"
    state = Path(tempfile.mkdtemp(prefix=".lens-personal-e2e-", dir=dev))
    scratch = Path(tempfile.mkdtemp(prefix="lens-e2e-fixture-", dir=dev))
    print(f"Isolated test state {state}", flush=True)
    try:
        return asyncio.run(run(TestStack(state, scratch, args.model, key), set(args.case)))
    finally:
        shutil.rmtree(scratch)


if __name__ == "__main__":
    raise SystemExit(main())
