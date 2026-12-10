from .places import nearby
from .tools import Capability, _t, registered_tool

PLACES_NEARBY = registered_tool(name="places_nearby", capability=Capability.READ, budget_ms=5000,
                                handler=nearby, label=_t("地点", "Places"))
