import json
import logging

from app.core.logging import JsonFormatter, job_id_ctx, source_id_ctx
from scripts.run_services import SERVICES, service_env


def test_unified_services_have_separate_log_files(monkeypatch, tmp_path):
    monkeypatch.setenv("PIXIV_LOG_DIR", str(tmp_path))
    assert set(SERVICES) == {"api", "archive", "sync", "media", "integrity"}
    paths = set()
    for name in [*SERVICES, "supervisor"]:
        env = service_env(name)
        assert env["PIXIV_LOG_COMPONENT"] == name
        paths.add(env["LOG_FILE"])
    assert len(paths) == 6


def test_json_formatter_preserves_job_and_source_context(monkeypatch):
    from app.core.config import get_settings

    secret = 'quoted"secret\\value'
    monkeypatch.setattr(get_settings(), "api_key", secret)
    monkeypatch.setenv("PIXIV_LOG_COMPONENT", "sync")
    token = job_id_ctx.set("job-123")
    source_token = source_id_ctx.set(7)
    try:
        record = logging.LogRecord("test", logging.INFO, __file__, 1,
                                   "author page", (), None)
        record.author_id = 42
        record.path = "/test/" + secret
        payload = json.loads(JsonFormatter().format(record))
        assert payload["component"] == "sync"
        assert payload["job_id"] == "job-123"
        assert payload["source_id"] == 7
        assert payload["author_id"] == 42
        assert payload["path"] == "/test/[REDACTED]"
    finally:
        source_id_ctx.reset(source_token)
        job_id_ctx.reset(token)
