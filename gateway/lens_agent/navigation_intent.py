"""The model requests a navigation action on its current device."""
from collections.abc import Awaitable, Callable
from contextvars import ContextVar

REQUEST: ContextVar[Callable[[dict], Awaitable[dict]] | None] = ContextVar("navigation_request", default=None)
