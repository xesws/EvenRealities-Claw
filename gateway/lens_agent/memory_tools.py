"""Tools are available only to explicitly routed memory turns."""
from __future__ import annotations

import json

import aiohttp

from .memory_client import MEMORY
from .tools import Capability, Tool, _t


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


def _tool(action: str, description: str, label: str, fields: tuple[str, ...]) -> Tool:
    async def handle(args: dict) -> str:
        return await _call(action, args)

    write = action != "recall"
    properties = {field: {"type": "string"} for field in fields}
    if action == "remember":
        properties["kind"] = {"type": "string", "enum": ["fact", "preference", "project"]}
    return Tool(
        name=f"memory_{action}", description=description,
        capability=Capability.WRITE if write else Capability.READ,
        budget_ms=800,
        parameters={
            "type": "object", "properties": properties,
            "required": list(fields),
        },
        handler=handle, label=label, resources=("lens://memory",) if write else (),
    )


MEMORY_TOOLS = (
    _tool("remember", "Save one durable fact the user explicitly asked you to remember. "
          "Use a stable subject and attribute for the key.", _t("记忆", "Remember"), ("key", "text")),
    _tool("recall", "Find relevant long-term memories. Results include the exact key.",
          _t("回忆", "Recall"), ("query",)),
    _tool("correct", "Correct the text of a memory, using the exact key from recall.",
          _t("纠正", "Correct"), ("key", "text")),
    _tool("forget", "Forget one memory the user asked to remove, using its exact key from recall.",
          _t("忘记", "Forget"), ("key",)),
)
