import hashlib
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from sqlalchemy import text
from PIL import Image
import pytest
from app.models.v10 import V10Base, Author, Work, WorkVersion, WorkVersionFile
from app.queues.compression import CompressionQueue
from app.services.v10_compression import CompressionService
from app.storage.transparent_storage import TransparentStorage

@pytest.mark.asyncio
async def test_backfill_cursor_and_history_page_count(tmp_path,maintenance_redis):
    engine=create_async_engine('sqlite+aiosqlite:///:memory:')
    factory=async_sessionmaker(engine,expire_on_commit=False)
    folder=tmp_path/'illust'/'99'/'versions'/'1'
    folder.mkdir(parents=True)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(V10Base.metadata.create_all)
            await conn.execute(text('INSERT INTO schema_version(id,version) VALUES(1,10)'))
        async with factory() as s:
            s.add(Author(id='1',name='a'))
            await s.flush()
            w=Work(pixiv_id='99',work_kind='illust',type='illust',title='a',author_id='1',page_count=1,current_version_no=2,version_token='b'*64)
            s.add(w);await s.flush()
            v=WorkVersion(work_id=w.id,version_num=1,version_token='a'*64,title='old',storage_path=str(folder))
            s.add(v);await s.flush()
            for i in range(3):
                p=folder/f'{i}.png';Image.new('RGB',(8,8)).save(p);data=p.read_bytes()
                s.add(WorkVersionFile(version_id=v.id,page_index=i,file_type='image',file_path=p.name,file_size=len(data),file_hash=hashlib.sha256(data).hexdigest()))
            await s.commit()
        q=CompressionQueue(maintenance_redis,max_pending=1)
        service=CompressionService(factory,q,TransparentStorage(tmp_path))
        result=await service.backfill_batch()
        assert result=={'next_cursor':2,'queued':1,'full':True,'end':False}
        claim=await q.claim()
        assert claim.file_id==2 and (await service.resolve(2)).page_count==3
        assert await q.finish(claim)
        result=await service.backfill_batch(result['next_cursor'])
        assert result=={'next_cursor':3,'queued':1,'full':False,'end':True}
    finally: await engine.dispose()
