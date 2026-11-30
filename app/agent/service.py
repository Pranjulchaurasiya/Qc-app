"""Agent runner as its own service (production): python -m app.agent.service

Set AGENT_RUNNER=service on the API so it only queues jobs, then run one or more of these (same DATABASE_URL
and LiveKit settings). Several runners can share the work: the database makes sure each job runs once.
Stopping it (Ctrl+C / SIGTERM) hands its running agents back so another runner restarts them.
"""
import asyncio
import logging
import signal

from app.agent.runner import AgentRunner
from app.core.logging_setup import setup_logging
from app.core.migrate import upgrade_database
from app.services import video


async def _main() -> None:
    runner = AgentRunner()
    task = asyncio.create_task(runner.run_forever())
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, task.cancel)
        except (NotImplementedError, RuntimeError):   # Windows: Ctrl+C raises KeyboardInterrupt instead
            pass
    try:
        await task
    except asyncio.CancelledError:
        pass


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")   # libraries
    setup_logging()   # app loggers: LOG_LEVEL / LOG_FORMAT, same as the API
    if not video.livekit_enabled():
        raise SystemExit("LiveKit is not configured (LIVEKIT_URL / LIVEKIT_API_KEY / LIVEKIT_API_SECRET)")
    upgrade_database()
    try:
        asyncio.run(_main())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
