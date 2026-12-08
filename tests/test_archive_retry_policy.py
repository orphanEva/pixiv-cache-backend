from __future__ import annotations

import httpx

from app.core.config import get_settings
from app.core.errors import (
    ArchiveStorageError,
    PixivAuthError,
    PixivNotFoundError,
    PixivRemoteError,
    PixivUnavailableError,
    is_retryable_archive_error,
)
from app.services.archive_jobs import ArchiveJobQueue


def _http_status_error(status_code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://example.invalid/test")
    response = httpx.Response(status_code, request=request)
    return httpx.HTTPStatusError(
        f"status {status_code}",
        request=request,
        response=response,
    )


def test_archive_retry_policy_only_retries_transient_failures():
    assert is_retryable_archive_error(PixivUnavailableError("temporary")) is True
    assert is_retryable_archive_error(PixivRemoteError("unknown upstream")) is True
    assert is_retryable_archive_error(_http_status_error(503)) is True
    assert is_retryable_archive_error(_http_status_error(429)) is True
    assert is_retryable_archive_error(_http_status_error(404)) is False
    assert is_retryable_archive_error(PixivNotFoundError("gone")) is False
    assert is_retryable_archive_error(PixivAuthError("bad credential")) is False
    assert is_retryable_archive_error(ArchiveStorageError("disk full")) is False
    assert is_retryable_archive_error(ValueError("bad archive")) is False


def test_archive_retry_delay_is_exponential_and_capped():
    settings = get_settings()
    old_base = settings.archive_job_retry_base_seconds
    old_max = settings.archive_job_retry_max_seconds
    settings.archive_job_retry_base_seconds = 30
    settings.archive_job_retry_max_seconds = 120
    try:
        queue = ArchiveJobQueue(redis_client=None)
        assert queue.retry_delay_seconds(1) == 30
        assert queue.retry_delay_seconds(2) == 60
        assert queue.retry_delay_seconds(3) == 120
        assert queue.retry_delay_seconds(10) == 120
    finally:
        settings.archive_job_retry_base_seconds = old_base
        settings.archive_job_retry_max_seconds = old_max


def test_only_known_shared_dictionary_duplicate_keys_are_retryable():
    from sqlalchemy.exc import IntegrityError
    def duplicate(key):
        return IntegrityError("INSERT", {}, Exception(1062, f"Duplicate entry 'x' for key '{key}'"))
    assert is_retryable_archive_error(duplicate("tags.uk_tag_name"))
    assert is_retryable_archive_error(duplicate("sync_sources.uk_sync_source_identity"))
    assert not is_retryable_archive_error(duplicate("works.PRIMARY"))
    assert not is_retryable_archive_error(IntegrityError("INSERT", {}, Exception(1452, "foreign key")))


def test_auxiliary_denials_are_not_global_work_deletions():
    from app.core.errors import archive_dead_reason, PixivRestrictedError
    for exc, reason in [
        (PixivRestrictedError("denied"), "account_access_restricted"),
        (PixivNotFoundError("not visible"), "account_visibility_unverified"),
    ]:
        assert not is_retryable_archive_error(exc)
        assert archive_dead_reason(exc, account_index=1, retryable=False) == reason
        assert archive_dead_reason(exc, account_index=0, retryable=False) == "non_retryable"
