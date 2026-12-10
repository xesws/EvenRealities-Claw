"""Single entry point for model-selected tools."""
from __future__ import annotations

import asyncio
import json
from typing import Awaitable, Callable

from . import policy, tools
from .audit import Audit
from .llm.base import ToolCall
from .skills import Skill


def _unpack(call: ToolCall) -> tuple[ToolCall, bool, dict]:
    if call.name != "dispatch":
        raise ValueError("Use dispatch to call a registered tool")
    envelope = json.loads(call.arguments)
    if not isinstance(envelope, dict) or envelope.keys() - {"name", "arguments", "describe"}:
        raise ValueError("Expected name, optional arguments and optional describe")
    name = envelope.get("name")
    args = envelope.get("arguments", {})
    describe = envelope.get("describe", False)
    if not isinstance(name, str) or not name or not isinstance(args, dict) or type(describe) is not bool:
        raise ValueError("Invalid dispatch name, arguments or describe flag")
    return ToolCall(call.id, name, json.dumps(args, ensure_ascii=False)), describe, args


async def dispatch(skill: Skill, call: ToolCall, *, session_key: str, audit: Audit, deadline: float,
                   emit: Callable[[str, dict], Awaitable[None]]) -> tools.ToolResult:
    """Resolve the model's call against this runtime, then inspect or execute its handler."""
    try:
        describe = False
        if skill.name == "personal":
            call, describe, args = _unpack(call)
        policy.check(skill, call.name)
        tool = tools.REGISTRY[call.name]
        if describe:
            return tools.ToolResult(call.id, "describe_tool", json.dumps(tool.schema(), ensure_ascii=False), True, 0)
        if skill.name == "personal":
            tools.validate_arguments(tool, args)
    except (ValueError, TypeError, policy.PolicyDenied) as exc:
        audit.denied(session_key, skill.name, call.name, str(exc))
        return tools.ToolResult(call.id, call.name, str(exc), False, 0)

    await emit("tool", {"tool": {"name": call.name, "label": tools.label_of(call.name), "phase": "start"}})
    try:
        result = await tools.invoke(call.name, call.id, call.arguments, deadline=deadline)
    except asyncio.CancelledError:
        audit.record(session_key, skill.name, call.name, call.arguments, "（执行中被打断）", False, 0)
        raise
    except Exception as exc:
        audit.record(session_key, skill.name, call.name, call.arguments, type(exc).__name__, False, 0)
        raise
    audit.record(session_key, skill.name, call.name, call.arguments, result.content, result.ok, result.elapsed_ms)
    return result
