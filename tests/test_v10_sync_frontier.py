from datetime import datetime,timedelta
from app.services.v10_sync_frontier import advance,start_lane,valid_plan,load_frontiers

CLOCK=datetime(2027,1,1)


def test_frontier_match_is_ordered_contiguous_across_page_boundaries():
    anchor=[str(n) for n in range(1,61)]
    p=start_lane({'head':anchor,'last_full_at':CLOCK.isoformat()},CLOCK)
    assert p['mode']=='incremental'
    p,done=advance(p,['99']+anchor[:20],next_cursor={'offset':21},clock=CLOCK)
    assert done is None
    # A single old ID or a whole unordered set isn't sufficient.
    p,done=advance(p,list(reversed(anchor)),next_cursor={'offset':81},clock=CLOCK)
    assert done is None
    p,done=advance(p,anchor[:30],next_cursor={'offset':111},clock=CLOCK)
    assert done is None
    p,done=advance(p,anchor[30:],next_cursor={'offset':141},clock=CLOCK)
    assert done['last_mode']=='incremental' and done['last_full_at']==CLOCK.isoformat()
    assert len(done['head'])==60 and len(p['tail'])<=59


def test_invalid_legacy_future_and_small_frontiers_force_full():
    base={'head':[str(n) for n in range(1,61)],'last_full_at':CLOCK.isoformat()}
    for saved in (None, {'head':['1'],'last_full_at':CLOCK.isoformat()},
                  dict(base,last_full_at=(CLOCK+timedelta(days=1)).isoformat()),
                  dict(base,head=['1']*60),dict(base,head=[str(n) for n in range(1,62)]),
                  dict(base,last_full_at='garbage')):
        assert start_lane(saved,CLOCK)['mode']=='full'
    p=start_lane(base,CLOCK)
    assert valid_plan(p,CLOCK)
    assert not valid_plan(p,CLOCK+timedelta(days=7))
    assert load_frontiers({'v10_work_frontier':1,'scope':{'account':'1'},'lanes':{'own_novel':base}},
                          {'account':'2'})=={}
