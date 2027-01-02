"""Shared Pixiv work classification; V10 ORM lives in app.models.v10."""
import enum


class WorkType(str, enum.Enum):
    ILLUST = "illust"
    MANGA = "manga"
    UGOIRA = "ugoira"
    NOVEL = "novel"


def normalize_work_kind(value: WorkType | str) -> str:
    kind = WorkType(value)
    return "novel" if kind == WorkType.NOVEL else "illust"


def work_identity(kind: WorkType | str, pixiv_id: int | str) -> tuple[str, str]:
    return normalize_work_kind(kind), str(pixiv_id)


class WorkStatus(str, enum.Enum):
    ACTIVE = "active"
    DELETED = "deleted"
    RESTRICTED = "private"
    UNAVAILABLE = "unavailable"
    AUTH_REQUIRED = "auth_required"
    ERROR = "error"
