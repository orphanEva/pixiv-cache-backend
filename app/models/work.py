"""ORM for the manually managed pixiv_archive schema.

Keep these columns in sync with sql/pixiv_archive.sql. No runtime create_all.
"""
from __future__ import annotations
import enum
from datetime import datetime
from sqlalchemy import (
    BigInteger, Boolean, DateTime, Enum, ForeignKey, ForeignKeyConstraint, CheckConstraint, Index, Integer, JSON,
    String, Text, UniqueConstraint, text
)
from sqlalchemy.dialects.mysql import MEDIUMTEXT, INTEGER as MYSQL_INTEGER, BIGINT as MYSQL_BIGINT
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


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


def _default_work_kind(context) -> str:
    params = context.get_current_parameters()
    return normalize_work_kind(params.get("type") or params.get("work_type") or "illust")


class WorkStatus(str, enum.Enum):
    ACTIVE = "active"
    DELETED = "deleted"
    RESTRICTED = "private"
    UNAVAILABLE = "unavailable"
    AUTH_REQUIRED = "auth_required"
    ERROR = "error"


class SyncSourceType(str, enum.Enum):
    AUTHOR = "author"
    BOOKMARKS = "bookmarks"
    NOVEL_SERIES = "novel_series"
    MANGA_SERIES = "manga_series"
    FOLLOWED_SERIES = "followed_series"
    # Preserve the legacy novel-only watchlist rows and HTTP route.
    WATCHLIST = "watchlist"
    FOLLOWED_AUTHORS = "followed_authors"


class SyncRestrict(str, enum.Enum):
    PUBLIC = "public"
    PRIVATE = "private"


def db_enum(enum_class):
    return Enum(enum_class, values_callable=lambda cls: [v.value for v in cls], native_enum=True)


class SchemaVersion(Base):
    __tablename__ = "schema_version"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    applied_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=text("CURRENT_TIMESTAMP")
    )


class Series(Base):
    __tablename__ = "series"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    type: Mapped[str] = mapped_column(Enum("novel", "manga"), primary_key=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    caption: Mapped[str | None] = mapped_column(Text)
    author_id: Mapped[str] = mapped_column(String(32), nullable=False)
    author_name: Mapped[str] = mapped_column(String(128), nullable=False)
    published_total: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    is_completed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=text("CURRENT_TIMESTAMP"))
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=text("CURRENT_TIMESTAMP"))
    __table_args__ = (Index("idx_series_author", "author_id"),)



class SeriesMember(Base):
    """发现后即可持久化的系列成员；以(系列类型、系列ID、作品ID)唯一识别。"""
    __tablename__ = "series_members"
    series_type: Mapped[str] = mapped_column(Enum("novel", "manga"), primary_key=True)
    series_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    work_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    series_order: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(
        Enum("discovered", "queued", "archived", "failed"),
        nullable=False, default="discovered",
    )
    last_error: Mapped[str | None] = mapped_column(String(1000))
    discovered_at: Mapped[datetime] = mapped_column(DateTime, server_default=text("CURRENT_TIMESTAMP"))
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=text("CURRENT_TIMESTAMP"))
    __table_args__ = (
        ForeignKeyConstraint(["series_type", "series_id"], ["series.type", "series.id"], ondelete="CASCADE", name="fk_series_member_parent"),
        Index("idx_series_members_status", "series_type", "series_id", "status"),
        Index("idx_series_members_work", "work_id"),
    )


class Tag(Base):
    __tablename__ = "tags"
    id: Mapped[int] = mapped_column(Integer().with_variant(MYSQL_INTEGER(unsigned=True), 'mysql'), primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    translated_name: Mapped[str | None] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=text("CURRENT_TIMESTAMP"))


class PixivWork(Base):
    __tablename__ = "works"
    work_kind: Mapped[str] = mapped_column(Enum("illust", "novel"), primary_key=True, default=_default_work_kind)
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    work_type: Mapped[WorkType] = mapped_column("type", db_enum(WorkType), nullable=False)
    status: Mapped[WorkStatus] = mapped_column(db_enum(WorkStatus), nullable=False, default=WorkStatus.ACTIVE)
    status_reason: Mapped[str | None] = mapped_column(String(1000))
    x_restrict: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    is_ai: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    series_type: Mapped[str | None] = mapped_column(Enum("novel", "manga"), nullable=True)
    series_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    series_order: Mapped[int | None] = mapped_column(Integer)
    title: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    caption: Mapped[str | None] = mapped_column(Text)
    author_id: Mapped[str] = mapped_column(String(32), nullable=False, default="0")
    author_name: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    page_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    remote_created_at: Mapped[datetime | None] = mapped_column("remote_create_at", DateTime)
    remote_updated_at: Mapped[datetime | None] = mapped_column("remote_update_at", DateTime)
    novel_content: Mapped[str | None] = mapped_column(Text().with_variant(MEDIUMTEXT, 'mysql'))
    metadata_json: Mapped[dict | None] = mapped_column("raw_meta", JSON)
    version_token: Mapped[str] = mapped_column(String(64), nullable=False)
    current_version_no: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime)
    next_recheck_at: Mapped[datetime | None] = mapped_column(DateTime)
    cached_at: Mapped[datetime] = mapped_column("created_at", DateTime, server_default=text("CURRENT_TIMESTAMP"))
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=text("CURRENT_TIMESTAMP"))
    versions: Mapped[list["PixivVersion"]] = relationship(back_populates="work", cascade="all, delete-orphan")
    current_files: Mapped[list["CurrentFile"]] = relationship(back_populates="work", cascade="all, delete-orphan")
    __table_args__ = (
        Index("idx_type_status", "type", "status"),
        Index("idx_work_recheck", "status", "next_recheck_at", "last_checked_at"),
        CheckConstraint("(work_kind = 'novel' AND type = 'novel') OR (work_kind = 'illust' AND type IN ('illust','manga','ugoira'))", name="chk_work_namespace"),
        Index("idx_author_id", "author_id"),
        Index("idx_remote_update_at", "remote_update_at"),
        Index("idx_series_lookup", "series_type", "series_id", "series_order"),
        Index("idx_library_browse", "series_type", "series_id", "created_at"),
        Index("idx_browse_standalone", "series_id", "work_kind", "id", "created_at"),
        ForeignKeyConstraint(["series_type", "series_id"], ["series.type", "series.id"], ondelete="RESTRICT", name="fk_works_series"),
        CheckConstraint("(series_id IS NULL AND series_type IS NULL) OR (series_id IS NOT NULL AND series_type IS NOT NULL)", name="chk_work_series_pair"),
        CheckConstraint("series_type IS NULL OR (series_type = 'novel' AND type = 'novel') OR (series_type = 'manga' AND type = 'manga')", name="chk_work_series_kind"),
    )

    @property
    def pixiv_id(self) -> int:
        return int(self.id)


class PixivVersion(Base):
    __tablename__ = "work_history"
    work_kind: Mapped[str] = mapped_column(Enum("illust", "novel"), nullable=False)
    id: Mapped[int] = mapped_column("history_id", BigInteger().with_variant(MYSQL_BIGINT(unsigned=True), "mysql"), primary_key=True, autoincrement=True)
    work_id: Mapped[str] = mapped_column(String(32), nullable=False)
    version_no: Mapped[int] = mapped_column("version_num", Integer, nullable=False)
    version_token: Mapped[str] = mapped_column(String(64), nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    caption: Mapped[str | None] = mapped_column(Text)
    tags_snapshot: Mapped[list | None] = mapped_column(JSON)
    remote_updated_at: Mapped[datetime | None] = mapped_column("remote_update_at", DateTime)
    novel_content: Mapped[str | None] = mapped_column(MEDIUMTEXT)
    metadata_json: Mapped[dict] = mapped_column("raw_meta", JSON, nullable=False)
    storage_path: Mapped[str] = mapped_column(String(1000), nullable=False)
    created_at: Mapped[datetime] = mapped_column("archived_at", DateTime, nullable=False)
    work: Mapped["PixivWork"] = relationship(back_populates="versions")
    assets: Mapped[list["PixivAsset"]] = relationship(back_populates="version", cascade="all, delete-orphan")
    __table_args__ = (
        ForeignKeyConstraint(["work_kind", "work_id"], ["works.work_kind", "works.id"], ondelete="CASCADE", name="fk_wh_work_id"),
        UniqueConstraint("work_kind", "work_id", "version_num", name="uk_work_version"),)


class PixivAsset(Base):
    __tablename__ = "work_history_files"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    version_id: Mapped[int] = mapped_column("history_id", BigInteger().with_variant(MYSQL_BIGINT(unsigned=True), "mysql"), ForeignKey("work_history.history_id", ondelete="CASCADE"), nullable=False)
    page_index: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    file_type: Mapped[str] = mapped_column(String(24), nullable=False, default="image")
    local_path: Mapped[str] = mapped_column("backup_path", String(1000), nullable=False)
    sha256: Mapped[str | None] = mapped_column("file_hash", String(64))
    size_bytes: Mapped[int] = mapped_column("file_size", BigInteger, nullable=False, default=0)
    remote_url: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=text("CURRENT_TIMESTAMP"))
    version: Mapped["PixivVersion"] = relationship(back_populates="assets")
    __table_args__ = (UniqueConstraint("history_id", "page_index", "file_type", name="uk_history_file_identity"),)


class CurrentFile(Base):
    __tablename__ = "work_files"
    work_kind: Mapped[str] = mapped_column(Enum("illust", "novel"), nullable=False)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    work_id: Mapped[str] = mapped_column(String(32), nullable=False)
    page_index: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    file_type: Mapped[str] = mapped_column(String(24), nullable=False)
    local_path: Mapped[str] = mapped_column("file_path", String(1000), nullable=False)
    size_bytes: Mapped[int] = mapped_column("file_size", BigInteger, nullable=False)
    sha256: Mapped[str | None] = mapped_column("file_hash", String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=text("CURRENT_TIMESTAMP"))
    work: Mapped["PixivWork"] = relationship(back_populates="current_files")
    __table_args__ = (
        ForeignKeyConstraint(["work_kind", "work_id"], ["works.work_kind", "works.id"], ondelete="CASCADE", name="fk_wf_work_id"),
        UniqueConstraint("work_kind", "work_id", "page_index", "file_type", name="uk_work_file_identity"),)


class WorkTagRelation(Base):
    __tablename__ = "work_tag_relation"
    work_kind: Mapped[str] = mapped_column(Enum("illust", "novel"), primary_key=True)
    work_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    tag_id: Mapped[int] = mapped_column(Integer().with_variant(MYSQL_INTEGER(unsigned=True), "mysql"), ForeignKey("tags.id", ondelete="CASCADE"), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=text("CURRENT_TIMESTAMP"))


    __table_args__ = (ForeignKeyConstraint(["work_kind", "work_id"], ["works.work_kind", "works.id"], ondelete="CASCADE", name="fk_wtr_work_id"),)


class SyncSource(Base):
    __tablename__ = "sync_sources"
    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(MYSQL_BIGINT(unsigned=True), "mysql"),
        primary_key=True,
        autoincrement=True,
    )
    source_type: Mapped[SyncSourceType] = mapped_column(
        "type", db_enum(SyncSourceType), nullable=False
    )
    remote_user_id: Mapped[str] = mapped_column(String(32), nullable=False)
    restrict_mode: Mapped[SyncRestrict] = mapped_column(
        db_enum(SyncRestrict), nullable=False, default=SyncRestrict.PUBLIC
    )
    include_illust: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    include_novel: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    expand_series: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    author_graph_depth: Mapped[int | None] = mapped_column(Integer, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    interval_seconds: Mapped[int] = mapped_column(
        Integer().with_variant(MYSQL_INTEGER(unsigned=True), "mysql"),
        nullable=False,
        default=21600,
    )
    frontier_json: Mapped[dict | None] = mapped_column(JSON)
    scan_state_json: Mapped[dict | None] = mapped_column(JSON)
    account_id: Mapped[str | None] = mapped_column(String(32))
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_error: Mapped[str | None] = mapped_column(String(1000))
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=text("CURRENT_TIMESTAMP")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=text("CURRENT_TIMESTAMP")
    )
    __table_args__ = (
        UniqueConstraint(
            "type", "remote_user_id", "restrict_mode",
            name="uk_sync_source_identity",
        ),
        Index("idx_sync_due", "enabled", "next_run_at"),
    )



class AuthorRelation(Base):
    """Observed author-to-author discovery edges, not remote write actions."""
    __tablename__ = "author_relations"
    source_author_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    target_author_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    relation: Mapped[str] = mapped_column(String(16), primary_key=True)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class WorkSource(Base):
    __tablename__ = "work_sources"
    work_kind: Mapped[str] = mapped_column(Enum("illust", "novel"), primary_key=True)
    work_id: Mapped[str] = mapped_column(
        String(32),
        primary_key=True,
    )
    source_id: Mapped[int] = mapped_column(
        BigInteger().with_variant(MYSQL_BIGINT(unsigned=True), "mysql"),
        ForeignKey("sync_sources.id", ondelete="CASCADE"),
        primary_key=True,
    )
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=text("CURRENT_TIMESTAMP")
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=text("CURRENT_TIMESTAMP")
    )
    __table_args__ = (
        ForeignKeyConstraint(["work_kind", "work_id"], ["works.work_kind", "works.id"], ondelete="CASCADE", name="fk_ws_work_id"),

        Index("idx_work_sources_source", "source_id", "last_seen_at"),
    )


class AccountMigrationState(Base):
    __tablename__ = "account_migration_state"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    active_user_id: Mapped[str] = mapped_column(String(32), nullable=False)
    activated_at: Mapped[datetime] = mapped_column(DateTime, server_default=text("CURRENT_TIMESTAMP"))


class AccountMigrationRun(Base):
    __tablename__ = "account_migration_runs"
    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(MYSQL_BIGINT(unsigned=True), "mysql").with_variant(Integer(), "sqlite"),
        primary_key=True, autoincrement=True,
    )
    target_user_id: Mapped[str] = mapped_column(String(32), nullable=False)
    automatic_key: Mapped[str | None] = mapped_column(String(32), unique=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    scan_phase: Mapped[str] = mapped_column(String(16), nullable=False, default="works")
    scan_cursor: Mapped[dict | None] = mapped_column(JSON, default=dict)
    last_error: Mapped[str | None] = mapped_column(String(1000))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=text("CURRENT_TIMESTAMP"))
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=text("CURRENT_TIMESTAMP"))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    __table_args__ = (
        Index("idx_account_migration_runs_target", "target_user_id", "status", "id"),
        CheckConstraint("status IN ('pending','running','paused','completed')", name="chk_account_run_status"),
        CheckConstraint("scan_phase IN ('works','series','sources','done')", name="chk_account_run_phase"),
    )


class AccountMigrationItem(Base):
    __tablename__ = "account_migration_items"
    run_id: Mapped[int] = mapped_column(
        BigInteger().with_variant(MYSQL_BIGINT(unsigned=True), "mysql").with_variant(Integer(), "sqlite"),
        ForeignKey("account_migration_runs.id", ondelete="CASCADE"), primary_key=True,
    )
    kind: Mapped[str] = mapped_column(String(16), primary_key=True)
    target_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_error_type: Mapped[str | None] = mapped_column(String(64))
    last_error: Mapped[str | None] = mapped_column(String(1000))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=text("CURRENT_TIMESTAMP"))
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=text("CURRENT_TIMESTAMP"))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    __table_args__ = (
        Index("idx_account_migration_items_due", "run_id", "status", "next_attempt_at"),
        CheckConstraint("kind IN ('illust','novel','series_manga','series_novel')", name="chk_account_item_kind"),
        CheckConstraint("status IN ('pending','running','succeeded','failed','skipped')", name="chk_account_item_status"),
    )


class ResourceStatus(Base):
    """Durable account-context observations, including never-archived IDs."""
    __tablename__ = "pixiv_resource_status"
    resource_type: Mapped[str] = mapped_column(String(20), primary_key=True)
    resource_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    scope: Mapped[str] = mapped_column(String(64), primary_key=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    failure_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    missing_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    first_failed_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    last_failed_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    last_checked_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    last_counted_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime)
    next_check_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_queued_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_error_type: Mapped[str | None] = mapped_column(String(64))
    title: Mapped[str | None] = mapped_column(String(255))
    author_id: Mapped[str | None] = mapped_column(String(32))
    author_name: Mapped[str | None] = mapped_column(String(128))
    source_ids: Mapped[list | None] = mapped_column(JSON)
    series_refs: Mapped[list | None] = mapped_column(JSON)
    archived: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    __table_args__ = (
        Index("idx_resource_due", "scope", "status", "next_check_at"),
        Index("idx_resource_last_failed", "last_failed_at"),
    )
