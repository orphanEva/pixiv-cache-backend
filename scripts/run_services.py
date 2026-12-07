"""Run all persistent backend services in one Linux container.

An unexpected primary service exit terminates the stack. Optional pool
workers restart independently.
SIGTERM is forwarded for a graceful worker shutdown. MCP is stdio and is
started on demand by the client via docker compose exec -T.
"""
from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

SERVICES = {
    "api": ["-m", "scripts.run_api"],
    "archive": ["-m", "app.workers.archive_worker"],
    "sync": ["-m", "app.workers.sync_worker"],
    "media": ["-m", "app.workers.media_worker"],
    "integrity": ["-m", "app.workers.integrity_worker"],
}


def service_env(name: str, profile=None) -> dict[str, str]:
    from app.workers.pool import child_environment
    env = child_environment(os.environ, profile)
    log_dir = env.get("PIXIV_LOG_DIR", "/var/log/pixiv")
    env["PIXIV_LOG_COMPONENT"] = name
    env["LOG_FILE"] = str(Path(log_dir) / (name + ".jsonl")) if log_dir else ""
    env["PYTHONUNBUFFERED"] = "1"
    return env


def stop_children(children: dict[str, subprocess.Popen], grace: float) -> None:
    for process in children.values():
        if process.poll() is None:
            try:
                process.terminate()
            except ProcessLookupError:
                pass
    deadline = time.monotonic() + grace
    while any(process.poll() is None for process in children.values()) and time.monotonic() < deadline:
        time.sleep(0.25)
    for process in children.values():
        # Children run in their own process groups, including any FFmpeg subprocess.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    for process in children.values():
        process.wait()


def main() -> int:
    # Keep configured profile credentials in the supervisor only; child_environment filters them.
    os.environ.update(service_env("supervisor"))
    from app.core.logging import configure_logging
    configure_logging()
    logger = logging.getLogger("pixiv.supervisor")
    stopping = False

    def request_stop(signum, frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    children = {}
    failed = False
    extra_services = {}
    retry_at = {}
    try:
        from app.core.config import get_settings
        from app.workers.pool import profiles
        for profile in profiles(get_settings(), os.environ):
            for role in ("archive", "sync"):
                extra_services[f"{role}-pool-{profile.index}"] = (SERVICES[role], profile)
        if get_settings().schema_check_on_startup:
            from app.core.schema_version import ensure_schema_version, ensure_author_graph_schema
            from app.db.session import engine

            async def preflight():
                try:
                    await ensure_schema_version(engine)
                    await ensure_author_graph_schema(engine)
                finally:
                    await engine.dispose()

            asyncio.run(preflight())
        for name, args in SERVICES.items():
            if stopping:
                break
            children[name] = subprocess.Popen(
                [sys.executable, *args], env=service_env(name), start_new_session=True)
            logger.info("service_started", extra={"service": name})
        while not stopping:
            for name, (args, profile) in extra_services.items():
                if stopping:
                    break
                process = children.get(name)
                if process is not None and process.poll() is not None:
                    logger.warning("pool_worker_exited", extra={"service": name, "returncode": process.returncode})
                    # Clean up any surviving helper in this worker process group.
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    del children[name]
                    retry_at[name] = time.monotonic() + 15
                    process = None
                if process is None and time.monotonic() >= retry_at.get(name, 0):
                    try:
                        children[name] = subprocess.Popen([sys.executable, *args],
                            env=service_env(name, profile), start_new_session=True)
                        logger.info("pool_worker_started", extra={"service": name})
                    except OSError:
                        logger.warning("pool_worker_start_failed", extra={"service": name})
                        retry_at[name] = time.monotonic() + 15
            for name, process in list(children.items()):
                if name in extra_services:
                    continue
                code = process.poll()
                if code is not None:
                    logger.error("service_exited_unexpectedly",
                                 extra={"service": name, "returncode": code})
                    failed = True
                    break
            if failed:
                break
            time.sleep(0.5)
    except Exception:
        failed = True
        logger.exception("service_supervisor_failed")
    finally:
        grace = 60 if failed else max(1, int(os.getenv("PIXIV_SHUTDOWN_GRACE_SECONDS", "1500")))
        logger.info("service_stack_stopping", extra={"reason": "child_exit" if failed else "signal"})
        stop_children(children, grace)
        logger.info("service_stack_stopped")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
