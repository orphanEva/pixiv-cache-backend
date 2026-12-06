"""Check backend readiness and all four independent worker heartbeats."""
import json
import urllib.request

import redis

from app.core.config import get_settings


def main() -> int:
    settings = get_settings()
    try:
        with urllib.request.urlopen("http://127.0.0.1:8000/health/ready", timeout=4) as response:
            if json.load(response).get("status") != "ok":
                return 1
        keys = [
            settings.archive_worker_heartbeat_key,
            settings.sync_worker_heartbeat_key,
            f"{settings.media_job_prefix.rstrip(':')}:worker:healthy",
            settings.integrity_worker_heartbeat_key,
        ]
        with redis.Redis.from_url(settings.redis_url, socket_timeout=3, socket_connect_timeout=3) as client:
            return 0 if all(client.mget(keys)) else 1
    except Exception:
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
