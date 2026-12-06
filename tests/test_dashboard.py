from pathlib import Path
import json

from app.api.dashboard import PUBLIC_ASSETS, STATIC, ModeUpdate, StageRequest, read_log_tail
from pydantic import ValidationError
import pytest


def test_static_dashboard_files_and_allowlist():
    assert PUBLIC_ASSETS == {"/dashboard", "/dashboard/", "/dashboard/app.js", "/dashboard/style.css"}
    assert all((STATIC / p).is_file() for p in ("index.html", "app.js", "style.css"))
    assert "/api/dashboard/ai/settings" not in PUBLIC_ASSETS


def test_ai_input_validation():
    assert ModeUpdate(annotation_mode="manual", audio_mode="automatic").audio_mode == "automatic"
    with pytest.raises(ValidationError):
        ModeUpdate(annotation_mode="invalid", audio_mode="manual")
    with pytest.raises(ValidationError):
        StageRequest(action="annotate", work_ids=[])
    with pytest.raises(ValidationError):
        StageRequest(action="audio", work_ids=list(range(101)))


def test_log_tail_omits_exception_and_raw_url(tmp_path: Path):
    path = tmp_path / "api.jsonl"
    entries = [
        {"level": "INFO", "message": "http_request", "job_id": "1", "exception": "secret"},
        {"level": "ERROR", "message": "HTTP GET https://example.invalid/?token=secret", "error_type": "TimeoutError", "headers": "secret"},
    ]
    path.write_text("\n".join(json.dumps(e) for e in entries), encoding="utf-8")
    out = read_log_tail(path, 100, "ERROR")
    assert out == [{"level": "ERROR", "error_type": "TimeoutError", "message": "[detail omitted]"}]
    assert read_log_tail(path, 1, None) == out
