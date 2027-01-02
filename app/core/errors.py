from __future__ import annotations

import httpx
from sqlalchemy.exc import DisconnectionError, IntegrityError, OperationalError


class PixivRemoteError(Exception):
    """Pixiv 远端请求的基础异常。"""

    status_code = 502


class PixivNotFoundError(PixivRemoteError):
    """Pixiv 作品不存在或已删除。"""

    status_code = 404


class AmbiguousWorkError(PixivRemoteError):
    """A legacy numeric ID needs its novel/illustration namespace."""

    status_code = 409


class PixivRestrictedError(PixivRemoteError):
    """Pixiv 作品受限、私密或当前账号无权访问。"""

    status_code = 403


class PixivAuthError(PixivRemoteError):
    """Pixiv 认证失败，自动恢复后仍无法继续。"""

    status_code = 401


class PixivUnavailableError(PixivRemoteError):
    """Pixiv 暂时不可用，例如限流、超时或临时服务故障。"""

    status_code = 503


class PixivRemotePausedError(PixivUnavailableError):
    """Local request gate stopped remote requests; not an account failure."""


class PixivRateLimitedError(PixivUnavailableError):
    """Upstream rate limit, governed by the shared request cooldown."""


class PixivRequestGateUnavailableError(PixivUnavailableError):
    """Local request limiter could not safely admit a request."""


class PixivAuthenticationError(PixivAuthError):
    """Credential or configured identity failure, not a work denial."""


class PixivAuthenticationUnavailableError(PixivUnavailableError):
    """Authentication infrastructure unavailable, not a work-level error."""


class ArchiveStorageError(PixivRemoteError):
    """本地归档存储不可写或剩余空间不足。"""

    status_code = 507


class ArchiveMaintenanceError(PixivUnavailableError):
    """归档写入租约失效，当前写操作必须停止并稍后重试。"""

    status_code = 503


def is_shared_insert_conflict(exc: Exception) -> bool:
    """Only known shared-dictionary collisions are retryable, not all 1062s."""
    if not isinstance(exc, IntegrityError):
        return False
    args = getattr(exc.orig, "args", ())
    if not args or str(args[0]) != "1062":
        return False
    message = str(args[1]) if len(args) > 1 else ""
    # MySQL may qualify an index with the table name.
    return any(f"for key '{key}'" in message for key in (
        "tags.uk_tag_name", "uk_tag_name", "sync_sources.uk_sync_source_identity",
        "uk_sync_source_identity",
    ))


def archive_dead_reason(exc: Exception, *, account_index: int, retryable: bool) -> str:
    # An auxiliary denial is not evidence that a work was globally deleted.
    # Keep it terminal for review; do not reroute a denial to another account.
    if account_index and isinstance(exc, (PixivRestrictedError, PixivNotFoundError)):
        return "account_access_restricted" if isinstance(exc, PixivRestrictedError) else "account_visibility_unverified"
    return "retry_exhausted" if retryable else "non_retryable"


def is_retryable_archive_error(exc: Exception) -> bool:
    """判断归档任务失败是否适合自动重试。

    明确的不存在、权限限制、认证失败、磁盘空间不足和参数/数据格式问题
    不自动重试；网络、Pixiv 临时不可用、维护竞态和未知上游 502 类错误
    可以进入指数退避重试。
    """
    if isinstance(
        exc,
        (
            PixivNotFoundError,
            PixivRestrictedError,
            PixivAuthError,
            ArchiveStorageError,
            ValueError,
            PermissionError,
        ),
    ):
        return False
    if isinstance(exc, IntegrityError):
        return is_shared_insert_conflict(exc)
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        return status in {408, 425, 429} or status >= 500
    if isinstance(
        exc,
        (
            PixivUnavailableError,
            ArchiveMaintenanceError,
            httpx.RequestError,
            TimeoutError,
            ConnectionError,
            OperationalError,
            DisconnectionError,
        ),
    ):
        return True
    return type(exc) is PixivRemoteError


class PrimaryArchiveRequired(Exception):
    """Local routing condition, not an upstream denial or retryable rate-limit error."""
