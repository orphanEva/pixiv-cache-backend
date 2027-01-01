"""Conservative, bounded per-lane incremental frontier.

Pixiv offset/bookmark pagination is mutable, not a snapshot. An ordered
overlap is an optimization, not proof of an unchanged tail. A periodic
end-to-end scan is mandatory. Never update the anchor from a partial page.
"""
from datetime import datetime, timedelta
from app.queues.v10_archive_dispatch import positive_id

HEAD_LIMIT = 60
MIN_OVERLAP = 16
FULL_INTERVAL = timedelta(days=7)


def scope_for(row, account, discovery):
    return dict(account=account, type=row.type, target=row.target_id,
                restrict=row.restrict_mode, include_novel=bool(row.include_novel),
                include_illust=bool(row.include_illust), expand_series=bool(row.expand_series),
                discovery=discovery)


def valid_ids(values):
    if not isinstance(values, list) or len(values)>HEAD_LIMIT:
        return False
    try:
        return all(isinstance(v,str) and positive_id(v)==v for v in values)
    except ValueError:
        return False


def timestamp(value, clock):
    try:
        parsed=datetime.fromisoformat(value)
        return parsed if parsed.tzinfo is None and parsed<=clock else None
    except (ValueError,TypeError):
        return None


def load_frontiers(saved, scope):
    if isinstance(saved,dict) and saved.get('v10_work_frontier')==1 and saved.get('scope')==scope and isinstance(saved.get('lanes'),dict):
        return dict(saved['lanes'])
    return {}


def start_lane(saved, clock):
    saved=saved if isinstance(saved,dict) else {}
    anchor=saved.get('head')
    last_full=timestamp(saved.get('last_full_at'),clock)
    incremental=(last_full is not None and clock-last_full<FULL_INTERVAL and valid_ids(anchor)
                 and len(anchor)>=MIN_OVERLAP and len(set(anchor))==len(anchor))
    return dict(mode='incremental' if incremental else 'full',
                anchor=anchor if incremental else [], last_full_at=last_full.isoformat() if incremental else None,
                head=[],tail=[],pages=0)


def valid_plan(plan,clock):
    if not isinstance(plan,dict) or plan.get('mode') not in ('full','incremental'):
        return False
    if not all(valid_ids(plan.get(k)) for k in ('anchor','head','tail')):
        return False
    anchor=plan['anchor']
    if len(set(plan['head']))!=len(plan['head']) or type(plan.get('pages')) is not int or plan['pages']<0:
        return False
    if plan['mode']=='full':
        return not anchor and not plan['tail'] and plan.get('last_full_at') is None
    last_full=timestamp(plan.get('last_full_at'),clock)
    return (len(anchor)>=MIN_OVERLAP and len(set(anchor))==len(anchor)
            and len(plan['tail'])<len(anchor) and last_full is not None and clock-last_full<FULL_INTERVAL)


def advance(plan, ids, *, next_cursor, clock):
    """Called only after every work on the fetched page has a durable handoff.
    Match the ENTIRE previous ordered head, possibly across page boundaries.
    A singleton ID, arbitrary intersection or ID greater-than check is unsafe.
    """
    plan=dict(plan)
    head=list(plan['head'])
    seen=set(head)
    for wid in ids:
        if len(head)>=HEAD_LIMIT:break
        if wid not in seen:
            head.append(wid);seen.add(wid)
    plan['head']=head
    plan['pages']+=1
    anchor=plan['anchor']
    joined=plan['tail']+ids
    matched=bool(anchor) and any(joined[i:i+len(anchor)]==anchor for i in range(len(joined)-len(anchor)+1))
    plan['tail']=joined[-(len(anchor)-1):] if anchor else []
    # If this happens on the last page, it is a full scan regardless of mode.
    done=next_cursor is None or matched
    entry=None
    if done:
        entry=dict(head=head, last_full_at=clock.isoformat() if next_cursor is None else plan['last_full_at'],
                   completed_at=clock.isoformat(), last_mode='full' if next_cursor is None else 'incremental',
                   pages=plan['pages'])
    return plan,entry
