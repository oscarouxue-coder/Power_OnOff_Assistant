"""Publish only Latest metadata, without downloading release assets or touching the checkout."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.utils.update_manifest import REPOSITORY, manifest_bytes, release_manifest

REF = "refs/heads/updates"


def latest():
    raw = subprocess.check_output(["gh", "api", f"repos/{REPOSITORY}/releases/latest"])
    payload = json.loads(raw)
    return dict(release_manifest(payload), id=payload["id"])


def publish(read_latest=latest, expected_id=None, *, cwd=None):
    # Use the current Latest even for delayed events. Never let an older event
    # authorize cleanup for a different release.
    release = read_latest()
    if expected_id is not None and release.get("id") != expected_id:
        raise ValueError("触发版本不是当前 Latest，停止更新清单")
    data = manifest_bytes(release)
    tag = release["tag_name"]
    paths = ("latest.json", f"versions/{tag}.json")
    with tempfile.TemporaryDirectory() as scratch:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(scratch) / "index"))

        def git(*args, content=None):
            return subprocess.check_output(["git", *args], input=content, env=env, cwd=cwd)

        def head():
            line = git("ls-remote", "--heads", "origin", REF).split()
            return line[0].decode() if line else None

        parent = head()
        if parent:
            git("fetch", "--no-tags", "origin", REF)
            git("read-tree", parent)
        else:
            git("read-tree", "--empty")
        blob = git("hash-object", "-w", "--stdin", content=data).strip().decode()
        for path in paths:
            git("update-index", "--add", "--cacheinfo", "100644", blob, path)
        tree = git("write-tree").strip().decode()
        commit = parent
        if not parent or git("rev-parse", parent + "^{tree}").strip().decode() != tree:
            parents = ["-p", parent] if parent else []
            commit = git("-c", "user.name=github-actions[bot]", "-c",
                         "user.email=41898282+github-actions[bot]@users.noreply.github.com",
                         "commit-tree", tree, *parents, "-m", f"Publish DUTPilot {tag} metadata").strip().decode()
            if read_latest() != release:
                raise ValueError("Latest 已变化，停止发布旧清单")
            git("push", "origin", f"{commit}:{REF}")
        if (head() != commit or any(git("show", f"{commit}:{path}") != data for path in paths)
                or read_latest() != release):
            raise ValueError("清单复核未通过，保留旧 Release")
        print(f"UPDATE_MANIFEST_VERIFIED {tag} {commit}")


if __name__ == "__main__":
    if os.environ.get("GITHUB_REPOSITORY") != REPOSITORY:
        raise SystemExit("仅允许在 DUTPilot 正式仓库运行")
    event_id = None
    if os.environ["GITHUB_EVENT_NAME"] == "release":
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes())
        event_id = event["release"]["id"]
    publish(expected_id=event_id)
