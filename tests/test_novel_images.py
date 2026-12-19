from pathlib import Path

import httpx
import pytest

from app.clients.novel_images import references, resolve_assets, image_version_token
from app.clients.pixiv_web_client import PixivWebClient
from app.core.config import get_settings
from app.models.work import WorkType
from app.schemas.pixiv import RemoteSnapshot
from app.storage.local_storage import LocalStorage

TEXT = "正文[uploadedimage:12]中间[pixivimage:42-2][uploadedimage:12][pixivimage:99]"
URL = "https://i.pximg.net/img-original/test.png"


def test_reference_resolution_is_scoped_and_deduplicated():
    assert references(TEXT) == [("uploadedimage", "12"), ("pixivimage", "42-2"), ("pixivimage", "99")]
    assets = resolve_assets(TEXT, {"12": {"urls": {"original": URL}}}, {
        "42-2": {"visible": True, "illust": {"images": {"original": URL}}},
        "99": {"visible": False, "illust": {"images": {"original": URL}}},
    })
    assert [a.filename for a in assets] == ["novel-uploadedimage-12.png", "novel-pixivimage-42-2.png"]
    for url in ("http://i.pximg.net/a.png", "https://i.pximg.net.evil/a.png",
                "https://i.pximg.net@evil/a.png", "https://i.pximg.net/a.svg"):
        assert not resolve_assets(TEXT, {"12": {"urls": {"original": url}}}, {})
    assert image_version_token("base", []) == "base"
    assert image_version_token("base", assets) != "base"


@pytest.mark.asyncio
async def test_web_novel_scoped_urls_and_version_guard():
    seen = []
    def handler(request):
        seen.append(request)
        if request.url.path.endswith("insert_illusts"):
            assert request.url.params["id[0]"] == "42-2"
            return httpx.Response(200, json={"body": {"42-2": {"visible": True}, "unrequested": {}}})
        return httpx.Response(200, json={"body": {"id": "10", "content": TEXT,
            "textEmbeddedImages": {"12": {"urls": {"original": URL}}}}})
    class Pacer:
        async def wait(self): pass
    client = PixivWebClient(cookie="secret", transport=httpx.MockTransport(handler), rate_limiter=Pacer())
    assert "12" in await client.novel_embedded_images(10, TEXT, include_cookie=False)
    assert not await client.novel_embedded_images(10, "different text", include_cookie=False)
    assert await client.novel_inserted_images(10, ["42-2"], include_cookie=False) == {"42-2": {"visible": True}}
    assert all("cookie" not in req.headers for req in seen)


@pytest.mark.asyncio
async def test_materialize_partial_novel_preserves_raw_text_and_fingerprints_saved_files(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "storage_root", tmp_path)
    monkeypatch.setattr(get_settings(), "storage_min_free_bytes", 0)
    assets = resolve_assets(TEXT, {"12": {"urls": {"original": URL}}}, {
        "42-2": {"visible": True, "illust": {"images": {"original": URL.replace("test", "redirect")}}}})
    snapshot = RemoteSnapshot(pixiv_id=123, work_type=WorkType.NOVEL,
        text_content=TEXT, version_token=image_version_token("base", assets),
        novel_text_version_token="base", assets=assets)
    storage = LocalStorage()
    def handler(req):
        if req.url.path.endswith("redirect.png"):
            return httpx.Response(302, headers={"location":"https://other.invalid/image.png"})
        assert req.url.host == "i.pximg.net"
        return httpx.Response(200, content=b"image", headers={"content-type":"image/png"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        storage.shared_http_client = client
        _, files = await storage.materialize(snapshot, 1)
    assert len(files) == 2
    assert Path(files[0]["local_path"]).read_text() == TEXT
    assert files[1]["file_type"] == "image"
    assert snapshot.version_token == image_version_token("base", assets[:1])
    assert snapshot.metadata["archive_novel_image_names"] == [assets[0].filename]
