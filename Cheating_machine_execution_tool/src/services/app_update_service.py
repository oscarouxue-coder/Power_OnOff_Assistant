from __future__ import annotations

import hashlib
from datetime import datetime
import os
import re
import threading
import time
import uuid
import zipfile
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit
from src.core.setup_package import SETUP_NAME, read_setup

from src.core.github_release_client import (
    DownloadCancelled,
    DEFAULT_REPOSITORY,
    GitHubReleaseClient,
    GitHubReleaseError,
    GitHubRateLimitError,
)
from src.models.app_update import (
    AppUpdateCheckResult,
    AppUpdateProgress,
    ReleaseAsset,
    UpdateCheckStatus,
    UpdateProgressStage,
)


PORTABLE_ZIP_NAME = "DUTPilot_portable.zip"
PORTABLE_ZIP_SHA256_NAME = PORTABLE_ZIP_NAME + ".sha256.txt"
LEGACY_PORTABLE_ZIP_NAME = "LineCheckAssistant_portable.zip"
LEGACY_PORTABLE_ZIP_SHA256_NAME = LEGACY_PORTABLE_ZIP_NAME + ".sha256.txt"
_BACKGROUND_TIMEOUT = (3, 5)
_VERSION_PATTERN = re.compile(r"^[vV]?([0-9]+)\.([0-9]+)\.([0-9]+)$")
_SHA256_PATTERN = re.compile(r"^[0-9a-fA-F]{64}$")


class AppUpdateError(RuntimeError):
    """可直接展示给操作员的更新业务错误。"""


class AppUpdateCancelled(AppUpdateError):
    pass


class UpdateCheckCache:
    """One repository per cache. Only verified, immutable results cross worker lifetimes."""
    def __init__(self):
        self.lock = threading.Lock()
        self.result = None
        self.checked_at = ""
        self.expires = 0.0
        self.limits = {}

    def request(self, channel, operation, log):
        limit = self.limits.get(channel)
        if limit and time.time() < limit.retry_at:
            log(f"[检查更新] 跳过 {channel}：{limit}")
            raise GitHubRateLimitError(str(limit), limit.retry_at)
        self.limits.pop(channel, None)
        try:
            return operation()
        except GitHubRateLimitError as error:
            if error.retry_at:
                self.limits[channel] = GitHubRateLimitError(str(error), error.retry_at)
            raise


class AppUpdateService:
    # Qt creates a service per task, while the AI service lives for the session.
    # Share only public version metadata and cooldowns, never their HTTP sessions.
    _public_cache = UpdateCheckCache()

    def __init__(self, client: GitHubReleaseClient | None = None, *, cache=None) -> None:
        self.client = client or GitHubReleaseClient()
        self.cache = cache or (self._public_cache if client is None else UpdateCheckCache())

    @staticmethod
    def parse_version(version: str) -> tuple[int, int, int]:
        match = _VERSION_PATTERN.fullmatch((version or "").strip())
        if not match:
            raise AppUpdateError(
                f"版本号“{version or '(空)'}”格式无效，应为 v主版本.次版本.修订号。"
            )
        return tuple(int(value) for value in match.groups())

    @staticmethod
    def _asset_from_payload(payload: dict, expected_name: str) -> ReleaseAsset | None:
        assets = payload.get("assets")
        if not isinstance(assets, list):
            raise AppUpdateError("GitHub 返回的附件列表格式不正确。")
        for raw_asset in assets:
            if not isinstance(raw_asset, dict) or raw_asset.get("name") != expected_name:
                continue
            url = str(raw_asset.get("browser_download_url") or "")
            parsed_url = urlsplit(url)
            if parsed_url.scheme.lower() != "https" or not parsed_url.hostname:
                raise AppUpdateError(f"发布资源 {expected_name} 不是安全的 HTTPS 地址。")
            try:
                size = max(0, int(raw_asset.get("size") or 0))
            except (TypeError, ValueError):
                size = 0
            return ReleaseAsset(expected_name, url, size)
        return None

    @staticmethod
    def _parse_sha256(text: str, package_name: str = PORTABLE_ZIP_NAME) -> str:
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            parts = line.split(maxsplit=1)
            if len(parts) != 2 or not _SHA256_PATTERN.fullmatch(parts[0]):
                continue
            filename = parts[1].lstrip("* ").strip()
            if filename == package_name:
                return parts[0].lower()
        raise AppUpdateError(
            f"{package_name}.sha256.txt 中缺少 {package_name} 的有效 SHA256。"
        )

    @staticmethod
    def _raise_if_cancelled(cancel_event: threading.Event | None) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise AppUpdateCancelled("操作已取消。")

    def check_for_update(
        self,
        current_version: str,
        cancel_event: threading.Event | None = None,
        *,
        log: Callable[[str], None] = lambda message: None,
        refresh: bool = False,
        manifest_only: bool = False,
        minimum_latest_version: str = "",
    ) -> AppUpdateCheckResult:
        """In manifest-only mode a cache miss may only request latest.json.

        A saved minimum guards against stale feeds after restarting the application.
        """
        self.parse_version(current_version)
        self._raise_if_cancelled(cancel_event)
        minimum = self.parse_version(minimum_latest_version) if minimum_latest_version else None
        # Existing API-only adapters do not provide a static feed.
        if not callable(getattr(type(self.client), "read_manifest", None)):
            if manifest_only:
                raise AppUpdateError("当前更新客户端不支持静态版本清单。")
            return self._check_api(current_version, cancel_event, log)
        cache = self.cache
        while not cache.lock.acquire(timeout=0.1):
            self._raise_if_cancelled(cancel_event)
        try:
            self._raise_if_cancelled(cancel_event)
            last = cache.result
            if (not refresh and last and last.current_version == current_version
                    and time.monotonic() < cache.expires
                    and (minimum is None or self.parse_version(last.latest_version) >= minimum)):
                log(f"[检查更新] 使用 {cache.checked_at} 的检查结果：{last.latest_version}。")
                return last
            cache.expires = 0
            result = self._resolve(current_version, cancel_event, log, refresh, manifest_only=manifest_only)
            self._raise_if_cancelled(cancel_event)
            if minimum is not None and self.parse_version(result.latest_version) < minimum:
                raise AppUpdateError("发布版本早于上次成功检查的版本，请稍后再试。")
            cache.result = result
            cache.checked_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            cache.expires = time.monotonic() + 60
            return result
        except AppUpdateCancelled:
            raise
        except AppUpdateError as error:
            if cache.result:
                raise AppUpdateError(f"{error} 上次成功检查于 {cache.checked_at}，当时版本为 "
                                     f"{cache.result.latest_version}，本次未确认。") from error
            raise
        finally:
            cache.lock.release()

    def _resolve(self, current_version, cancel_event, log, refresh, *, manifest_only=False):
        cache = self.cache
        tag = None
        try:
            if refresh and not manifest_only:
                tag = cache.request("Latest", lambda: self.client.latest_tag(log), log)
                self._raise_if_cancelled(cancel_event)
            # The versioned path avoids a stale latest.json after publication.
            def read():
                if manifest_only and isinstance(self.client, GitHubReleaseClient):
                    return self.client.read_manifest(None, cancel_event, log, timeout=_BACKGROUND_TIMEOUT)
                return self.client.read_manifest(tag, cancel_event, log)

            payload = cache.request("版本清单", read, log)
            self._raise_if_cancelled(cancel_event)
            if not tag and cache.result and (
                    self.parse_version(payload["tag_name"]) < self.parse_version(cache.result.latest_version)):
                if manifest_only:
                    raise AppUpdateError("静态版本清单早于上次成功检查的版本，请稍后再试。")
                log("[检查更新] 静态清单早于上次记录，重新核对正式版本。")
                return self._resolve(current_version, cancel_event, log, True)
            return self._check_payload(payload, current_version, cancel_event, log, manifest=True)
        except DownloadCancelled as exc:
            raise AppUpdateCancelled("检查已取消。") from exc
        except GitHubReleaseError as error:
            self._raise_if_cancelled(cancel_event)
            if manifest_only:
                raise AppUpdateError(str(error)) from error
            log(f"[检查更新] {error} 尝试备用 GitHub API。")
            try:
                return self._check_api(current_version, cancel_event, log, tag)
            except AppUpdateCancelled:
                raise
            except AppUpdateError as fallback:
                raise AppUpdateError(f"备用 API 失败：{fallback} 静态检查失败：{error}") from fallback

    def _check_api(self, current_version, cancel_event, log, tag=None):
        def fetch():
            repo = getattr(self.client, "repository", DEFAULT_REPOSITORY)
            log(f"[检查更新] GET https://api.github.com/repos/{repo}/releases/latest")
            return self.client.latest_release()

        try:
            payload = self.cache.request("GitHub API", fetch, log)
        except GitHubReleaseError as exc:
            self._raise_if_cancelled(cancel_event)
            raise AppUpdateError(str(exc)) from exc
        self._raise_if_cancelled(cancel_event)
        if tag and payload.get("tag_name") != tag:
            raise AppUpdateError("GitHub API 与 Latest 版本不一致，请稍后重新检查。")
        return self._check_payload(payload, current_version, cancel_event, log)

    def _check_payload(self, payload, current_version, cancel_event, log, *, manifest=False):
        current_key = self.parse_version(current_version)

        if payload.get("draft") or payload.get("prerelease"):
            raise AppUpdateError("GitHub Latest 指向草稿或预发布版本，未作为正式更新使用。")
        latest_version = str(payload.get("tag_name") or "").strip()
        latest_key = self.parse_version(latest_version)
        common = dict(
            current_version=current_version,
            latest_version=latest_version,
            published_at=str(payload.get("published_at") or ""),
            release_notes=str(payload.get("body") or "").strip(),
            release_url=str(payload.get("html_url") or ""),
        )
        if latest_key <= current_key:
            return AppUpdateCheckResult(status=UpdateCheckStatus.UP_TO_DATE, **common)

        for package_name in (SETUP_NAME, PORTABLE_ZIP_NAME, LEGACY_PORTABLE_ZIP_NAME):
            checksum_name = package_name + '.sha256.txt'
            package_asset = self._asset_from_payload(payload, package_name)
            checksum_asset = self._asset_from_payload(payload, checksum_name)
            if package_asset or checksum_asset:
                break
        missing = [
            name
            for name, asset in (
                (package_name, package_asset),
                (checksum_name, checksum_asset),
            )
            if asset is None
        ]
        if missing:
            raise AppUpdateError("最新版本发布不完整，缺少附件：" + "、".join(missing))
        if package_name == SETUP_NAME and not package_asset.size:
            raise AppUpdateError("安装包缺少有效的发布大小。")
        if manifest:
            return AppUpdateCheckResult(
                status=UpdateCheckStatus.UPDATE_AVAILABLE, package_asset=package_asset,
                expected_sha256=payload["assets"][0]["digest"].split(":")[1],
                checksum_asset=checksum_asset, **common,
            )
        self._raise_if_cancelled(cancel_event)
        try:
            log(f"[检查更新] GET {checksum_asset.download_url}；更新包：{package_name}")
            checksum_text = self.client.read_text_asset(checksum_asset.download_url, cancel_event)
        except DownloadCancelled as exc:
            raise AppUpdateCancelled("检查已取消。") from exc
        except GitHubReleaseError as exc:
            self._raise_if_cancelled(cancel_event)
            raise AppUpdateError(str(exc)) from exc
        self._raise_if_cancelled(cancel_event)
        expected_sha256 = self._parse_sha256(checksum_text, package_name)
        return AppUpdateCheckResult(
            status=UpdateCheckStatus.UPDATE_AVAILABLE,
            package_asset=package_asset,
            expected_sha256=expected_sha256,
            **common,
        )

    def download_update(
        self,
        update: AppUpdateCheckResult,
        destination: Path | str,
        cancel_event: threading.Event,
        progress: Callable[[AppUpdateProgress], None] | None = None,
        *,
        overwrite: bool = False,
        log: Callable[[str], None] = lambda message: None,
    ) -> Path:
        if not update.update_available or update.package_asset is None:
            raise AppUpdateError("当前检查结果没有可下载的更新包。")
        if not _SHA256_PATTERN.fullmatch(update.expected_sha256):
            raise AppUpdateError("更新包缺少有效的 SHA256，未开始下载。")

        final_path = Path(destination)
        setup = update.package_asset.name == SETUP_NAME
        suffix = '.exe' if setup else '.zip'
        if final_path.suffix.lower() != suffix:
            raise AppUpdateError(f"更新包必须保存为 {suffix} 文件。")
        if final_path.exists() and not overwrite:
            raise AppUpdateError(f"目标文件已存在：{final_path}")
        if not final_path.parent.is_dir():
            raise AppUpdateError(f"保存目录不存在：{final_path.parent}")
        part_path = final_path.with_name(
            f".{final_path.name}.{uuid.uuid4().hex}.part"
        )

        def report_download(completed: int, total: int) -> None:
            if progress is not None:
                progress(
                    AppUpdateProgress(
                        UpdateProgressStage.DOWNLOADING,
                        completed,
                        total or update.package_asset.size,
                    )
                )

        try:
            self._raise_if_cancelled(cancel_event)
            try:
                if update.checksum_asset:
                    checksum = update.checksum_asset
                    log(f"[检查更新] 复核清单 GET {checksum.download_url}")
                    body = self.client.read_text_asset(checksum.download_url, cancel_event)
                    self._raise_if_cancelled(cancel_event)
                    if self._parse_sha256(body, update.package_asset.name) != update.expected_sha256:
                        raise AppUpdateError("校验文件与清单 SHA256 不一致，未下载更新包。")
                log(f"[检查更新] GET {update.package_asset.download_url}；保存到 {final_path}")
                self.client.download_asset(
                    update.package_asset.download_url,
                    part_path,
                    cancel_event,
                    report_download,
                )
            except DownloadCancelled as exc:
                raise AppUpdateCancelled("下载已取消。") from exc
            except GitHubReleaseError as exc:
                self._raise_if_cancelled(cancel_event)
                raise AppUpdateError(str(exc)) from exc
            except OSError as exc:
                raise AppUpdateError(f"无法写入更新包：{exc}") from exc

            self._raise_if_cancelled(cancel_event)
            total_size = part_path.stat().st_size
            if update.package_asset.size and total_size != update.package_asset.size:
                raise AppUpdateError("更新包大小与发布信息不一致，请重新检查更新后下载。")
            digest = hashlib.sha256()
            verified = 0
            log(f"[检查更新] 下载完成，开始 SHA256 校验：{total_size} 字节。")
            if progress is not None:
                progress(AppUpdateProgress(UpdateProgressStage.VERIFYING, 0, total_size))
            with part_path.open("rb") as source:
                while True:
                    self._raise_if_cancelled(cancel_event)
                    chunk = source.read(1024 * 1024)
                    if not chunk:
                        break
                    digest.update(chunk)
                    verified += len(chunk)
                    if progress is not None:
                        progress(
                            AppUpdateProgress(
                                UpdateProgressStage.VERIFYING,
                                verified,
                                total_size,
                            )
                        )
            if digest.hexdigest().lower() != update.expected_sha256.lower():
                raise AppUpdateError("更新包 SHA256 校验失败，未生成最终文件。")
            if setup:
                try:
                    read_setup(part_path, update.latest_version.lstrip('vV'), update.expected_sha256,
                               check=lambda: self._raise_if_cancelled(cancel_event))
                except ValueError as error:
                    raise AppUpdateError(str(error)) from error
            elif not zipfile.is_zipfile(part_path):
                raise AppUpdateError("更新包不是有效的 ZIP 文件，未生成最终 ZIP。")
            self._raise_if_cancelled(cancel_event)
            if final_path.exists() and not overwrite:
                raise AppUpdateError(f"目标文件已存在：{final_path}")
            try:
                # Windows rename 对已存在目标报错，避免检查后出现文件的竞争覆盖。
                if overwrite:
                    os.replace(part_path, final_path)
                else:
                    os.rename(part_path, final_path)
            except OSError as exc:
                raise AppUpdateError(f"无法保存已校验的更新包：{exc}") from exc
            return final_path
        except OSError as exc:
            raise AppUpdateError(f"更新包文件读写失败：{exc}") from exc
        finally:
            try:
                part_path.unlink(missing_ok=True)
            except OSError as exc:
                raise AppUpdateError(f"无法清理本次临时文件 {part_path}：{exc}") from exc

    def close(self) -> None:
        self.client.close()


__all__ = [
    "AppUpdateCancelled",
    "AppUpdateError",
    "AppUpdateService",
    "PORTABLE_ZIP_NAME",
    "PORTABLE_ZIP_SHA256_NAME",
]
