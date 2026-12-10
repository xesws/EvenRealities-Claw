"""Personal procedure management through the registered dispatcher."""
import asyncio

from .personal_skills import VIEW
from .tools import Capability, _t, registered_tool


async def _list(_args):
    view = VIEW.get()
    return view.catalog() + ("\n" + "\n".join(view.errors) if view.errors else "")


async def _use(args):
    item = VIEW.get().entries.get(args["name"])
    if not item:
        raise ValueError("Skill not registered")
    return item.instructions


def _editor(action):
    async def edit(args):
        view = VIEW.get()
        name = await asyncio.to_thread(view.store.change, view, action, args)
        verb = {"create": _t("已创建", "Created"), "update": _t("已更新", "Updated"),
                "delete": _t("已删除", "Deleted")}[action]
        return _t(f"{verb}技能 {name}，下一条消息生效。", f"{verb} skill {name}. Effective next turn.")
    return edit


SKILL_TOOLS = (
    registered_tool(name="list_skills", capability=Capability.READ, budget_ms=1000, handler=_list, label=_t("技能", "Skill")),
    registered_tool(name="use_skill", capability=Capability.READ, budget_ms=1000, handler=_use, label=_t("技能", "Skill")),
    *(registered_tool(name=f"{action}_skill", capability=Capability.WRITE, budget_ms=2000,
                      handler=_editor(action), label=_t("技能", "Skill"), resources=("lens://personal-skills",))
      for action in ("create", "update", "delete")),
)
