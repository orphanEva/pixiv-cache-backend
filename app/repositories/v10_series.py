"""V10 series catalogue and authoritative chapter order; no remote/queue calls."""
from __future__ import annotations

from dataclasses import dataclass
from sqlalchemy import select
from app.models.v10 import Series, SeriesMember, Work, SyncSubscription
from app.queues.v10_archive_dispatch import positive_id
from app.repositories.v10_archive import ArchiveRepository, V10Conflict, now, upsert
from app.repositories.v10_subscriptions import SubscriptionRepository


@dataclass(frozen=True)
class SeriesCatalog:
    id: int
    author_id: str
    member_ids: tuple[str,...]


class SeriesRepository:
    def __init__(self,session):
        self.session=session
        self.archive=ArchiveRepository(session)

    async def subscribe(self,kind,pixiv_id,*,interval_seconds=86400,account_id=None,direct_evidence=False):
        if kind not in ('novel','manga'):
            raise ValueError('Invalid series type')
        target=positive_id(pixiv_id)
        if not 60<=interval_seconds<=365*86400:
            raise ValueError('Invalid subscription interval')
        account_id=positive_id(account_id) if account_id is not None else None
        values=dict(type=kind+'_series',target_id=target,restrict_mode='public',
                    include_novel=kind=='novel',include_illust=kind=='manga',expand_series=False,
                    enabled=True,interval_seconds=interval_seconds,account_id=account_id,next_run_at=now())
        await self.session.execute(upsert(self.session,SyncSubscription,values,['type','target_id','restrict_mode'],{}))
        row=(await self.session.scalars(select(SyncSubscription).where(SyncSubscription.type==values['type'],
             SyncSubscription.target_id==target,SyncSubscription.restrict_mode=='public').with_for_update())).one()
        if account_id and row.account_id and row.account_id!=account_id:
            raise V10Conflict('Series subscription belongs to another account')
        if direct_evidence:
            if not account_id:
                raise ValueError('Direct collection evidence needs main account')
            marker=dict(row.frontier_json) if isinstance(row.frontier_json,dict) else {}
            marker['v10_direct_series_account']=account_id
            row.frontier_json=marker
            if row.account_id is None:
                row.account_id=account_id
        await self.session.flush()
        return row

    async def reconcile(self,kind,pixiv_id,payload,*,direct_evidence=False,max_members=2000):
        if kind not in ('novel','manga') or not isinstance(payload,dict):
            raise ValueError('Invalid series payload')
        sid=positive_id(pixiv_id)
        if positive_id(payload.get('series_id'))!=sid or payload.get('series_type')!=kind:
            raise ValueError('Series identity mismatch')
        aid=positive_id(payload.get('author_id'))
        works=payload.get('works')
        if not isinstance(works,list) or len(works)>max_members:
            raise ValueError('Invalid series member count')
        orders={}
        for item in works:
            if not isinstance(item,dict) or item.get('kind') not in (('novel',) if kind=='novel' else ('illust','manga')):
                raise ValueError('Wrong chapter namespace')
            wid=positive_id(item.get('id'))
            order=item.get('order')
            if order is not None:
                if isinstance(order,bool) or not str(order).isdigit() or not 0<int(order)<2**32:
                    raise ValueError('Invalid chapter order')
                order=int(order)
            if wid in orders:
                raise ValueError('Duplicate chapter ID')
            orders[wid]=order
        total=payload.get('published_total',len(works))
        if isinstance(total,bool) or not str(total).isdigit() or not len(works)<=int(total)<2**32:
            raise ValueError('Invalid published chapter count')
        title=payload.get('title')
        caption=payload.get('caption')
        if not isinstance(title,str) or (caption is not None and not isinstance(caption,str)):
            raise ValueError('Invalid series metadata')
        if direct_evidence:
            await SubscriptionRepository(self.session).observe_author(aid,reason='direct_bookmark',name=payload.get('author_name') or '')
        else:
            await self.archive.author(aid,name=payload.get('author_name') or '')
        row=(await self.session.scalars(select(Series).where(Series.type==kind,Series.pixiv_id==sid).with_for_update())).one_or_none()
        if row is None:
            row=Series(type=kind,pixiv_id=sid,author_id=aid,title=title[:255])
            self.session.add(row)
            await self.session.flush()
            await self.archive._adjust_count(aid,kind+'_series',1)
        elif row.author_id!=aid:
            raise V10Conflict('Series creator does not match registered owner')
        row.title=title[:255]
        row.caption=caption
        row.published_total=int(total)
        row.is_completed=bool(payload.get('is_completed',False))
        ns='novel' if kind=='novel' else 'illust'
        ids=list(orders)
        for i in range(0,len(ids),500):
            batch=ids[i:i+500]
            archived={w.pixiv_id:w for w in (await self.session.scalars(select(Work).where(
                Work.work_kind==ns,Work.pixiv_id.in_(batch)))).all()}
            for wid in batch:
                work=archived.get(wid)
                if work is not None and (work.author_id!=aid or work.type not in (('novel',) if kind=='novel' else ('illust','manga'))):
                    raise V10Conflict('Chapter owner or type conflicts with archive')
                status='archived' if work else 'discovered'
                values=dict(series_id=row.id,pixiv_work_id=wid,series_order=orders[wid],
                            work_id=work.id if work else None,status=status)
                updates={}
                if orders[wid] is not None:
                    updates['series_order']=orders[wid]
                if work:
                    updates.update(work_id=work.id,status='archived',last_error=None)
                await self.session.execute(upsert(self.session,SeriesMember,values,['series_id','pixiv_work_id'],updates))
        # Remote omissions never delete historical archive membership.
        await self.session.flush()
        return SeriesCatalog(row.id,aid,tuple(ids))
