"""Git API 发布完整批次；媒体与目录仅一次更新分支，冲突时重新合并。"""
import base64
import hashlib
import json
from datetime import datetime, timezone
from urllib.parse import quote

from video.api import HTTPFailure
from video.publish import GitHub as VideoGitHub, HeadConflict, json_bytes

from . import catalog


class GitHub(VideoGitHub):
    def snapshot(self, task):
        head = self.request("/git/ref/heads/" + quote(self.branch, safe=""))["object"]["sha"]
        commit = self.request("/git/commits/" + head)
        tree = self.request("/git/trees/" + commit["tree"]["sha"] + "?recursive=1")
        if tree.get("truncated"):
            raise ValueError("GitHub tree is truncated; refusing an incomplete image catalog")
        self.blobs = {entry["path"]: entry["sha"] for entry in tree["tree"] if entry["type"] == "blob"}
        required = {"stats.json", "timestamps-backup-all.txt"}
        required.update(f"metadata/{file['series']}.json" for file in task["files"])
        required.update(f"data/{file['series']}.json" for file in task["files"])
        if not required.issubset(self.blobs):
            raise ValueError("Required historical image JSON or timestamps are missing")
        files = {}
        for path in sorted(required | catalog.data_paths(task)):
            if path not in self.blobs:
                continue
            blob = self.request("/git/blobs/" + self.blobs[path])
            if blob.get("encoding") != "base64":
                raise ValueError("Unexpected GitHub blob encoding")
            raw = base64.b64decode(blob["content"]).decode()
            files[path] = raw if path.endswith(".txt") else json.loads(raw)
        return head, files

    def blob(self, data):
        expected = hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()
        result = self.request("/git/blobs", "POST", {"content": base64.b64encode(data).decode(), "encoding": "base64"})
        if result["sha"] != expected:
            raise ValueError("GitHub blob hash differs from uploaded bytes")
        return expected

    def contains_batch(self, previous, task):
        records = [previous[f"metadata/{file['series']}.json"]["images"].get(catalog.final_keys(task, file)["original"]) for file in task["files"]]
        if not any(record is not None for record in records):
            return False
        if any(record is None or record.get("batchId") != task["id"] for record in records):
            raise ValueError("Committed image batch is incomplete or changed; refusing to rewrite its frozen commit")
        dates = {record.get("createdAt") for record in records}
        if len(dates) != 1 or not next(iter(dates)):
            raise ValueError("Committed image batch has inconsistent publication times")
        published_at = next(iter(dates))
        if task.get("metadataCommitSha") and task.get("publishedAt") != published_at:
            raise ValueError("Committed image publication time differs from its frozen checkpoint")
        # Git 分支更新成功但进度回调丢失时，以完整冻结元数据恢复首次发布时间。
        task["publishedAt"] = published_at
        expected = catalog.build_catalog(previous, task)
        for file in task["files"]:
            key = catalog.final_keys(task, file)["original"]
            actual = previous[f"metadata/{file['series']}.json"]["images"].get(key)
            if actual is None or actual.get("batchId") != task["id"]:
                return False
            objects = actual.get("gitBlobs", {})
            if set(objects) != set(catalog.final_keys(task, file).values()) or any(self.blobs.get(path) != sha for path, sha in objects.items()):
                return False
        # 两个生成器的同时间文件名排序不同；校验现有目录内容，不重新决定缩略图或 latest 的平局顺序。
        for series in {file["series"] for file in task["files"]}:
            items = catalog.decode(previous[f"data/{series}.json"])
            by_path = {item["path"]: item for item in items}
            groups = {}
            for item in items:
                groups.setdefault(item["category"], []).append(item)
            if previous[f"data/{series}.json"].get("total") != len(items):
                return False
            index = previous.get(f"data/{series}/index.json")
            latest = previous.get(f"data/{series}/latest.json")
            if not index or not latest:
                return False
            categories, recent = catalog.decode(index), catalog.decode(latest)
            if index.get("total") != len(items) or index.get("categoryCount") != len(groups) or len(categories) != len(groups) or {item["name"] for item in categories} != set(groups):
                return False
            for category in categories:
                name, entries = category["name"], groups[category["name"]]
                category_path = f"data/{series}/{name}.json"
                if category.get("file") != name + ".json" or category.get("count") != len(entries) or category_path not in self.blobs:
                    return False
                if category.get("thumbnail") not in {item.get("thumbnailPath") or item["path"] for item in entries}:
                    return False
                if category_path in previous:
                    actual = catalog.decode(previous[category_path])
                    if previous[category_path].get("total") != len(entries) or len(actual) != len(entries) or {item["path"]: item for item in actual} != {item["path"]: item for item in entries}:
                        return False
            if latest.get("total") != min(40, len(items)) or len(recent) != latest["total"] or len({item["path"] for item in recent}) != len(recent):
                return False
            if any(by_path.get(item["path"]) != item for item in recent):
                return False
            if sorted(map(catalog.created_timestamp, recent), reverse=True) != sorted(map(catalog.created_timestamp, items), reverse=True)[:40]:
                return False
        if previous["timestamps-backup-all.txt"] != expected["timestamps-backup-all.txt"]:
            return False
        for series in {file["series"] for file in task["files"]}:
            if previous["stats.json"].get("total", {}).get(series) != expected["stats.json"]["total"][series]:
                return False
        return any(item.get("batchId") == task["id"] and item.get("tag") == catalog.release_tag(task) for item in previous["stats.json"].get("releases", []))

    def commit(self, head, files, objects, message):
        parent = self.request("/git/commits/" + head)
        entries = [{"path": path, "mode": "100644", "type": "blob", "sha": sha} for path, sha in objects.items()]
        for path, value in files.items():
            data = value.encode() if isinstance(value, str) else json_bytes(value)
            entries.append({"path": path, "mode": "100644", "type": "blob", "sha": self.blob(data)})
        tree = self.request("/git/trees", "POST", {"base_tree": parent["tree"]["sha"], "tree": entries})
        commit = self.request("/git/commits", "POST", {"message": message, "tree": tree["sha"], "parents": [head]})
        try:
            self.request("/git/refs/heads/" + quote(self.branch, safe=""), "PATCH", {"sha": commit["sha"], "force": False})
        except HTTPFailure as error:
            if error.status in (409, 422):
                raise HeadConflict("GitHub HEAD changed during image publication") from None
            raise
        self.blobs.update({entry["path"]: entry["sha"] for entry in entries})
        return commit["sha"]

    def ensure_release(self, task, sha):
        tag = catalog.release_tag(task)
        path = "/git/ref/tags/" + quote(tag, safe="")
        try:
            reference = self.request(path)
        except HTTPFailure as error:
            if error.status != 404:
                raise
            try:
                self.request("/git/refs", "POST", {"ref": "refs/tags/" + tag, "sha": sha})
            except HTTPFailure as conflict:
                if conflict.status != 422:
                    raise
            reference = self.request(path)
        # 成功 tag 不移动；允许 HEAD 后续前进时重试本批部署。
        target = reference["object"]["sha"]
        if reference["object"].get("type") != "commit" or not self.contains_ref(target, sha):
            raise ValueError("Scheduled image tag conflicts with publication commit")
        tagged_commit = self.request("/git/commits/" + target)
        tagged_tree = self.request("/git/trees/" + tagged_commit["tree"]["sha"] + "?recursive=1")
        tagged_blobs = {item["path"]: item["sha"] for item in tagged_tree["tree"] if item["type"] == "blob"}
        paths = [key for file in task["files"] for key in catalog.final_keys(task, file).values()]
        if tagged_tree.get("truncated") or any(path not in tagged_blobs or tagged_blobs[path] != self.blobs.get(path) for path in paths):
            raise ValueError("Scheduled image tag does not contain the frozen batch assets")
        try:
            self.request("/releases/tags/" + quote(tag, safe=""))
        except HTTPFailure as error:
            if error.status != 404:
                raise
            self.request("/releases", "POST", {"tag_name": tag, "name": tag, "body": f"预约图片批次 {task['id']}，共 {len(task['files'])} 张。", "make_latest": "false"})


def commit_batch(github, task, objects, attempts=5):
    for _ in range(attempts):
        head, previous = github.snapshot(task)
        if github.contains_batch(previous, task):
            return task.get("metadataCommitSha") or head, {path: previous[path] for path in catalog.data_paths(task)}
        if task.get("metadataCommitSha"):
            raise ValueError("Committed image batch is incomplete or changed; refusing to rewrite its frozen commit")
        # 直到媒体验收完成、即将提交 JSON 才确定时间；HEAD 冲突且尚未发布则重新取时。
        task["publishedAt"] = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        files = catalog.build_catalog(previous, task)
        for file in task["files"]:
            keys = catalog.final_keys(task, file)
            files[f"metadata/{file['series']}.json"]["images"][keys["original"]]["gitBlobs"] = {path: objects[path] for path in keys.values()}
        try:
            sha = github.commit(head, files, objects, "feat(image): publish scheduled batch " + task["id"])
            return sha, files
        except HeadConflict:
            continue
    raise HeadConflict("GitHub HEAD kept changing; image batch was not published")
