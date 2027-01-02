"""Bounded read-only Pixiv synchronization; one durable page per step.

Primary owns subscriptions and private/authoritative scans. Author discovery and page
checkpoints are SQL-transactional; queued archive identities are published
before a cursor advances. Redis/DB failures replay a page, not skip it.
No V9 runtime call sites are changed.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from sqlalchemy import and_, select, tuple_
from app.services.v10_monitor import update as monitor_update
from app.core.errors import PixivAuthenticationError, PixivAuthenticationUnavailableError, PixivAuthError, PixivRemoteError, PixivUnavailableError, PixivNotFoundError, PixivRestrictedError
from app.core.redis_lock import RenewingRedisLock
from app.core.v10_disk_policy import DiskAdmissionPolicy
from app.services.v10_download_admission import check_download
from app.services.v10_auxiliary import AuxiliaryReadDeferred
from app.models.v10 import Author, SyncSubscription, Work, WorkVersion
from app.queues.v10_archive_dispatch import SyncControl, positive_id
from app.repositories.v10_archive import ArchiveRepository, V10Conflict, namespace, now
from app.repositories.v10_subscriptions import SubscriptionRepository
from app.repositories.v10_series import SeriesRepository
from app.repositories.v10_sync_backoff import record_sync_backoff
import logging

logger=logging.getLogger(__name__)
from app.services.v10_series_sync import SeriesSyncService, SERIES_TYPES
from app.services.v10_sync_frontier import (scope_for, load_frontiers, start_lane, valid_plan, advance, timestamp)

SUPPORTED = ('author', 'bookmarks', 'followed_authors')


@dataclass(frozen=True)
class SyncStep:
    outcome: str
    lane: str | None = None
    count: int = 0
    reason: str | None = None


class SyncService:
    def __init__(self, sessions, redis, client, queue, *, main_account_id,
                 archive_root: Path, disk_policy=None, deferred_seconds=60, profiles=None, series_sync=None, secondary_gate=None, auxiliary=None):
        if getattr(client, 'public_only', False):
            raise ValueError('Sync needs the primary account')
        if not 1 <= deferred_seconds <= 3600:
            raise ValueError('Invalid defer interval')
        self.sessions, self.redis, self.client, self.queue = sessions, redis, client, queue
        self.account = positive_id(main_account_id)
        self.control = SyncControl(redis)
        self.archive_root = archive_root
        self.disk = disk_policy or DiskAdmissionPolicy()
        self.secondary_gate = secondary_gate
        self.deferred_seconds = deferred_seconds
        self.profiles = profiles
        self.auxiliary = auxiliary
        self.series_sync = series_sync or SeriesSyncService(sessions,redis,client,queue,
            main_account_id=self.account,archive_root=archive_root,disk_policy=self.disk,
            deferred_seconds=deferred_seconds,secondary_gate=secondary_gate)

    async def due(self, limit=100):
        if not 1 <= limit <= 1000:
            raise ValueError('Invalid due limit')
        if await self.control.paused():
            return []
        async with self.sessions() as session:
            await ArchiveRepository(session).assert_schema()
            stmt = (select(SyncSubscription.id).where(SyncSubscription.enabled.is_(True),
                    SyncSubscription.type.in_(SUPPORTED + SERIES_TYPES),
                    (SyncSubscription.next_run_at.is_(None) | (SyncSubscription.next_run_at <= now())))
                    .order_by(SyncSubscription.next_run_at, SyncSubscription.id).limit(limit))
            return list((await session.scalars(stmt)).all())

    async def _identity(self):
        if positive_id(await self.client.get_authenticated_user_id()) != self.account:
            raise PixivAuthenticationError('Primary account identity mismatch')

    async def _guard(self, lease):
        lease.ensure_alive()
        if not await lease.lock.owned():
            raise PixivUnavailableError('Sync lease lost')
        lease.ensure_alive()

    async def _row(self, session, sid, *, lock=False):
        stmt = select(SyncSubscription).where(SyncSubscription.id == sid)
        if lock:
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        return (await session.scalars(stmt)).one_or_none()

    @staticmethod
    def _signature(row):
        return (row.type, row.target_id, row.restrict_mode, row.enabled,
                row.include_novel, row.include_illust, row.expand_series, row.account_id,
                row.interval_seconds,row.related_discovery_state, deepcopy(row.frontier_json),deepcopy(row.scan_state_json))

    async def _load(self, sid):
        async with self.sessions() as session:
            await ArchiveRepository(session).assert_schema()
            row = await self._row(session, sid)
            if row is None or not row.enabled or row.type not in SUPPORTED:
                return None, None, None
            if row.account_id and row.account_id != self.account:
                raise PixivAuthenticationError('Subscription account mismatch')
            if row.type in ('bookmarks', 'followed_authors') and row.target_id not in ('self', self.account):
                raise PixivAuthenticationError('Only own account collections may be scanned')
            author = await session.get(Author, row.target_id) if row.type == 'author' else None
            if row.type == 'author' and author is None:
                raise V10Conflict('Author subscription has no registered author')
            source = author.discovery_type if author else None
            return row, source, self._signature(row)

    def _lanes(self, row, discovery):
        if row.type == 'followed_authors':
            return ['following']
        if row.type == 'bookmarks':
            return [k for k, enabled in [('bookmark_novel', row.include_novel),
                                          ('bookmark_illust', row.include_illust)] if enabled]
        lanes = ['profile'] if self.profiles is not None else []
        if row.related_discovery_state == 'pending' and discovery == 'direct_follow':
            lanes.append('related_following')
        for name, enabled in [('own_novel', row.include_novel), ('own_illust', row.include_illust)]:
            if enabled:
                lanes.append(name)
        if discovery == 'direct_follow':
            for name, enabled in [('bookmark_novel', row.include_novel), ('bookmark_illust', row.include_illust)]:
                if enabled:
                    lanes.append(name)
        return lanes

    def _state(self, row, scope):
        saved = row.scan_state_json
        if isinstance(saved, dict) and saved.get('v10_author_sync') in (1,2):
            if saved.get('account') != self.account:
                raise PixivAuthenticationError('Cursor belongs to another account')
            if saved.get('v10_author_sync')==2 and saved.get('scope')==scope:
                return deepcopy(saved)
        # V9/V10-v1 cursors cannot prove the head was collected. Restart from
        # page one, retaining all durable work, subscription and discovery data.
        return dict(v10_author_sync=2, account=self.account, scope=scope, lanes={}, rotation=0)

    @staticmethod
    def _next_cursor(cursor, previous, *, uid, restrict, lane):
        if cursor is None:
            return None
        if not isinstance(cursor, dict) or not cursor:
            raise ValueError('Invalid Pixiv cursor')
        following = lane in ('following', 'related_following')
        own = lane.startswith('own_')
        allowed = {'offset'} if following else (
            {'user_id','filter','offset'} | ({'type'} if lane == 'own_illust' else set())
            if own else {'user_id','restrict','filter','max_bookmark_id','tag'})
        if set(cursor) - allowed:
            raise ValueError('Unexpected cursor parameters')
        result = dict(cursor)
        if not following:
            if 'user_id' in result and positive_id(result['user_id']) != str(uid):
                raise ValueError('Cursor user mismatch')
            result['user_id'] = uid
            if result.get('filter', 'for_ios') not in ('for_ios','for_android'):
                raise ValueError('Unsupported cursor filter')
        if following or own:
            position = 'offset'
        else:
            position = 'max_bookmark_id'
            if result.get('restrict', restrict) != restrict or result.get('tag'):
                raise ValueError('Cursor visibility or tag mismatch')
            result['restrict'] = restrict
        result[position] = int(positive_id(result.get(position)))
        if lane == 'own_illust':
            if result.get('type') not in (None, 'illust', 'manga', 'ugoira'):
                raise ValueError('Unknown visual cursor type')
            result.setdefault('type', None)
        if previous:
            old = int(previous[position])
            if (position == 'offset' and result[position] <= old) or (position == 'max_bookmark_id' and result[position] >= old):
                raise ValueError('Pixiv pagination did not advance')
        return result

    def _selection(self,row,discovery):
        scope=scope_for(row,self.account,discovery)
        frontiers=load_frontiers(row.frontier_json,scope)
        state=self._state(row,scope)
        lanes=self._lanes(row,discovery)
        clock=now()
        for name in lanes:
            progress=state['lanes'].get(name,{})
            completed=timestamp(progress.get('completed_at'),clock)
            if progress.get('done') and completed and name!='related_following' and clock-completed>=timedelta(seconds=row.interval_seconds):
                state['lanes'].pop(name,None)
        active=[name for name in lanes if not state['lanes'].get(name,{}).get('done')]
        return scope,frontiers,state,lanes,active

    def _lane_role(self,lane,state,frontiers):
        if not self.auxiliary or not self.auxiliary.slots or lane is None:return 'primary'
        if lane=='profile':return 'public'
        if not lane.startswith('own_'):return 'primary'
        current=state['lanes'].get(lane,{})
        plan=current.get('plan')
        if not valid_plan(plan,now()):
            plan=start_lane(None if current else frontiers.get(lane),now())
        if plan['mode']=='incremental' and plan.get('reader_account')!=self.account:
            return 'public'
        return 'primary'

    async def classify(self,sid):
        row,discovery,_=await self._load(sid)
        if row is None:return 'primary'
        if row.next_run_at and row.next_run_at>now():return 'not_due'
        _,frontiers,state,_,active=self._selection(row,discovery)
        return self._lane_role(active[state['rotation']%len(active)] if active else None,state,frontiers)

    async def step(self, sid, *, role=None):
        if await self.control.paused():
            return SyncStep('paused')
        async with self.sessions() as session:
            await ArchiveRepository(session).assert_schema()
            typ = await session.scalar(select(SyncSubscription.type).where(SyncSubscription.id==sid))
        if typ in SERIES_TYPES:
            if role=='public':return SyncStep('role_changed')
            result=await self.series_sync.step(sid)
            return SyncStep(result.outcome,'series',result.count,result.reason)
        lease = RenewingRedisLock(self.redis, f'pixiv:v10:subscription:{int(sid)}', ttl_seconds=120, wait_seconds=0)
        if not await lease.acquire():
            return SyncStep('busy')
        try:
            return await self._step(sid, lease,role=role)
        except Exception as exc:
            try:await record_sync_backoff(self.sessions,sid,lease,exc,seconds=self.deferred_seconds)
            except Exception:logger.warning('v10_sync_backoff_failed',extra={'subscription_id':sid})
            raise
        finally:
            await lease.release()

    async def _step(self, sid, lease, *, role=None):
        row, discovery, signature = await self._load(sid)
        if row is None:
            return SyncStep('disabled_or_unsupported')
        if await self.control.paused():
            return SyncStep('paused')
        scope,frontiers,state,lanes,active=self._selection(row,discovery)
        lane=active[state['rotation'] % len(active)] if active else None
        actual_role=self._lane_role(lane,state,frontiers)
        if role is not None and row.next_run_at and row.next_run_at>now():
            return SyncStep('not_due')
        if role is not None and role!=actual_role:
            return SyncStep('role_changed')
        if role!='public':
            await self._identity()
        if not active:
            persisted = await self._checkpoint(sid, lease, signature, None, complete=True)
            return SyncStep('complete' if persisted else 'paused')
        lane_state = state['lanes'].get(lane, {})
        cursor = lane_state.get('cursor')
        state['rotation'] += 1
        uid = int(row.target_id) if row.type == 'author' else int(self.account)
        restrict = row.restrict_mode if row.type != 'author' else 'public'
        monitor_update(phase=lane, author_id=str(uid) if row.type=="author" else None)
        if lane == 'profile':
            try:
                result = await self.profiles.refresh(uid,helper_only=True) if role=='public' else await self.profiles.refresh(uid)
            except (PixivAuthError, PixivAuthenticationUnavailableError):
                raise
            except PixivRemoteError as exc:
                persisted=await self._checkpoint(sid,lease,signature,state,deferred=True)
                return SyncStep('deferred' if persisted else 'paused',lane,reason=type(exc).__name__)
            if role=='public' and result.outcome=='busy':
                return SyncStep('busy',lane,reason='auxiliary_busy')
            if result.outcome != 'updated':
                persisted=await self._checkpoint(sid,lease,signature,state,deferred=True)
                return SyncStep('deferred' if persisted else 'paused',lane,reason=result.outcome)
            state['lanes'][lane]=dict(cursor=None,done=True,completed_at=now().isoformat())
            persisted=await self._checkpoint(sid,lease,signature,state,
                complete=all(state['lanes'].get(k,{}).get('done') for k in lanes))
            return SyncStep('page' if persisted else 'paused',lane,1 if persisted else 0)
        cursor = self._next_cursor(cursor, None, uid=uid, restrict=restrict, lane=lane)
        if await self.control.paused():
            return SyncStep('paused', lane)
        if lane in ('following', 'related_following'):
            if lane == 'following':
                ids, nxt = await self.client.discover_followed_authors(uid, restrict, cursor)
            else:
                ids, nxt = await self.client.discover_author_following(uid, cursor)
            if len(ids) > 1000:
                raise ValueError('Unexpectedly large following page')
            ids = sorted({positive_id(a) for a in ids} - {self.account}, key=int)
            nxt = self._next_cursor(nxt, cursor, uid=uid, restrict=restrict, lane=lane)
            if await self.control.paused():
                return SyncStep('paused', lane)
            await self._identity()
            state['lanes'][lane] = dict(cursor=nxt, done=nxt is None,completed_at=now().isoformat() if nxt is None else None)
            persisted = await self._checkpoint(sid, lease, signature, state, lane=lane, authors=ids,
                                   complete=all(state['lanes'].get(k,{}).get('done') for k in lanes))
            return SyncStep('page' if persisted else 'paused', lane, len(ids) if persisted else 0)
        plan=lane_state.get('plan')
        if not valid_plan(plan,now()):
            # An invalid/missing plan on a resumed cursor cannot seed a frontier.
            force_full=cursor is not None or bool(lane_state)
            cursor=None
            lane_state={}
            plan=start_lane(None if force_full else frontiers.get(lane),now())
        own = lane.startswith('own_')
        novel = lane.endswith('_novel')
        # A helper may scan an incremental public author lane only after a
        # primary full scan. Never mix offset cursors or publish a helper's
        # view as the authoritative frontier. Primary full scans remain due
        # every seven days, including after a helper-only completion.
        reader=plan.get('reader_account')
        slot=None
        if own and plan['mode']=='incremental' and self.auxiliary:
            if reader is not None and reader!=self.account:
                slot=self.auxiliary.acquire(reader)
            elif reader is None and cursor is None and plan['pages']==0:
                slot=self.auxiliary.acquire()
        if slot:
            reader=slot.account_id
        if reader is None and role=='public' and slot is None:
            return SyncStep('busy',lane,reason='auxiliary_busy')
        if reader is None:
            reader=self.account
        plan['reader_account']=reader

        async def restart_primary():
            fresh=start_lane(None,now())
            fresh['reader_account']=self.account
            state['lanes'][lane]=dict(cursor=None,done=False,plan=fresh)
            persisted=await self._checkpoint(sid,lease,signature,state,deferred=True)
            return SyncStep('deferred' if persisted else 'paused',lane,reason='public_scan_primary_restart')

        if reader!=self.account and slot is None:
            if role=='public' and self.auxiliary and any(x.account_id==reader for x in self.auxiliary.slots):
                return SyncStep('busy',lane,reason='auxiliary_busy')
            # Removed helper or legacy direct caller: discard its account-relative cursor.
            return await restart_primary()
        if slot:
            try:
                method='discover_author_novels' if novel else 'discover_author_illusts'
                page=await self.auxiliary.read(slot,method,uid,cursor)
                nxt=self._next_cursor(page.next_params,cursor,uid=uid,restrict=restrict,lane=lane)
                if (not page.valid_for_frontier or not page.items
                        or any(not i.public_confirmed or str(i.author_id)!=str(uid) for i in page.items)):
                    return await restart_primary()
            except (AuxiliaryReadDeferred,PixivNotFoundError,PixivRestrictedError,ValueError):
                return await restart_primary()
        else:
            monitor_update(account_id=self.account)
            fetch = (self.client.discover_author_novels if novel else self.client.discover_author_illusts) if own else (
                self.client.discover_bookmark_novels if novel else self.client.discover_bookmark_illusts)
            page = await (fetch(uid, cursor) if own else fetch(uid, restrict, cursor))
            nxt = self._next_cursor(page.next_params, cursor, uid=uid, restrict=restrict, lane=lane)
            await self._identity()
        if await self.control.paused():
            return SyncStep('paused', lane)
        if len(page.items) > 1000 or not page.valid_for_frontier or (nxt is not None and not page.items):
            raise ValueError('Incomplete or invalid Pixiv discovery page')
        # Persist evidence before queue publication so the worker can resolve
        # its author. Replays are idempotent, no work/source rows are invented.
        evidence = {}
        for item in page.items:
            if (namespace(item.work_type) == 'novel') != novel:
                raise ValueError('Wrong work category in discovery page')
            aid = positive_id(item.author_id if item.author_id is not None else (uid if own else None))
            if own and aid != str(uid):
                raise ValueError('Author work page contains another owner')
            positive_id(item.pixiv_id)
            evidence[aid] = item.author_name or ''
        ordered_ids=[positive_id(i.pixiv_id) for i in page.items]
        # Offset pages can shift while admission is blocked. Never reuse
        # partial acceptance against a different page/cursor; restart this
        # lane from the head, not from a later offset.
        if 'pending_page' in lane_state and (lane_state['pending_page']!=ordered_ids or lane_state.get('pending_next')!=nxt):
            state['lanes'][lane]=dict(cursor=None,done=False,plan=start_lane(None,now()))
            persisted=await self._checkpoint(sid,lease,signature,state,deferred=True)
            return SyncStep('deferred' if persisted else 'paused',lane,reason='page_changed_restart')
        reason = None if own else ('direct_bookmark' if row.type == 'bookmarks' else 'related_bookmark')
        async with self.sessions() as session:
            current = await self._row(session, sid, lock=True)
            if current is None or self._signature(current) != signature:
                raise V10Conflict('Subscription changed during page fetch')
            repo = SubscriptionRepository(session)
            for aid,name in sorted(evidence.items(), key=lambda a: int(a[0])):
                if reason:
                    await repo.observe_author(aid, reason=reason, name=name)
                else:
                    await repo.archive.author(aid, name=name)
            if row.type=='bookmarks' and row.expand_series:
                targets={(item.series_type,item.series_id) for item in page.items if item.series_id
                    and item.series_type==('novel' if novel else 'manga')}
                for kind,target in sorted(targets):
                    await SeriesRepository(session).subscribe(kind,target,account_id=self.account,
                        interval_seconds=max(60,row.interval_seconds),direct_evidence=True)
            identities = [(namespace(i.work_type), str(i.pixiv_id)) for i in page.items]
            stmt=select(Work.work_kind,Work.pixiv_id,Work.status,Work.type,Work.author_id).where(
                tuple_(Work.work_kind,Work.pixiv_id).in_(identities))
            existing_rows=(await session.execute(stmt)).all() if identities else []
            existing={(r.work_kind,r.pixiv_id) for r in existing_rows}
            # Only previously observed anchor items with intact current-version
            # registration may skip Redis in incremental runs. Full scans still
            # hand off every work for local verification/compression.
            known_active={}
            if plan['mode']=='incremental' and identities:
                anchor_ids=set(plan['anchor'])
                eligible={(r.work_kind,r.pixiv_id) for r in existing_rows if r.status=='active' and r.pixiv_id in anchor_ids}
                if eligible:
                    confirmed=(await session.execute(select(Work.work_kind,Work.pixiv_id,Work.type,Work.author_id)
                        .join(WorkVersion,and_(WorkVersion.work_id==Work.id,WorkVersion.version_num==Work.current_version_no,
                                              WorkVersion.version_token==Work.version_token))
                        .where(Work.status=='active',tuple_(Work.work_kind,Work.pixiv_id).in_(sorted(eligible))))).all()
                    known_active={(r.work_kind,r.pixiv_id):(r.type,r.author_id) for r in confirmed}
            sources = dict((await session.execute(select(Author.id, Author.discovery_type).where(
                Author.id.in_(list(evidence))))).all()) if evidence else {}
            await self._guard(lease)
            await session.commit()
        accepted = 0
        deferred = None
        # Keep accepted identities for this page, even when their queue claims
        # finish before a retry. Otherwise a page larger than queue capacity
        # could keep publishing its prefix forever and never advance.
        page_keys = {f'{namespace(i.work_type)}:{i.pixiv_id}' for i in page.items}
        accepted_keys = set(lane_state.get('accepted', [])) & page_keys
        # Process all permitted items even if one is gated. No cursor advance
        # until the whole page is accepted; active queue dedup handles replay.
        for item in page.items:
            if await self.control.paused():
                deferred = 'paused'
                break
            identity = f'{namespace(item.work_type)}:{item.pixiv_id}'
            if identity in accepted_keys:
                continue
            aid = positive_id(item.author_id if item.author_id is not None else uid)
            if known_active.get((namespace(item.work_type),str(item.pixiv_id)))==(item.work_type.value,aid):
                accepted_keys.add(identity)
                continue
            if (namespace(item.work_type), str(item.pixiv_id)) not in existing:
                decision = await check_download(self.disk,self.archive_root,self.secondary_gate,
                    work_type=item.work_type.value, discovery_type=sources[aid])
                if not decision.allowed:
                    deferred = deferred or decision.reason
                    continue
            await self._guard(lease)
            result = await self.queue.enqueue(account_id=self.account, work_type=item.work_type,
                                              pixiv_id=item.pixiv_id, author_id=aid, public_confirmed=item.public_confirmed)
            if result not in ('queued','duplicate'):
                deferred = result
                break
            accepted += 1
            accepted_keys.add(identity)
        if deferred:
            state['lanes'][lane] = dict(cursor=cursor, done=False, accepted=sorted(accepted_keys),plan=plan,pending_page=ordered_ids,pending_next=nxt)
            persisted = await self._checkpoint(sid, lease, signature, state, deferred=True)
            return SyncStep('deferred' if persisted else 'paused', lane, accepted, deferred)
        plan,entry=advance(plan,ordered_ids,next_cursor=nxt,clock=now())
        finished=entry is not None
        state['lanes'][lane]=dict(cursor=None if finished else nxt,done=finished,plan=plan,
                                  completed_at=entry['completed_at'] if finished else None)
        complete=all(state['lanes'].get(k,{}).get('done') for k in lanes)
        frontier=None
        if finished and reader==self.account:
            frontiers[lane]=entry
            frontier=dict(v10_work_frontier=1,scope=scope,lanes=frontiers)
        persisted=await self._checkpoint(sid,lease,signature,state,complete=complete,frontier=frontier)
        return SyncStep('page' if persisted else 'paused',lane,accepted,
                        'incremental_boundary' if persisted and finished and nxt is not None else None)

    async def _checkpoint(self, sid, lease, signature, state, *, lane=None, authors=(), complete=False, deferred=False, frontier=None):
        async with self.sessions() as session:
            row = await self._row(session, sid, lock=True)
            if row is None or self._signature(row) != signature:
                raise V10Conflict('Subscription changed before checkpoint')
            if await self.control.paused():
                return False
            repo = SubscriptionRepository(session)
            for aid in authors:
                direct = lane == 'following'
                await repo.observe_author(aid, reason='direct_follow' if direct else 'related_follow', main_follow=direct)
            if lane == 'related_following' and state['lanes'][lane]['done']:
                if not await repo.complete_discovery(sid):
                    raise V10Conflict('Following discovery state changed')
            row.account_id = self.account
            row.last_run_at = now()
            row.last_error = None
            row.scan_state_json = None if complete else state
            if frontier is not None:
                row.frontier_json=frontier
            if complete:
                row.last_success_at = now()
                row.next_run_at = now() + timedelta(seconds=row.interval_seconds)
            elif deferred:
                row.next_run_at = now() + timedelta(seconds=self.deferred_seconds)
            else:
                row.next_run_at = now()
            await self._guard(lease)
            await session.commit()
            return True
