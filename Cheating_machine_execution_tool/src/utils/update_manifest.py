"""Release metadata shared by the publisher and the desktop reader (stdlib only)."""
from datetime import datetime
import json
import re

REPOSITORY = "oscarouxue-coder/Power_OnOff_Assistant"
INSTALLER = "DUTPilot_Setup.exe"
MAX_MANIFEST_BYTES = 1024 * 1024
TAG = re.compile(r"[vV]?[0-9]+\.[0-9]+\.[0-9]+")


def release_manifest(release: dict, repository: str = REPOSITORY) -> dict:
    """Whitelist only the public fields needed by the client. Never copy arbitrary URLs."""
    if not isinstance(release, dict) or release.get("draft") is not False or release.get("prerelease") is not False:
        raise ValueError("仅接受正式发布的版本清单")
    tag = release.get("tag_name")
    if not isinstance(tag, str) or not TAG.fullmatch(tag):
        raise ValueError("清单版本号无效")
    base = f"https://github.com/{repository}/releases"
    if release.get("html_url") != f"{base}/tag/{tag}":
        raise ValueError("清单发布地址与仓库或版本不一致")
    published = release.get("published_at")
    notes = release.get("body")
    if not isinstance(published, str) or datetime.fromisoformat(published.replace("Z", "+00:00")).tzinfo is None:
        raise ValueError("清单发布日期无效")
    if notes is not None and not isinstance(notes, str):
        raise ValueError("清单更新说明无效")
    assets = release.get("assets")
    if not isinstance(assets, list) or len(assets) != 2 or not all(isinstance(a, dict) for a in assets):
        raise ValueError("清单必须包含安装包和同名校验文件")
    selected = []
    for name in (INSTALLER, INSTALLER + ".sha256.txt"):
        asset = next((a for a in assets if a.get("name") == name), {})
        url = f"{base}/download/{tag}/{name}"
        size, digest = asset.get("size"), asset.get("digest")
        if asset.get("browser_download_url") != url or asset.get("state") != "uploaded":
            raise ValueError(f"清单附件未上传或地址错误：{name}")
        if type(size) is not int or size <= 0 or not isinstance(digest, str) or not re.fullmatch("sha256:[a-fA-F0-9]{64}", digest):
            raise ValueError(f"清单附件大小或 SHA256 无效：{name}")
        selected.append(dict(name=name, browser_download_url=url, size=size, state="uploaded", digest=digest.lower()))
    return dict(schema=1, tag_name=tag, draft=False, prerelease=False, html_url=release["html_url"],
                published_at=published, body=notes or "", assets=selected)


def manifest_bytes(release: dict) -> bytes:
    data = (json.dumps(release_manifest(release), ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if len(data) > MAX_MANIFEST_BYTES:
        raise ValueError("版本清单过大")
    return data
