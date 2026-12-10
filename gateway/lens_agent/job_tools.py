"""Bind Codex tools to the authenticated chat and its available snapshot sources."""
import json
import os
from pathlib import Path

from . import jobs
from .tools import Capability, registered_tool, _t


def projects() -> list[str]:
    return [path.name for entry in os.getenv("LENS_WORKSPACE_WRITE_ROOTS", "").split(":")
            if entry and (path := Path(entry)).parent == Path("/workspace")]


async def _submit(args):
    ctx = jobs.CONTEXT.get()
    if not ctx:
        raise RuntimeError("Codex jobs unavailable")
    project = args.get("project", "")
    if project and project not in projects():
        raise ValueError(f"Unknown snapshot source. For a new task omit project. Configured sources: {projects()}")
    item = await ctx.store.run(jobs.submit, ctx.store, ctx, args["prompt"], project)
    if ctx.changed:
        await ctx.changed(ctx.device)
    return _t(f"后台任务 {item['id'][:8]} 已提交，可在手机后台任务中查看。",
              f"Submitted background job {item['id'][:8]}. Open Background jobs for delivery.")


async def _status(args):
    ctx = jobs.CONTEXT.get()
    if not ctx:
        raise RuntimeError("Codex jobs unavailable")
    if args.get("job_id"):
        row = await ctx.store.run(jobs.detail, ctx.store, ctx.device, args["job_id"])
        return json.dumps(row, ensure_ascii=False)
    page = await ctx.store.run(jobs.snapshot, ctx.store, ctx.device)
    return json.dumps({"counts": page["counts"], "jobs": page["items"][:8]}, ensure_ascii=False)


JOB_TOOLS = (
    registered_tool(name="codex_submit", capability=Capability.WRITE, budget_ms=1000, handler=_submit,
                    label=_t("委派", "Delegate"), resources=("lens://codex-jobs",)),
    registered_tool(name="codex_status", capability=Capability.READ, budget_ms=1000, handler=_status,
                    label=_t("任务", "Jobs")),
)
