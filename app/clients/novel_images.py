"""Novel-scoped image references; never resolve a cross-work ID independently."""
import hashlib
import json
import re
from pathlib import PurePosixPath
from urllib.parse import urlsplit

from app.schemas.pixiv import RemoteAsset

TAG = re.compile(r"\[(uploadedimage|pixivimage):([0-9]{1,20}(?:-[0-9]{1,6})?)\]")
EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp"}


def references(text: str) -> list[tuple[str, str]]:
    return list(dict.fromkeys(TAG.findall(text)))[:330]


def image_stem(kind: str, identifier: str) -> str:
    return f"novel-{kind}-{identifier}"


def safe_image_url(url):
    if not isinstance(url, str):
        return None
    try:
        parsed = urlsplit(url)
        suffix = PurePosixPath(parsed.path).suffix.lower()
        if (parsed.scheme == "https" and parsed.netloc.lower() in {"i.pximg.net", "i.pximg.net:443"}
                and suffix in EXTENSIONS and not parsed.fragment):
            return suffix
    except ValueError:
        pass
    return None


def resolve_assets(text: str, uploaded: dict, inserted: dict) -> list[RemoteAsset]:
    assets = []
    for index, (kind, identifier) in enumerate(references(text), 1):
        entry = (uploaded if kind == "uploadedimage" else inserted).get(identifier)
        if not isinstance(entry, dict):
            continue
        if kind == "uploadedimage":
            urls = entry.get("urls")
        else:
            if entry.get("visible") is not True:
                continue
            illust = entry.get("illust")
            urls = illust.get("images") if isinstance(illust, dict) else None
        url = urls.get("original") if isinstance(urls, dict) else None
        suffix = safe_image_url(url)
        if suffix:
            assets.append(RemoteAsset(page_index=index, url=url,
                filename=image_stem(kind, identifier) + suffix))
    return assets


def image_version_token(base: str, assets: list[RemoteAsset]) -> str:
    if not assets:
        return base
    # Ignore transient query parameters. Filenames identify the tag and page.
    mapping = [(asset.filename, urlsplit(asset.url).path) for asset in assets]
    return hashlib.sha256(json.dumps([base, mapping], separators=(",", ":")).encode()).hexdigest()
