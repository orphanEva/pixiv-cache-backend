"""Explicit V10 runtime assembly. No global settings, connections, or startup
side effects on import. Production environment/config integration is separate.
"""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
import shutil
import time
import uuid

from app.core.errors import (ArchiveStorageError, PixivAuthError, PixivAuthenticationUnavailableError,
                             PixivRemotePausedError, PixivRequestGateUnavailableError, PixivRateLimitedError, PixivUnavailableError)
from app.core.redis_lock import RenewingRedisLock
from app.core.v10_disk_policy import DiskAdmissionPolicy
from app.core.v10_mount import ArchiveMount
from app.queues.compression import CompressionQueue
from app.queues.v10_archive_dispatch import ArchiveDispatchQueue, SyncControl, positive_id, decode
from app.queues.v10_public_tasks import PublicTaskQueue, ProducerWatermark
from app.repositories.v10_archive import ArchiveRepository
from app.services.v10_archive import ArchiveService
from app.services.v10_author_profile import AuthorProfileService
from app.services.v10_author_preferences import AuthorPreferences
from app.services.v10_compression import CompressionService
from app.services.v10_library import LibraryService, DecodedCache
from app.services.v10_sync import SyncService
from app.services.v10_download_admission import SecondaryImageGate, check_download
from app.storage.transparent_storage import TransparentStorage
from app.storage.v10_avatar import AvatarStorage
from app.workers.v10_archive_worker import ArchiveWorker
from app.services.v10_auxiliary import AuxiliaryArchivePool
from app.services.v10_recheck import RecheckService
from app.services.v10_monitor import RuntimeMonitor, update

logger=logging.getLogger(__name__)
BINDING_KEY='pixiv:v10:runtime:binding'
COMP_CURSOR='pixiv:v10:{compression}:backfill-state'
PROFILE_CURSOR='pixiv:v10:{sync}:profile-backfill-state'

BIND_EMPTY = """
local binding=redis.call('GET',KEYS[1])
if binding then return binding==ARGV[1] and 1 or 0 end
if redis.call('DBSIZE')~=0 then return 0 end
redis.call('SET',KEYS[1],ARGV[1]); return 1
"""

SET_IF_OWNER="""
if redis.call('GET',KEYS[1])~=ARGV[1] then return 0 end
redis.call('SET',KEYS[2],ARGV[2]); return 1
"""


class V10Runtime:
    def __init__(self,*,sessions,redis,mount,account_id,deployment_id,sync,archive_worker,
                 compression,profiles,library,allow_compression=False,archive_workers=1,compression_workers=2,
                 poll_seconds=1,backfill_interval=86400,allow_sync=True,database_identity=None,require_empty_redis=False,secondary_gate=None,archive_low_watermark=None):
        if (not isinstance(deployment_id,str) or not deployment_id.strip() or len(deployment_id)>128
                or not 1<=archive_workers<=8 or not 1<=compression_workers<=12
                or not 0.01<=poll_seconds<=60 or not 60<=backfill_interval<=604800):
            raise ValueError('Invalid V10 runtime settings')
        self.sessions,self.redis,self.mount=sessions,redis,mount
        self.account_id=positive_id(account_id)
        self.deployment_id=deployment_id
        self.sync,self.archive_worker,self.compression,self.profiles,self.library=sync,archive_worker,compression,profiles,library
        self.control=SyncControl(redis)
        self.author_preferences=AuthorPreferences(sessions,redis,self.account_id)
        self.rechecks=RecheckService(sessions,redis,archive_worker.queue,self.account_id)
        self.next_recheck_tick=0
        self.secondary_gate=secondary_gate
        self.allow_compression=allow_compression
        self.allow_sync=allow_sync
        self.database_identity=database_identity
        self.require_empty_redis=require_empty_redis
        self.archive_workers,self.compression_workers=archive_workers,compression_workers
        self.poll_seconds,self.backfill_interval=poll_seconds,backfill_interval
        self.tasks=[]
        self.stop_event=asyncio.Event()
        self.initialized=False
        self.monitor=RuntimeMonitor()
        self.watermark=ProducerWatermark(archive_worker.queue,archive_low_watermark)
        pool=archive_worker.auxiliary
        self.public_tasks=PublicTaskQueue(redis) if pool and pool.slots else None
        self.producer_idle=False
        self.consumer_rotation=0
        self.remote_control_lock=asyncio.Lock()

    async def initialize(self):
        # No calls to Pixiv or DDL. Fail before starting any worker.
        self.mount.check()
        async with self.sessions() as s:
            await ArchiveRepository(s).assert_schema()
        await self.redis.ping()
        binding_data=dict(deployment=self.deployment_id,account=self.account_id,root=str(self.mount.root))
        if self.database_identity:binding_data['database']=self.database_identity
        binding=json.dumps(binding_data,sort_keys=True,separators=(',',':'))
        if self.require_empty_redis:
            if not await self.redis.eval(BIND_EMPTY,1,BINDING_KEY,binding):
                raise RuntimeError('V10 Redis must be empty or bound to this exact deployment')
        else:
            await self.redis.set(BINDING_KEY,binding,nx=True)
        if decode(await self.redis.get(BINDING_KEY))!=binding:
            raise RuntimeError('V10 Redis namespace belongs to another deployment')
        # On a new Redis DB, both groups start paused. Subsequent starts honor
        # persistent flags; a disabled codec rollout cannot start workers.
        from app.queues.v10_archive_dispatch import PAUSE_KEY
        await self.redis.set(PAUSE_KEY,'1',nx=True)
        await self.redis.set(self.compression.queue.keys[7],'1',nx=True)
        if not self.allow_sync:
            await self.control.set_paused(True)
        if not self.allow_compression:
            await self.compression.queue.pause(True)
        self.initialized=True

    def _ready(self):
        if not self.initialized:raise RuntimeError('V10 runtime not initialized')
        self.mount.check()

    @property
    def primary_limiter(self):
        return getattr(self.archive_worker.client,'rate_limiter',None)

    async def remote_status(self):
        limiter=self.primary_limiter
        if limiter is None:
            # Injected offline clients have no remote limiter.
            return dict(state='ready',reason=None,cooldown_ms=0,
                        account_cooldown_ms=0,shared_cooldown_ms=0)
        try:return await limiter.status()
        except PixivUnavailableError:
            return dict(state='unavailable',reason='limiter_unavailable',cooldown_ms=0,
                        account_cooldown_ms=0,shared_cooldown_ms=0)

    async def remote_ready(self):
        remote=await self.remote_status()
        return remote['state'] not in ('manual_pause','unavailable') and not remote['shared_cooldown_ms']

    async def auth_cooldown(self,client):
        limiter=getattr(client,'rate_limiter',None)
        if limiter is None:return None
        try:return round(await limiter.auth_retry_after(),1)
        except PixivUnavailableError:return None

    async def auxiliary_auth_status(self):
        pool=self.archive_worker.auxiliary
        if not pool:return []
        rows=[]
        for slot in pool.slots:
            redis_auth=await self.auth_cooldown(slot.archive.client)
            rows.append({"account_id":slot.account_id,"role":"auxiliary",
                         "auth_cooldown":round(max(redis_auth or 0,slot.retry_after-time.monotonic(),0),1)})
        return rows

    async def sync_state(self,remote=None,primary_auth=None):
        remote=remote if remote is not None else await self.remote_status()
        if not self.allow_sync:return 'disabled'
        if remote['state']=='manual_pause':
            return 'challenge_paused' if remote['reason']=='challenge' else 'remote_paused'
        if remote['state']=='unavailable':return 'remote_unavailable'
        if await self.control.paused():
            reason=await self.control.reason()
            return 'auth_failed' if reason in ('authentication_failed','account_mismatch') else 'user_paused'
        if remote['shared_cooldown_ms']:return 'rate_limited'
        if primary_auth is None:primary_auth=await self.auth_cooldown(self.archive_worker.client)
        if primary_auth:return 'auth_cooldown'
        return 'running'

    async def set_sync_paused(self,paused):
        if not self.initialized:raise RuntimeError('V10 runtime not initialized')
        async with self.remote_control_lock:
            if not paused:
                self.mount.check()
                if not self.allow_sync:raise ValueError('Sync rollout is not enabled')
                remote=await self.remote_status()
                if remote['state'] in ('manual_pause','unavailable'):
                    raise ValueError('Remote request gate is paused or unavailable; review its status before resuming sync')
            await self.control.set_paused(paused)
            return await self.control.paused()

    async def acknowledge_remote_pause(self,reason):
        """Operator has independently resolved the condition. Clear only local
        latch; sync remains paused, and no upstream request is sent."""
        self._ready()
        async with self.remote_control_lock:
            if not await self.control.paused():raise ValueError('Pause sync before acknowledging remote protection')
            aq=await self.archive_worker.queue.status()
            pq=await self.public_tasks.status() if self.public_tasks else {}
            active=self.monitor.snapshot()['active']
            if aq['running'] or pq.get('running') or any(not t['worker'].startswith('compression') for t in active):
                raise ValueError('Wait for in-flight remote tasks to drain')
            limiter=self.primary_limiter
            if limiter is None:raise ValueError('No remote limiter configured')
            if not await limiter.acknowledge_pause(reason):
                raise ValueError('Remote pause state changed; refresh status before acknowledging')
            return await self.remote_status()

    async def set_compression_paused(self,paused):
        if not self.initialized:raise RuntimeError('V10 runtime not initialized')
        if not paused:
            self.mount.check()
            if not self.allow_compression:raise ValueError('Compression rollout is not enabled')
        await self.compression.queue.pause(paused)
        return (await self.compression.queue.status())['paused']

    async def sync_tick(self):
        self._ready()
        if not self.allow_sync or await self.control.paused() or not await self.remote_ready():return 0
        pressure=await self.watermark.state()
        if pressure['draining']:
            self.producer_idle=False
            return 0
        ids=await self.sync.due(limit=32 if self.public_tasks else 8)
        primary_count=0
        dispatched=0
        self.producer_idle=False
        for sid in ids:
            if self.stop_event.is_set() or await self.control.paused() or not await self.remote_ready():break
            if (await self.watermark.state())['draining']:break
            update(phase="sync", account_id=self.account_id, subscription_id=sid)
            try:
                role=await self.sync.classify(sid) if self.public_tasks else None
                if role=='not_due':continue
                if role=='public':
                    update(phase='public_enqueue',account_id=None)
                    result=await self.public_tasks.enqueue('subscription',sid)
                    self.monitor.finish('sync',result)
                    if result=='queued':dispatched+=1
                    if result=='full':break
                    continue
                if primary_count>=8:break
                if await self.auth_cooldown(self.archive_worker.client):continue
                primary_count+=1
                result=await self.sync.step(sid,role=role) if self.public_tasks else await self.sync.step(sid)
                self.monitor.finish("sync", result)
            except (PixivRemotePausedError,PixivRequestGateUnavailableError,PixivRateLimitedError) as exc:
                self.monitor.finish("sync", exc=exc)
                break
            except PixivAuthenticationUnavailableError as exc:
                self.monitor.finish("sync", exc=exc)
                # The account cooldown and subscription backoff bound retries.
                # Public helper work remains eligible.
                continue
            except PixivAuthError as exc:
                self.monitor.finish("sync", exc=exc)
                await self.control.set_paused(True,reason='authentication_failed')
                break
            except Exception as exc:
                self.monitor.finish('sync', exc=exc)
        self.producer_idle=primary_count==0
        return dispatched+primary_count

    async def public_tick(self):
        if not self.public_tasks or await self.control.paused() or not await self.remote_ready():return None
        # Drain runnable archive work before further discovery adds more.
        if (await self.watermark.state())['draining']:return None
        job=await self.public_tasks.claim()
        if job is None:return None
        async def heartbeat():
            while True:
                await asyncio.sleep(self.public_tasks.lease_ms/3000)
                if not await self.public_tasks.renew(job):return
        hb=asyncio.create_task(heartbeat())
        try:
            if job.kind=='subscription':
                update(phase="public_subscription",subscription_id=int(job.target))
                result=await self.sync.step(int(job.target),role='public')
            else:
                update(phase="public_profile",author_id=job.target)
                result=await self.profiles.refresh(job.target,helper_only=True) if self.profiles else None
            if getattr(result,'outcome',None) in ('busy','paused'):
                await self.public_tasks.defer(job)
            else:
                await self.public_tasks.finish(job)
            return result
        except (PixivRemotePausedError,PixivRequestGateUnavailableError,PixivRateLimitedError,PixivAuthenticationUnavailableError):
            await self.public_tasks.defer(job,60000)
            raise
        except PixivAuthError:
            # Only primary confirmation errors may escape the helper pool.
            await self.control.set_paused(True,reason='authentication_failed')
            await self.public_tasks.defer(job,60000)
            raise
        except Exception:
            # Subscription errors already have durable database backoff.
            # Profile jobs have no SQL retry schedule; keep their handoff.
            if job.kind=='profile':await self.public_tasks.defer(job,60000)
            else:await self.public_tasks.finish(job)
            raise
        finally:
            hb.cancel()
            await asyncio.gather(hb,return_exceptions=True)

    async def consumer_tick(self):
        self._ready()
        if not self.allow_sync or await self.control.paused() or not await self.remote_ready():return None
        pressure=await self.watermark.state()
        self.consumer_rotation+=1
        if not pressure['draining'] and self.consumer_rotation%2==0:
            result=await self.public_tick()
            if result is not None:return result
        result=await self.archive_worker.run_one(allow_primary_public=pressure['draining'] or self.producer_idle or not self.public_tasks)
        if result is not None:return result
        return await self.public_tick()

    async def recheck_tick(self):
        self._ready()
        if not self.allow_sync or await self.control.paused() or not await self.remote_ready() or time.monotonic()<self.next_recheck_tick:return None
        self.next_recheck_tick=time.monotonic()+60
        return await self.rechecks.dispatch()

    async def archive_tick(self):
        self._ready()
        if not self.allow_sync or not await self.remote_ready():return None
        return await self.archive_worker.run_one()

    async def compression_tick(self):
        self._ready()
        if not self.allow_compression:return None
        return await self.compression.run_one()

    async def _cursor(self,key):
        data=await self.redis.get(key)
        return json.loads(decode(data)) if data else {'cursor':None,'next_pass':0}

    async def _save_cursor(self,key,lock_key,token,state):
        if not await self.redis.eval(SET_IF_OWNER,2,lock_key,key,token,json.dumps(state,separators=(',',':'))):
            raise RuntimeError('Backfill cursor lease lost')

    async def compression_backfill_tick(self):
        self._ready()
        if not self.allow_compression or (await self.compression.queue.status())['paused']:return None
        key=COMP_CURSOR
        lock_key=key+':lock'
        token=uuid.uuid4().hex
        lease=RenewingRedisLock(self.redis,lock_key,ttl_seconds=120,wait_seconds=0)
        if not await lease.acquire(token=token):return None
        try:
            state=await self._cursor(key)
            if state['next_pass']>time.time():return None
            result=await self.compression.backfill_batch(state['cursor'] or 0,limit=128)
            if result['end']:
                state={'cursor':None,'next_pass':time.time()+self.backfill_interval}
            else:
                state={'cursor':result['next_cursor'],'next_pass':0}
            lease.ensure_alive()
            await self._save_cursor(key,lock_key,token,state)
            return result
        finally:await lease.release()

    async def profile_backfill_tick(self):
        self._ready()
        if not self.allow_sync or self.profiles is None or await self.control.paused() or not await self.remote_ready():return None
        key=PROFILE_CURSOR
        lock_key=key+':lock'
        token=uuid.uuid4().hex
        lease=RenewingRedisLock(self.redis,lock_key,ttl_seconds=120,wait_seconds=0)
        if not await lease.acquire(token=token):return None
        try:
            state=await self._cursor(key)
            if state['next_pass']>time.time():return None
            ids=await self.profiles.missing_batch(after_id=state['cursor'],limit=1)
            if not ids:
                state={'cursor':None,'next_pass':time.time()+self.backfill_interval}
                result=None
            else:
                update(phase="profile", author_id=str(ids[0]))
                try:
                    if positive_id(ids[0])==ids[0]:
                        update(account_id=self.account_id)
                except ValueError:
                    pass
                try:
                    if self.public_tasks and str(ids[0]).isascii() and str(ids[0]).isdigit() and 0<int(ids[0])<10**32 and str(int(ids[0]))==ids[0]:
                        update(phase='profile_enqueue',account_id=None)
                        queued=await self.public_tasks.enqueue('profile',ids[0])
                        if queued not in ('queued','duplicate'):return None
                        result=queued
                    else:
                        result=await self.profiles.refresh(ids[0])
                except (PixivRemotePausedError,PixivRequestGateUnavailableError,PixivRateLimitedError,PixivAuthenticationUnavailableError):
                    return None
                except PixivAuthError:
                    await self.control.set_paused(True,reason='authentication_failed')
                    return None
                except Exception as exc:
                    # Missing profile remains discoverable in the next pass.
                    self.monitor.finish('profile_backfill', exc=exc)
                    result=None
                if await self.control.paused():return None
                state={'cursor':ids[0],'next_pass':0}
            lease.ensure_alive()
            await self._save_cursor(key,lock_key,token,state)
            return result
        finally:await lease.release()

    async def _loop(self,name,fn):
        while not self.stop_event.is_set():
            with self.monitor.scope(name):
                try:
                    result=await fn()
                    self.monitor.finish(name, result)
                except Exception as exc:
                    self.monitor.finish(name, exc=exc)
            await self.monitor.flush(self.redis)
            try:await asyncio.wait_for(self.stop_event.wait(),timeout=self.poll_seconds)
            except TimeoutError:pass

    async def start(self):
        if self.tasks:raise RuntimeError('V10 runtime already running')
        if not self.initialized:await self.initialize()
        self.stop_event.clear()
        workers=[('sync',self.sync_tick),('recheck',self.recheck_tick),('profile_backfill',self.profile_backfill_tick),
                 ('compression_backfill',self.compression_backfill_tick)]
        workers.extend((f'archive_{i}',self.consumer_tick) for i in range(self.archive_workers))
        workers.extend((f'compression_{i}',self.compression_tick) for i in range(self.compression_workers))
        self.tasks=[asyncio.create_task(self._loop(name,fn),name='v10_'+name) for name,fn in workers]

    async def stop(self):
        # No new work once stopping; in-flight archive and codec operations
        # drain cooperatively. Interrupted processes recover via queue leases.
        self.stop_event.set()
        if self.tasks:
            await asyncio.gather(*self.tasks,return_exceptions=True)
            self.tasks=[]
        await self.library.statistics.close()

    async def monitoring(self, limit=30):
        snapshot=self.monitor.snapshot()
        snapshot["recent"]=await self.monitor.history(self.redis)
        remote=await self.remote_status()
        primary_auth=await self.auth_cooldown(self.archive_worker.client)
        accounts=[{"account_id":self.account_id,"role":"primary","auth_cooldown":primary_auth}]
        accounts.extend(await self.auxiliary_auth_status())
        snapshot["remote_requests"]=remote
        snapshot["sync_state"]=await self.sync_state(remote,primary_auth)
        snapshot["sync_pause_reason"]=await self.control.reason()
        for account in accounts:
            account["tasks"]=[row for row in snapshot["active"] if row.get("account_id")==account["account_id"]]
        snapshot["accounts"]=accounts
        snapshot["archive"]=await self.archive_worker.queue.details(limit)
        snapshot["public_queue"]=await self.public_tasks.status() if self.public_tasks else None
        snapshot["producer"]={**await self.watermark.state(),"idle":self.producer_idle}
        snapshot["compression"]=await self.compression.queue.details(limit)
        return snapshot

    async def status(self):
        try:self.mount.check();mounted=True
        except ArchiveStorageError:mounted=False
        secondary=await check_download(self.archive_worker.disk,self.mount.root,self.secondary_gate,
            work_type='illust',discovery_type='related_follow')
        remote=await self.remote_status()
        primary_auth=await self.auth_cooldown(self.archive_worker.client)
        auxiliary=self.archive_worker.auxiliary.status() if self.archive_worker.auxiliary else {'configured':0,'busy':0,'auth_cooldown':0}
        auxiliary['auth_cooldown']=sum(bool(a['auth_cooldown']) for a in await self.auxiliary_auth_status())
        return {'remote_requests':remote,'sync_state':await self.sync_state(remote,primary_auth),
                'sync_pause_reason':await self.control.reason(),'primary_auth_cooldown':primary_auth,
                'secondary_images_enabled':self.archive_worker.disk.secondary_images_ready,
                'secondary_images_ready':mounted and self.initialized and secondary.allowed,
                'secondary_images_reason':secondary.reason if mounted else 'mount_unavailable',
                'initialized':self.initialized,'archive_mounted':mounted,'sync_paused':await self.control.paused(),
                'archive_queue':await self.archive_worker.queue.status(),'public_queue':await self.public_tasks.status() if self.public_tasks else None,
                'producer':{**await self.watermark.state(),'idle':self.producer_idle},'compression_queue':await self.compression.queue.status(),
                'auxiliary_accounts':auxiliary,
                'sync_rollout_enabled':self.allow_sync,'compression_rollout_enabled':self.allow_compression,'original_reclaim_enabled':self.compression.allow_reclaim,'workers_running':len([t for t in self.tasks if not t.done()])}


def assemble_runtime(*,sessions,redis,client,materializer,storage_root:Path,mount_point:Path,
                     main_account_id,deployment_id,avatar_http_client=None,codec=None,disk_policy=None,
                     allow_compression=False,archive_workers=1,compression_workers=2,
                     archive_capacity=10000,compression_capacity=3000,poll_seconds=1,
                     volume_id=None,allow_sync=True,database_identity=None,require_empty_redis=False,auxiliary_clients=(),allow_reclaim=False,archive_low_watermark=None):
    mount=ArchiveMount.verify(storage_root,mount_point,volume_id)
    if Path(materializer.root).resolve()!=mount.root:
        raise ValueError('Materializer root differs from guarded archive')
    if getattr(client,'public_only',False):
        raise ValueError('V10 assembly requires primary client')
    disk=disk_policy or DiskAdmissionPolicy()
    if disk.secondary_images_ready and not (allow_compression and allow_reclaim):
        raise ValueError('Secondary image rollout requires compression and original reclaim')
    if allow_reclaim and not allow_compression:raise ValueError('Reclaim requires compression rollout')
    storage=TransparentStorage(mount.root,codec,mount_guard=mount)
    aq=ArchiveDispatchQueue(redis,max_pending=archive_capacity)
    cq=CompressionQueue(redis,max_pending=compression_capacity,default_paused=True)
    secondary_gate=SecondaryImageGate(cq,enabled=disk.secondary_images_ready)

    async def compression_admission(asset):
        try:mount.check()
        except ArchiveStorageError:return 'mount_unavailable'
        # Until safe deletion is enabled, compression uses additional space.
        # Keep a minimum reserve plus bounded codec staging overhead.
        if shutil.disk_usage(mount.root).free<disk.all_archive_min_free_bytes+asset.original_size*5:
            return 'compression_disk_reserve'
        return None

    compression=CompressionService(sessions,cq,storage,admission=compression_admission,allow_reclaim=allow_reclaim)
    archive=ArchiveService(sessions,redis,client,materializer,storage,compression,primary=True)
    profiles=AuthorProfileService(sessions,redis,client,AvatarStorage(mount.root,avatar_http_client,mount_guard=mount),
                                  main_account_id=main_account_id,disk_policy=disk) if avatar_http_client is not None else None
    sync=SyncService(sessions,redis,client,aq,main_account_id=main_account_id,archive_root=mount.root,disk_policy=disk,profiles=profiles,secondary_gate=secondary_gate)
    auxiliary_services=[]
    for aid,helper,helper_materializer in auxiliary_clients:
        if positive_id(aid)==positive_id(main_account_id) or Path(helper_materializer.root).resolve()!=mount.root:
            raise ValueError('Invalid auxiliary archive identity or root')
        auxiliary_services.append((aid,ArchiveService(sessions,redis,helper,helper_materializer,storage,compression,primary=False)))
    pool=AuxiliaryArchivePool(auxiliary_services)
    if profiles is not None:profiles.auxiliary=pool
    sync.auxiliary=pool
    worker=ArchiveWorker(sessions,aq,archive,client=client,main_account_id=main_account_id,mount=mount,disk_policy=disk,auxiliary=pool,secondary_gate=secondary_gate)
    library=LibraryService(sessions,storage,DecodedCache())
    return V10Runtime(sessions=sessions,redis=redis,mount=mount,account_id=main_account_id,deployment_id=deployment_id,
                      sync=sync,archive_worker=worker,compression=compression,profiles=profiles,library=library,
                      allow_compression=allow_compression,archive_workers=archive_workers,
                      compression_workers=compression_workers,poll_seconds=poll_seconds,allow_sync=allow_sync,
                      database_identity=database_identity,require_empty_redis=require_empty_redis,secondary_gate=secondary_gate,archive_low_watermark=archive_low_watermark)
