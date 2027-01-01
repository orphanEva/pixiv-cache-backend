"""ORM mappings for the V10 DDL; kept separate from V9 during staged refactor.

Production schema is manually installed from sql/schema_v10.sql. No create_all.
Only test code may create an isolated schema using this metadata.
"""
from sqlalchemy import (Table, Column, String, Text, Integer, BigInteger, Boolean,
                        DateTime, JSON, Enum, ForeignKeyConstraint, PrimaryKeyConstraint,
                        UniqueConstraint, CheckConstraint, Index, text)
from sqlalchemy.dialects import mysql
from sqlalchemy.orm import DeclarativeBase

class V10Base(DeclarativeBase):
    pass

# SQLite variants allow isolated tests; MySQL keeps exact unsigned widths.
U64 = BigInteger().with_variant(mysql.BIGINT(unsigned=True), 'mysql').with_variant(Integer(), 'sqlite')
U32 = Integer().with_variant(mysql.INTEGER(unsigned=True), 'mysql')
U8 = Integer().with_variant(mysql.TINYINT(unsigned=True), 'mysql')

schema_version = Table('schema_version', V10Base.metadata,
    Column('id', U8, primary_key=True, nullable=False, comment='固定主键，仅允许为1'),
    CheckConstraint('id=1'),
    Column('version', U32, nullable=False, comment='当前数据库结构版本号'),
    Column('applied_at', DateTime, nullable=False, server_default=text('CURRENT_TIMESTAMP'), comment='本结构版本初始化或升级完成时间'),
    comment='数据库结构版本标记，用于阻止不兼容的应用访问', mysql_engine="InnoDB",
)

class SchemaVersion(V10Base):
    __table__ = schema_version

authors = Table('authors', V10Base.metadata,
    Column('id', String(32), primary_key=True, nullable=False, comment='Pixiv作者ID（非本地自增ID）'),
    Column('name', String(128), nullable=False, server_default=text("''"), comment='作者显示名称，未知时为空字符串'),
    Column('account', String(128), comment='Pixiv账号名称，未知时为空'),
    Column('avatar_path', String(1000), comment='作者头像本地文件路径'),
    Column('description', Text, comment='作者个人简介'),
    Column('discovery_type', Enum('direct_follow','direct_bookmark','related_follow','related_bookmark','legacy_unknown'), nullable=False, server_default=text("'legacy_unknown'"), comment='作者发现来源：直接关注、直接收藏、间接关注、间接收藏或旧数据来源未知'),
    Column('local_illust_count', U64, nullable=False, server_default=text('0'), comment='本地已归档插画作品数，不是图片张数'),
    Column('local_manga_count', U64, nullable=False, server_default=text('0'), comment='本地已归档漫画作品数'),
    Column('local_ugoira_count', U64, nullable=False, server_default=text('0'), comment='本地已归档动图作品数'),
    Column('local_novel_count', U64, nullable=False, server_default=text('0'), comment='本地已归档小说作品数'),
    Column('local_novel_series_count', U64, nullable=False, server_default=text('0'), comment='本地记录的小说合集数'),
    Column('local_manga_series_count', U64, nullable=False, server_default=text('0'), comment='本地记录的漫画合集数'),
    Column('created_at', DateTime, nullable=False, server_default=text('CURRENT_TIMESTAMP'), comment='作者记录首次入库时间'),
    Column('updated_at', DateTime, nullable=False, server_default=text('CURRENT_TIMESTAMP'), server_onupdate=text("CURRENT_TIMESTAMP"), comment='作者记录最后更新时间'),
    Index('idx_author_name', 'name'),
    comment='Pixiv作者基础信息及本地归档作品分类统计', mysql_engine="InnoDB",
)

class Author(V10Base):
    __table__ = authors

works = Table('works', V10Base.metadata,
    Column('id', U64, primary_key=True, autoincrement=True, nullable=False, comment='作品本地自增主键'),
    Column('pixiv_id', String(32), nullable=False, comment='Pixiv远端作品ID，与work_kind组成业务唯一键'),
    Column('work_kind', Enum('illust','novel'), nullable=False, comment='作品ID命名空间：novel为小说，illust为插画漫画动图'),
    Column('type', Enum('illust','manga','ugoira','novel'), nullable=False, comment='作品实际分类：插画、漫画、动图或小说'),
    Column('status', Enum('active','deleted','private','unavailable','auth_required','error'), nullable=False, server_default=text("'active'"), comment='当前远端可访问状态：正常、删除、私密、不可用、需认证或错误'),
    Column('status_reason', String(1000), comment='作品不可访问或异常的原因说明'),
    Column('x_restrict', U8, nullable=False, server_default=text('0'), comment='Pixiv内容限制等级'),
    Column('is_ai', Boolean, nullable=False, server_default=text('FALSE'), comment='Pixiv是否标记为AI生成作品'),
    Column('title', String(255), nullable=False, comment='当前作品标题'),
    Column('caption', Text, comment='当前作品简介或说明'),
    Column('author_id', String(32), nullable=False, comment='实际创作者的Pixiv ID，关联authors.id'),
    Column('page_count', U32, nullable=False, server_default=text('1'), comment='作品页数或素材页数'),
    Column('remote_create_at', DateTime, comment='Pixiv作品创建时间，按UTC约定'),
    Column('remote_update_at', DateTime, comment='Pixiv作品最后更新时间，按UTC约定，可为空'),
    Column('version_token', String(64), nullable=False, comment='当前版本内容指纹SHA-256'),
    Column('current_version_no', U32, nullable=False, server_default=text('1'), comment='当前生效的本地归档版本号，关联work_versions的version_num'),
    Column('next_recheck_at', DateTime, comment='允许下次远端状态复查的时间'),
    Column('last_checked_at', DateTime, comment='最近一次成功检查远端状态的时间'),
    Column('created_at', DateTime, nullable=False, server_default=text('CURRENT_TIMESTAMP'), comment='作品首次归档入库时间'),
    Column('updated_at', DateTime, nullable=False, server_default=text('CURRENT_TIMESTAMP'), server_onupdate=text("CURRENT_TIMESTAMP"), comment='作品记录最后更新时间'),
    Index('uk_work_pixiv', 'work_kind', 'pixiv_id', unique=True),
    Index('idx_work_recheck', 'status', 'next_recheck_at', 'last_checked_at'),
    Index('idx_work_type_status', 'type', 'status'),
    Index('idx_work_author', 'author_id', 'type', 'id'),
    Index('idx_work_remote_update', 'remote_update_at'),
    Index('idx_work_browse', 'type', 'created_at', 'id'),
    ForeignKeyConstraint(['author_id'], ['authors.id'], name='fk_work_author'),
    CheckConstraint("(work_kind='novel' AND type='novel') OR (work_kind='illust' AND type IN('illust','manga','ugoira'))", name='chk_work_kind'),
    comment='作品基本元数据与当前生效版本，不存正文、原始JSON及作者名称', mysql_engine="InnoDB",
)

class Work(V10Base):
    __table__ = works

work_versions = Table('work_versions', V10Base.metadata,
    Column('id', U64, primary_key=True, autoincrement=True, nullable=False, comment='本地版本主键，迁移时保留原history_id'),
    Column('work_id', U64, nullable=False, comment='关联作品本地主键works.id'),
    Column('version_num', U32, nullable=False, comment='该作品的本地归档版本号'),
    Column('version_token', String(64), nullable=False, comment='该版本内容指纹SHA-256'),
    Column('title', String(255), nullable=False, comment='该版本作品标题快照'),
    Column('caption', Text, comment='该版本作品简介快照'),
    Column('tags_snapshot', JSON, comment='该版本标签快照JSON'),
    Column('remote_update_at', DateTime, comment='该版本对应的Pixiv更新时间，按UTC约定'),
    Column('storage_path', String(1000), nullable=False, comment='该版本归档目录的本地绝对路径'),
    Column('archived_at', DateTime, nullable=False, server_default=text('CURRENT_TIMESTAMP'), comment='该版本完成归档的时间'),
    Index('uk_work_version', 'work_id', 'version_num', unique=True),
    ForeignKeyConstraint(['work_id'], ['works.id'], name='fk_version_work', ondelete='CASCADE'),
    comment='作品全部不可变归档版本，包括当前生效版本', mysql_engine="InnoDB",
)

class WorkVersion(V10Base):
    __table__ = work_versions

work_version_files = Table('work_version_files', V10Base.metadata,
    Column('id', U64, primary_key=True, autoincrement=True, nullable=False, comment='文件记录本地自增主键'),
    Column('version_id', U64, nullable=False, comment='关联作品版本主键work_versions.id'),
    Column('page_index', U32, nullable=False, server_default=text('0'), comment='作品页码或文件逻辑序号，从0开始'),
    Column('file_type', Enum('image','video','ugoira_zip','ugoira_meta','ugoira_mp4','novel_txt','cover'), nullable=False, comment='归档文件类型：图片、视频、动图ZIP、动图元数据、动图MP4、小说正文或封面'),
    Column('file_path', String(1000), nullable=False, comment='相对于work_versions.storage_path的POSIX文件路径'),
    Column('file_size', U64, nullable=False, server_default=text('0'), comment='原归档文件大小，单位字节'),
    Column('file_hash', String(64), comment='原归档文件内容SHA-256，可为空'),
    Column('created_at', DateTime, nullable=False, server_default=text('CURRENT_TIMESTAMP'), comment='文件记录首次入库时间'),
    Index('uk_version_file', 'version_id', 'page_index', 'file_type', unique=True),
    ForeignKeyConstraint(['version_id'], ['work_versions.id'], name='fk_file_version', ondelete='CASCADE'),
    comment='所有作品版本统一文件索引，不重复建立当前文件索引', mysql_engine="InnoDB",
)

class WorkVersionFile(V10Base):
    __table__ = work_version_files

series = Table('series', V10Base.metadata,
    Column('id', U64, primary_key=True, autoincrement=True, nullable=False, comment='合集本地自增主键'),
    Column('pixiv_id', String(32), nullable=False, comment='Pixiv远端合集ID，与type组成业务唯一键'),
    Column('type', Enum('novel','manga'), nullable=False, comment='合集类型：小说或漫画'),
    Column('title', String(255), nullable=False, comment='合集标题'),
    Column('caption', Text, comment='合集简介'),
    Column('author_id', String(32), nullable=False, comment='合集作者Pixiv ID，关联authors.id'),
    Column('published_total', U32, nullable=False, server_default=text('0'), comment='Pixiv公布的合集已发布作品总数'),
    Column('is_completed', Boolean, nullable=False, server_default=text('FALSE'), comment='合集是否已完结'),
    Column('created_at', DateTime, nullable=False, server_default=text('CURRENT_TIMESTAMP'), comment='合集首次入库时间'),
    Column('updated_at', DateTime, nullable=False, server_default=text('CURRENT_TIMESTAMP'), server_onupdate=text("CURRENT_TIMESTAMP"), comment='合集记录最后更新时间'),
    Index('uk_series_pixiv', 'type', 'pixiv_id', unique=True),
    Index('idx_series_author', 'author_id', 'type', 'id'),
    ForeignKeyConstraint(['author_id'], ['authors.id'], name='fk_series_author'),
    comment='Pixiv小说合集及漫画合集的基本元数据', mysql_engine="InnoDB",
)

class Series(V10Base):
    __table__ = series

series_members = Table('series_members', V10Base.metadata,
    Column('series_id', U64, nullable=False, comment='所属合集本地ID，关联series.id'),
    Column('pixiv_work_id', String(32), nullable=False, comment='章节远端Pixiv作品ID，未归档时也可保存'),
    Column('work_id', U64, comment='关联本地作品ID works.id，未归档时允许为空'),
    Column('series_order', U32, comment='该章节在合集中的顺序，未知时为空'),
    Column('status', Enum('discovered','queued','archived','failed'), nullable=False, server_default=text("'discovered'"), comment='章节归档状态：已发现、已排队、已归档或失败'),
    Column('last_error', String(1000), comment='最近一次章节归档异常说明'),
    Column('discovered_at', DateTime, nullable=False, server_default=text('CURRENT_TIMESTAMP'), comment='章节首次发现时间'),
    Column('updated_at', DateTime, nullable=False, server_default=text('CURRENT_TIMESTAMP'), server_onupdate=text("CURRENT_TIMESTAMP"), comment='章节记录最后更新时间'),
    PrimaryKeyConstraint('series_id', 'pixiv_work_id'),
    Index('idx_member_work', 'work_id'),
    Index('idx_member_position', 'series_id', 'series_order', 'pixiv_work_id'),
    Index('idx_member_status', 'series_id', 'status'),
    ForeignKeyConstraint(['series_id'], ['series.id'], name='fk_member_series', ondelete='CASCADE'),
    ForeignKeyConstraint(['work_id'], ['works.id'], name='fk_member_work', ondelete='SET NULL'),
    comment='合集成员、章节顺序与归档进度，支持尚未下载的章节', mysql_engine="InnoDB",
)

class SeriesMember(V10Base):
    __table__ = series_members

tags = Table('tags', V10Base.metadata,
    Column('id', U32, primary_key=True, autoincrement=True, nullable=False, comment='标签本地自增主键'),
    Column('name', String(128), nullable=False, comment='Pixiv原始标签名称，唯一'),
    Column('translated_name', String(128), comment='Pixiv提供的标签翻译名称'),
    Index('uk_tag_name', 'name', unique=True),
    comment='统一作品标签字典', mysql_engine="InnoDB",
)

class Tag(V10Base):
    __table__ = tags

work_tag_relation = Table('work_tag_relation', V10Base.metadata,
    Column('work_id', U64, nullable=False, comment='关联本地作品ID works.id'),
    Column('tag_id', U32, nullable=False, comment='关联本地标签ID tags.id'),
    PrimaryKeyConstraint('work_id', 'tag_id'),
    Index('idx_tag_work', 'tag_id', 'work_id'),
    ForeignKeyConstraint(['work_id'], ['works.id'], name='fk_tagrel_work', ondelete='CASCADE'),
    ForeignKeyConstraint(['tag_id'], ['tags.id'], name='fk_tagrel_tag', ondelete='CASCADE'),
    comment='当前作品与标签的多对多关系，历史标签快照保存在版本表', mysql_engine="InnoDB",
)

class WorkTagRelation(V10Base):
    __table__ = work_tag_relation

sync_subscriptions = Table('sync_subscriptions', V10Base.metadata,
    Column('id', U64, primary_key=True, autoincrement=True, nullable=False, comment='同步订阅本地自增主键，迁移保留原同步源ID'),
    Column('type', Enum('author','bookmarks','novel_series','manga_series','followed_series','followed_authors','watchlist'), nullable=False, comment='订阅类型：作者、收藏、小说合集、漫画合集、追更合集、关注作者；watchlist暂兼容旧追更数据'),
    Column('target_id', String(32), nullable=False, comment='订阅目标的远端ID或self，旧watchlist使用novel'),
    Column('restrict_mode', Enum('public','private'), nullable=False, server_default=text("'public'"), comment='收藏或关注的公开/私密访问范围'),
    Column('include_illust', Boolean, nullable=False, server_default=text('TRUE'), comment='是否同步插画、漫画及动图'),
    Column('include_novel', Boolean, nullable=False, server_default=text('TRUE'), comment='是否同步小说'),
    Column('expand_series', Boolean, nullable=False, server_default=text('FALSE'), comment='收藏同步时是否自动展开所属合集'),
    Column('enabled', Boolean, nullable=False, server_default=text('TRUE'), comment='是否启用该订阅的自动同步'),
    Column('interval_seconds', U32, nullable=False, server_default=text('21600'), comment='自动同步周期，单位秒'),
    Column('frontier_json', JSON, comment='上次成功完整同步的增量边界JSON'),
    Column('account_id', String(32), comment='self来源或分页游标所属的已验证Pixiv账号ID'),
    Column('scan_state_json', JSON, comment='未完成扫描的分页游标和断点状态JSON'),
    Column('related_discovery_state', Enum('not_requested','pending','completed','legacy_unknown'), nullable=False, server_default=text("'not_requested'"), comment='首次主动关注触发的关系探索状态：未请求、待执行、已完成或旧记录未知'),
    Column('related_discovery_completed_at', DateTime, comment='首次关注触发的关系探索完成时间'),
    Column('next_run_at', DateTime, comment='下一次计划同步时间'),
    Column('last_run_at', DateTime, comment='最近一次开始执行同步的时间'),
    Column('last_success_at', DateTime, comment='最近一次成功同步时间'),
    Column('last_error', String(1000), comment='最近一次同步错误摘要'),
    Column('created_at', DateTime, nullable=False, server_default=text('CURRENT_TIMESTAMP'), comment='订阅首次入库时间，用于限制每日新发现作者等逻辑'),
    Column('updated_at', DateTime, nullable=False, server_default=text('CURRENT_TIMESTAMP'), server_onupdate=text("CURRENT_TIMESTAMP"), comment='同步订阅记录最后更新时间'),
    Index('uk_subscription_identity', 'type', 'target_id', 'restrict_mode', unique=True),
    Index('idx_subscription_due', 'enabled', 'next_run_at'),
    CheckConstraint("related_discovery_state <> 'completed' OR related_discovery_completed_at IS NOT NULL", name='chk_discovery_complete'),
    comment='作者、收藏、合集及关注订阅的采集策略、同步游标和调度状态', mysql_engine="InnoDB",
)

class SyncSubscription(V10Base):
    __table__ = sync_subscriptions

pixiv_resource_status = Table('pixiv_resource_status', V10Base.metadata,
    Column('resource_type', String(20), nullable=False, comment='远端资源类别：作者、小说、插画或合集等'),
    Column('resource_id', String(32), nullable=False, comment='远端Pixiv资源ID，不是本地自增主键'),
    Column('scope', String(64), nullable=False, comment='本次资源状态观察所属账号或访问范围'),
    Column('status', String(24), nullable=False, comment='资源状态：疑似不存在、受限、长期不可用或已恢复'),
    Column('failure_count', Integer, nullable=False, server_default=text('0'), comment='连续有效失败检查次数'),
    Column('missing_count', Integer, nullable=False, server_default=text('0'), comment='连续有效确认资源不存在的次数'),
    Column('first_failed_at', DateTime, nullable=False, comment='本轮失效记录首次失败时间'),
    Column('last_failed_at', DateTime, nullable=False, comment='最近一次失败时间'),
    Column('last_checked_at', DateTime, nullable=False, comment='最近一次实际检查时间'),
    Column('last_counted_at', DateTime, comment='最近一次计入间隔失败检查的时间'),
    Column('last_seen_at', DateTime, comment='最近一次成功观察资源的时间'),
    Column('next_check_at', DateTime, comment='允许下次复查的时间'),
    Column('last_queued_at', DateTime, comment='最近一次复查任务重新入队时间'),
    Column('last_error_type', String(64), comment='最近一次安全异常类别'),
    Column('title', String(255), comment='失效资源最后已知标题'),
    Column('author_id', String(32), comment='失效资源最后已知作者Pixiv ID，未知时为空'),
    Column('source_ids', JSON, comment='与失效观察相关的同步订阅ID列表JSON，用于复查分发'),
    Column('series_refs', JSON, comment='最后已知合集关系JSON，保留远端业务ID'),
    Column('archived', Boolean, nullable=False, server_default=text('FALSE'), comment='该资源是否曾有本地归档记录'),
    PrimaryKeyConstraint('resource_type', 'resource_id', 'scope'),
    Index('idx_resource_due', 'scope', 'status', 'next_check_at'),
    Index('idx_resource_last_failed', 'last_failed_at'),
    Index('idx_resource_author', 'author_id'),
    ForeignKeyConstraint(['author_id'], ['authors.id'], name='fk_resource_author', ondelete='RESTRICT'),
    comment='按远端资源及账号范围持久化失效观察、失败计数和复查状态', mysql_engine="InnoDB",
)

class ResourceStatus(V10Base):
    __table__ = pixiv_resource_status
