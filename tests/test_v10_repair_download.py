from pathlib import Path
from types import SimpleNamespace
import hashlib
import httpx
import pytest

from app.models.work import WorkType
from app.schemas.pixiv import RemoteAsset,RemoteSnapshot
from app.storage.local_storage import LocalStorage
from app.storage.transparent_storage import Asset


async def test_real_materializer_targeted_cdn_download_and_redirect_denial(tmp_path):
    root=tmp_path.resolve()
    settings=SimpleNamespace(storage_root=root,max_asset_bytes=100,storage_min_free_bytes=0)
    storage=LocalStorage(settings=settings,rate_limiter=object())
    folder=root/'illust/42/versions/1'
    folder.mkdir(parents=True)
    content=b'123456'
    asset=Asset(folder,'1.jpg',hashlib.sha256(content).hexdigest(),len(content),'illust','image',1,3)
    snapshot=RemoteSnapshot(pixiv_id=42,work_type=WorkType.ILLUST,version_token='a'*64,assets=[
        RemoteAsset(page_index=0,filename='0.jpg',url='https://i.pximg.net/0.jpg'),
        RemoteAsset(page_index=1,filename='1.jpg',url='https://i.pximg.net/1.jpg')])
    calls=[]
    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200,headers={'content-type':'image/jpeg'},content=content)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler),follow_redirects=True) as client:
        storage.shared_http_client=client
        await storage.fetch_repair_candidate(snapshot,asset,folder/'candidate')
        assert (folder/'candidate').read_bytes()==content and calls==['https://i.pximg.net/1.jpg']
        snapshot.assets[1].url='https://example.invalid/1.jpg'
        with pytest.raises(ValueError,match='safe matching'):
            await storage.fetch_repair_candidate(snapshot,asset,folder/'candidate2')
        assert len(calls)==1
    def redirect(request):
        calls.append(str(request.url))
        return httpx.Response(302,headers={'location':'https://example.invalid/1.jpg'})
    snapshot.assets[1].url='https://i.pximg.net/1.jpg'
    async with httpx.AsyncClient(transport=httpx.MockTransport(redirect),follow_redirects=True) as client:
        storage.shared_http_client=client
        with pytest.raises(httpx.HTTPStatusError):
            await storage.fetch_repair_candidate(snapshot,asset,folder/'candidate2')
        assert calls[-1]=='https://i.pximg.net/1.jpg' and len(calls)==2
        assert not (folder/'candidate2').exists()
