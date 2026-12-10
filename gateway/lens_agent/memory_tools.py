"""Long-term memory tool handlers."""
from __future__ import annotations

import json

import aiohttp

from .memory_client import MEMORY
from .tools import Capability, Tool, _t, registered_tool


async def _call(action: str, args: dict) -> str:
    client = MEMORY.get()
    if client is None:
        raise RuntimeError(_t("记忆服务未启用", "Memory service is disabled"))
    try:
        if action == "recall":
            matches = await client.recall(str(args.get("query", "")), timeout=0.6)
            bounded = [dict(key=row["key"], text=row["text"][:160]) for row in matches]
            return json.dumps(bounded, ensure_ascii=False)
        await client.request(action, args, timeout=0.6)
        client.invalidate_profile()
    except aiohttp.ClientResponseError as exc:
        if exc.status == 400:
            raise ValueError(_t("记忆不存在或参数无效", "Memory not found or invalid input")) from None
        raise RuntimeError(_t("记忆服务暂不可用", "Memory service unavailable")) from None
    except (aiohttp.ClientError, TimeoutError):
        raise RuntimeError(_t("记忆服务暂不可用", "Memory service unavailable")) from None
    return {
        "remember": _t("已保存这条长期记忆。", "Saved to long-term memory."),
        "correct": _t("已纠正这条长期记忆。", "Updated the memory."),
        "forget": _t("已忘记这条长期记忆。", "Forgot the memory."),
    }[action]


def _tool(action: str, label: str) -> Tool:
    async def handle(args: dict) -> str:
        return await _call(action, args)

    write = action != "recall"
    return registered_tool(
        name=f"memory_{action}", capability=Capability.WRITE if write else Capability.READ,
        budget_ms=800,
        handler=handle, label=label, resources=("lens://memory",) if write else (),
    )


MEMORY_TOOLS = (
    _tool("remember", _t("记忆", "Remember")),
    _tool("recall", _t("回忆", "Recall")),
    _tool("correct", _t("纠正", "Correct")),
    _tool("forget", _t("忘记", "Forget")),
)
