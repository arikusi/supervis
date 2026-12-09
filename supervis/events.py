"""Event bus for decoupling business logic from UI.

Business logic modules (agent, claude, tools) call emit() with typed events.
The UI layer subscribes and renders. No business logic file imports UI modules.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum, auto

logger = logging.getLogger(__name__)


class EventType(Enum):
    # Supervisor model turns
    SUPERVISOR_START = auto()
    SUPERVISOR_THINKING = auto()
    SUPERVISOR_TOKEN = auto()
    SUPERVISOR_REASONING = auto()
    SUPERVISOR_DONE = auto()
    SUPERVISOR_ERROR = auto()
    SUPERVISOR_RETRY = auto()

    # Claude Code subprocess
    CLAUDE_START = auto()
    CLAUDE_TEXT = auto()
    CLAUDE_TOOL = auto()
    CLAUDE_DONE = auto()
    CLAUDE_ERROR = auto()
    CLAUDE_QUIET = auto()  # the worker has been silent for a while but is still within its budget

    # Goal state
    PLAN_UPDATE = auto()
    VERIFY_START = auto()
    VERIFY_RESULT = auto()
    RUN_OUTCOME = auto()  # one user request has ended: done, blocked, stuck, ...

    # Non-claude tool execution
    TOOL_EXEC = auto()

    # System
    STATUS = auto()
    INTERRUPT = auto()
    QUEUE_UPDATE = auto()
    SUMMARY = auto()
    MODEL_SWITCH = auto()


@dataclass
class Event:
    type: EventType
    data: dict = field(default_factory=dict)


# Module-level subscriber list
_subscribers: list[Callable[[Event], None]] = []


def subscribe(fn: Callable[[Event], None]) -> None:
    _subscribers.append(fn)


def unsubscribe(fn: Callable[[Event], None]) -> None:
    import contextlib

    with contextlib.suppress(ValueError):
        _subscribers.remove(fn)


def emit(event_type: EventType, **data) -> None:
    logger.debug("emit %s", event_type.name)
    event = Event(type=event_type, data=data)
    for fn in _subscribers:
        try:
            fn(event)
        except Exception:
            logger.exception("Event subscriber %s raised an error", getattr(fn, "__name__", fn))
