"""Pure async orchestrator — no terminal I/O.

Called as a Textual worker from app.py. Reads from message_queue,
drives the agent loop, handles resets.
"""

import asyncio
import logging
from collections.abc import Callable

from . import store
from .agent import run_agent_loop
from .events import EventType, emit
from .memory import summarize_if_needed
from .queue import RESET_SENTINEL, MessageQueue
from .session import Session

logger = logging.getLogger(__name__)


def _reset(session: Session, system_prompt: str) -> None:
    logger.debug("Session reset")
    session.reset()
    session.messages = [{"role": "system", "content": system_prompt}]


async def orchestrate(
    message_queue: MessageQueue,
    session: Session,
    system_prompt: str,
    set_agent_running: Callable[[bool], None],
) -> None:
    """
    Main orchestration loop.

    Waits for messages from the queue, runs the agent loop,
    and repeats. Handles /reset via the reset sentinel.
    Only processes str items — ignores anything else (Textual internal events).

    A session that was restored from disk arrives with its history already in
    place, and that history is kept; a new one starts from the system prompt.
    """
    if not session.messages:
        session.messages = [{"role": "system", "content": system_prompt}]

    # Messages typed while a run is in flight reach the agent loop through this,
    # so they steer the run at its next step instead of waiting for it to end.
    session.inbox = message_queue

    while True:
        try:
            item = await message_queue.get()
        except asyncio.CancelledError:
            break

        if not isinstance(item, str):
            continue

        # Take everything that is waiting and run it as one request. A reset
        # anywhere in the batch wipes what came before it: whoever typed a
        # message and then /reset wants a clean slate, not that message replayed
        # into one.
        batch = [item]
        while not message_queue.empty():
            try:
                queued = message_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if isinstance(queued, str):
                batch.append(queued)

        if RESET_SENTINEL in batch:
            _reset(session, system_prompt)
            last_reset = len(batch) - 1 - batch[::-1].index(RESET_SENTINEL)
            batch = batch[last_reset + 1 :]
        if not batch:
            emit(EventType.QUEUE_UPDATE, count=0)
            continue

        for msg in batch[1:]:
            emit(EventType.STATUS, text=f"[Queued] {msg}")
        user_input = "\n".join(batch)

        # Clear queue count
        emit(EventType.QUEUE_UPDATE, count=0)

        # Add to conversation
        logger.debug("User message received (%d chars)", len(user_input))
        session.add_user_message(user_input)
        await summarize_if_needed(session)
        session.interrupt_event.clear()

        # Run agent loop
        set_agent_running(True)
        try:
            await run_agent_loop(session)
        except Exception:
            logger.exception("Agent loop crashed")
            emit(EventType.SUPERVISOR_ERROR, error="Agent loop crashed. See the supervis log file for the traceback.")
            store.save_if_enabled(session)
        finally:
            set_agent_running(False)
            logger.debug("Agent loop finished")
