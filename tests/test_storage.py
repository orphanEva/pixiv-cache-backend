from pathlib import Path

import pytest

from app.core.config import get_settings
from app.models.work import WorkType
from app.schemas.pixiv import RemoteSnapshot
from app.storage.local_storage import LocalStorage


@pytest.mark.asyncio
async def test_novel_materialize(tmp_path: Path):
    settings = get_settings()
    old_root = settings.storage_root
    settings.storage_root = tmp_path
    try:
        storage = LocalStorage()
        snapshot = RemoteSnapshot(
            pixiv_id=123,
            work_type=WorkType.NOVEL,
            title="demo",
            text_content="hello pixiv",
            version_token="x" * 64,
        )
        root, assets = await storage.materialize(snapshot, 1)
        assert Path(root).exists()
        assert Path(assets[0]["local_path"]).read_text() == "hello pixiv"
        assert assets[0]["size_bytes"] == len("hello pixiv".encode())
        assert len(assets[0]["sha256"]) == 64
    finally:
        settings.storage_root = old_root


@pytest.mark.asyncio
async def test_resume_verified_image_pages_after_failure(tmp_path, monkeypatch):
    import hashlib
    import httpx
    from app.schemas.pixiv import RemoteAsset
    settings = get_settings()
    monkeypatch.setattr(settings, "storage_root", tmp_path)
    monkeypatch.setattr(settings, "storage_min_free_bytes", 0)
    monkeypatch.setattr(settings, "pixiv_image_resume_enabled", True)
    storage = LocalStorage()
    snapshot = RemoteSnapshot(pixiv_id=777, work_type=WorkType.ILLUST, version_token="a"*64,
        assets=[RemoteAsset(page_index=i, url=f"https://example.invalid/{i}.png", filename=f"{i}.png")
                for i in range(3)])
    calls = []
    fail = True
    async def fake_download(client, url, path, **kwargs):
        calls.append(url)
        if fail and url.endswith("/2.png"):
            raise httpx.ReadTimeout("temporary")
        content = url.encode()
        path.write_bytes(content)
        return hashlib.sha256(content).hexdigest(), len(content)
    monkeypatch.setattr(storage, "_download_stream", fake_download)
    with pytest.raises(httpx.ReadTimeout):
        await storage.materialize(snapshot, 1)
    assert not storage.version_dir(WorkType.ILLUST, 777, 1).exists()
    fail = False
    calls.clear()
    path, assets = await storage.materialize(snapshot, 1)
    assert calls == ["https://example.invalid/2.png"]
    assert len(assets) == 3
    assert all(Path(a["local_path"]).is_file() for a in assets)
    assert not (Path(path) / ".manifest.json").exists()
