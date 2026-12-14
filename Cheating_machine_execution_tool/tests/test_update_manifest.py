"""Offline feed, fallback and Git publication regressions."""
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import requests

from scripts.publish_update_manifest import publish
from src.core.github_release_client import GitHubReleaseClient, GitHubReleaseError
from src.core.setup_package import SETUP_NAME
from src.services.app_update_service import AppUpdateService, AppUpdateError, AppUpdateCancelled, UpdateCheckCache
from src.utils.update_manifest import MAX_MANIFEST_BYTES, REPOSITORY, manifest_bytes
from test_app_update import response

BASE = f"https://github.com/{REPOSITORY}/releases"
RAW = f"https://raw.githubusercontent.com/{REPOSITORY}/updates"
API = f"https://api.github.com/repos/{REPOSITORY}/releases/latest"


def published(tag="v1.4.0", data=b"test setup"):
    assets = []
    checksum = f"{hashlib.sha256(data).hexdigest()} *{SETUP_NAME}\n".encode()
    for name, body in ((SETUP_NAME, data), (SETUP_NAME + ".sha256.txt", checksum)):
        assets.append(dict(name=name, size=len(body), browser_download_url=f"{BASE}/download/{tag}/{name}",
                           state="uploaded", digest="sha256:" + hashlib.sha256(body).hexdigest()))
    return dict(tag_name=tag, html_url=f"{BASE}/tag/{tag}", id=123, assets=assets, draft=False,
                prerelease=False, body="## 更新说明\n\n新的测试版本", published_at="2026-12-14T02:00:00Z")


def feed(tag="v1.4.0"):
    return response(chunks=[manifest_bytes(published(tag))])


def redirect(tag="v1.4.0"):
    return response(302, headers={"Location": BASE + "/tag/" + tag})


class UpdateFeedTests(unittest.TestCase):
    def setUp(self):
        self.session = Mock()
        self.client = GitHubReleaseClient(session=self.session)
        self.cache = UpdateCheckCache()
        self.service = AppUpdateService(self.client, cache=self.cache)

    def urls(self):
        return [call.args[0] for call in self.session.get.call_args_list]

    def test_normal_check_and_shared_cache_and_refresh(self):
        self.session.get.side_effect = [feed(), redirect("v1.4.1"), feed("v1.4.1")]
        other = AppUpdateService(GitHubReleaseClient(session=self.session), cache=self.cache)
        info = self.service.check_for_update("1.4.0")
        self.assertFalse(info.update_available)
        self.assertIs(other.check_for_update("1.4.0"), info)
        newer = other.check_for_update("1.4.0", refresh=True)
        self.assertTrue(newer.update_available)
        self.assertEqual(newer.release_notes, published()["body"])
        self.assertEqual(self.urls(), [RAW + "/latest.json", BASE + "/latest", RAW + "/versions/v1.4.1.json"])
        for call in self.session.get.call_args_list:
            self.assertTrue(call.kwargs["verify"])
            self.assertFalse(call.kwargs["allow_redirects"])
            self.assertNotIn("Authorization", call.kwargs["headers"])

    def test_expired_static_cache_cannot_regress_after_manual_refresh(self):
        self.session.get.side_effect = [feed(), feed("v1.3.4"), redirect(), feed()]
        with patch("src.services.app_update_service.time.monotonic", side_effect=[1, 60, 61, 62]):
            result = self.service.check_for_update("1.3.4")
            self.assertIs(result, self.service.check_for_update("1.3.4"))
            self.assertEqual(result, self.service.check_for_update("1.3.4"))
        self.assertEqual(self.urls().count(RAW + "/latest.json"), 2)
        self.assertNotIn(API, self.urls())

    def test_two_clients_get_independent_version_comparisons(self):
        self.session.get.side_effect = [feed(), feed()]
        self.assertTrue(self.service.check_for_update("1.3.4").update_available)
        self.assertFalse(self.service.check_for_update("1.4.0").update_available)
        self.assertNotIn(API, self.urls())

    def test_static_unavailable_uses_one_api_request(self):
        for first in (response(404), requests.Timeout(), response(chunks=[b"not json"])):
            self.session.reset_mock()
            self.session.get.side_effect = [first, response(payload=published())]
            self.cache.expires = 0
            self.assertFalse(self.service.check_for_update("1.4.0").update_available)
            self.assertEqual(self.urls(), [RAW + "/latest.json", API])

    def test_limit_keeps_history_and_blocks_only_api_until_reset(self):
        for code, headers in ((403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1120"}),
                              (429, {"Retry-After": "120"})):
            self.setUp()
            self.session.get.side_effect = [feed(), redirect(), response(404), response(code, headers=headers),
                                            response(404), response(404), response(payload=published())]
            with patch("time.time", return_value=1000):
                self.service.check_for_update("1.4.0")
                with self.assertRaisesRegex(AppUpdateError, "本机时间.*上次成功检查.*v1.4.0"):
                    self.service.check_for_update("1.4.0", refresh=True)
            with patch("time.time", return_value=1119), self.assertRaisesRegex(AppUpdateError, "上限"):
                self.service.check_for_update("1.4.0")
            self.assertEqual(self.urls().count(API), 1)
            with patch("time.time", return_value=1121):
                self.assertFalse(self.service.check_for_update("1.4.0").update_available)
            self.assertEqual(self.urls().count(API), 2)

    def test_refresh_never_uses_mismatched_release(self):
        self.session.get.side_effect = [redirect(), feed("v1.3.4"), response(payload=published("v1.3.4"))]
        with self.assertRaisesRegex(AppUpdateError, "不一致"):
            self.service.check_for_update("1.3.4", refresh=True)
        self.assertIsNone(self.cache.result)

    def test_secondary_limit_without_headers_backs_off_but_accepts_new_static_data(self):
        limit = response(403)
        limit.text = "You have exceeded a secondary rate limit"
        self.session.get.side_effect = [response(404), limit, response(404), feed()]
        for _ in range(2):
            with self.assertRaisesRegex(AppUpdateError, "上限"):
                self.service.check_for_update("1.3.4")
        self.assertTrue(self.service.check_for_update("1.3.4").update_available)
        self.assertEqual(self.urls().count(API), 1)

    def test_bad_redirect_and_oversize_are_closed(self):
        for location in ("http://github.com/foo", BASE + "/tag/../main", BASE.replace(REPOSITORY, "other/repo") + "/tag/v1.4.0"):
            item = response(302, headers={"Location": location})
            self.session.get.return_value = item
            with self.assertRaises(GitHubReleaseError):
                self.client.latest_tag(Mock())
            item.close.assert_called_once()
        huge = response(chunks=[b"x" * (MAX_MANIFEST_BYTES + 1)])
        self.session.get.return_value = huge
        with self.assertRaisesRegex(GitHubReleaseError, "过大"):
            self.client.read_manifest(None, None, Mock())
        huge.close.assert_called_once()

    def test_cancel_during_read_skips_fallback(self):
        event = threading.Event()
        def cancel(*args, **kwargs):
            event.set()
            return feed()
        self.session.get.side_effect = cancel
        with self.assertRaises(AppUpdateCancelled):
            self.service.check_for_update("1.3.4", event)
        self.assertEqual(self.urls(), [RAW + "/latest.json"])

    def test_checksum_rechecked_before_downloading_and_preserves_destination(self):
        self.session.get.side_effect = [feed(), response(chunks=[b"0" * 64 + b" *DUTPilot_Setup.exe"])]
        update = self.service.check_for_update("1.3.4")
        with tempfile.TemporaryDirectory() as folder:
            dest = Path(folder) / SETUP_NAME
            dest.write_bytes(b"original")
            with self.assertRaisesRegex(AppUpdateError, "不一致"):
                self.service.download_update(update, dest, threading.Event(), overwrite=True)
            self.assertEqual(dest.read_bytes(), b"original")
            self.assertEqual(list(dest.parent.iterdir()), [dest])
        self.assertEqual(self.urls(), [RAW + "/latest.json", update.package_asset.download_url + ".sha256.txt"])


class PublishManifestTests(unittest.TestCase):
    def test_only_complete_official_assets_are_allowed(self):
        good = published()
        for key, value in (("draft", True), ("prerelease", True), ("tag_name", "../main"),
                           ("assets", good["assets"][:1]), ("assets", good["assets"] * 2)):
            with self.assertRaises(ValueError):
                manifest_bytes(dict(good, **{key: value}))
        for key, value in (("size", 0), ("size", True), ("state", "open"), ("digest", ""),
                           ("browser_download_url", "https://other.invalid/setup.exe")):
            release = deepcopy(good)
            release["assets"][0][key] = value
            with self.assertRaises(ValueError):
                manifest_bytes(release)

    def test_orphan_branch_update_and_failed_event_preserve_history(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ):
            for key in list(os.environ):
                if key.startswith("GIT_"):
                    del os.environ[key]
            os.environ["GIT_ALLOW_PROTOCOL"] = "file"
            repo = Path(root) / "local"
            remote = Path(root) / "remote.git"
            subprocess.check_call(["git", "init", "-q", "--bare", str(remote)])
            subprocess.check_call(["git", "init", "-q", str(repo)])
            def git(*args):
                return subprocess.check_output(["git", "-C", str(repo), *args])
            git("remote", "add", "origin", str(remote))
            first = published()
            second = published("v1.4.1")
            publish(lambda: first, expected_id=123, cwd=repo)
            publish(lambda: first, cwd=repo)
            publish(lambda: second, cwd=repo)
            with self.assertRaises(ValueError):
                publish(lambda: first, expected_id=321, cwd=repo)
            with self.assertRaises(ValueError):
                publish(Mock(side_effect=[first, second]), cwd=repo)
            git("fetch", "-q", "origin", "updates")
            self.assertEqual(git("rev-list", "--count", "FETCH_HEAD").strip(), b"2")
            self.assertEqual(git("show", "FETCH_HEAD:latest.json"), manifest_bytes(second))
            self.assertEqual(git("show", "FETCH_HEAD:versions/v1.4.0.json"), manifest_bytes(first))
            self.assertEqual(git("show", "FETCH_HEAD:versions/v1.4.1.json"), manifest_bytes(second))
            self.assertEqual(git("status", "--porcelain"), b"")
