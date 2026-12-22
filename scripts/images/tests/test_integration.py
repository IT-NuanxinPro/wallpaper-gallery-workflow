import base64
import copy
import hashlib
import io
import json
import re
import subprocess
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlsplit

from PIL import Image

from images import catalog, publish, runner
from video.api import HTTPFailure
from video.publish import deploy_and_wait, json_bytes
from test_images import batch, history, image_file


def blob_sha(data):
    return hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()


class GitMemory(publish.GitHub):
    """只替代远端 HTTP，执行实际 snapshot/blob/commit/retry 代码。"""
    def __init__(self):
        super().__init__("org/data", "fake-token")
        self.storage, self.trees, self.commits, self.tags, self.releases = {}, {}, {}, {}, {}
        self.read_paths, self.commit_count, self.conflict_once = [], 0, False
        self.request_calls, self.latest_tag, self.next_release_id = [], None, 1
        files = history()
        files["stats.json"]["total"].update(mobile=0, avatar=0)
        self.install(files)

    def install(self, files):
        tree = {}
        for path, value in files.items():
            data = value if isinstance(value, bytes) else value.encode() if isinstance(value, str) else json_bytes(value)
            sha = blob_sha(data)
            self.storage[sha] = data
            tree[path] = sha
        tree_sha = hashlib.sha1(json_bytes(tree)).hexdigest()
        self.trees[tree_sha] = tree
        head = hashlib.sha1((tree_sha + str(len(self.commits))).encode()).hexdigest()
        self.commits[head] = {"tree": {"sha": tree_sha}, "parents": [self.head] if hasattr(self, "head") else []}
        self.head = head

    def request(self, path, method="GET", body=None):
        self.request_calls.append((path, method, copy.deepcopy(body)))
        if path.startswith("/tags?"):
            query = parse_qs(urlsplit(path).query)
            page, per_page = int(query.get("page", [1])[0]), int(query.get("per_page", [30])[0])
            names = sorted(self.tags, reverse=True)
            return [{"name": tag, "commit": {"sha": self.tags[tag]}} for tag in names[(page - 1) * per_page:page * per_page]]
        if path.startswith("/contents/stats.json?"):
            ref = parse_qs(urlsplit(path).query)["ref"][0]
            sha = self.head if ref == "main" else self.tags.get(ref, ref)
            if sha not in self.commits:
                raise HTTPFailure(404)
            blob = self.trees[self.commits[sha]["tree"]["sha"]].get("stats.json")
            if blob is None:
                raise HTTPFailure(404)
            return {"encoding": "base64", "content": base64.b64encode(self.storage[blob]).decode(), "sha": blob}
        if path == "/git/ref/heads/main":
            return {"object": {"sha": self.head}}
        if path.startswith("/git/commits/"):
            return self.commits[path.rsplit("/", 1)[-1]]
        if path.startswith("/git/trees/"):
            tree = self.trees[path.rsplit("/", 1)[-1].split("?")[0]]
            return {"tree": [{"type": "blob", "path": key, "sha": sha} for key, sha in tree.items()]}
        if path.startswith("/git/blobs/"):
            sha = path.rsplit("/", 1)[-1]
            self.read_paths.extend(key for key, value in self.trees[self.commits[self.head]["tree"]["sha"]].items() if value == sha)
            return {"encoding": "base64", "content": base64.b64encode(self.storage[sha]).decode()}
        if path == "/git/blobs" and method == "POST":
            data = base64.b64decode(body["content"])
            sha = blob_sha(data)
            self.storage[sha] = data
            return {"sha": sha}
        if path == "/git/trees" and method == "POST":
            tree = {**self.trees[body["base_tree"]], **{entry["path"]: entry["sha"] for entry in body["tree"]}}
            sha = hashlib.sha1(json_bytes(tree)).hexdigest()
            self.trees[sha] = tree
            return {"sha": sha}
        if path == "/git/commits" and method == "POST":
            sha = hashlib.sha1(json_bytes(body)).hexdigest()
            self.commits[sha] = {**body, "tree": {"sha": body["tree"]}}
            return {"sha": sha}
        if path == "/git/refs/heads/main" and method == "PATCH":
            if self.conflict_once:
                self.conflict_once = False
                files = self.files()
                files["stats.json"]["concurrentPublisher"] = "preserve-me"
                self.install(files)
            if self.commits[body["sha"]]["parents"] != [self.head]:
                raise HTTPFailure(422)
            self.head = body["sha"]
            self.commit_count += 1
            return {}
        if path.startswith("/compare/"):
            minimum, actual = path.removeprefix("/compare/").split("...")
            if minimum == actual:
                return {"status": "identical"}
            cursor = actual
            while cursor != minimum and self.commits[cursor]["parents"]:
                cursor = self.commits[cursor]["parents"][0]
            return {"status": "ahead" if cursor == minimum else "diverged"}
        if path.startswith("/git/ref/tags/"):
            tag = unquote(path.removeprefix("/git/ref/tags/"))
            if tag not in self.tags:
                raise HTTPFailure(404)
            return {"object": {"sha": self.tags[tag], "type": "commit"}}
        if path == "/git/refs" and method == "POST":
            tag = body["ref"].removeprefix("refs/tags/")
            if tag in self.tags:
                raise HTTPFailure(422)
            self.tags[tag] = body["sha"]
            return {}
        if path == "/releases/latest":
            if self.latest_tag is None:
                raise HTTPFailure(404)
            return copy.deepcopy(self.releases[self.latest_tag])
        if path.startswith("/releases/tags/"):
            tag = unquote(path.removeprefix("/releases/tags/"))
            if tag not in self.releases:
                raise HTTPFailure(404)
            return self.releases[tag]
        if path == "/releases" and method == "POST":
            if body["tag_name"] in self.releases:
                raise HTTPFailure(422)
            release = {**body, "id": self.next_release_id}
            self.next_release_id += 1
            self.releases[body["tag_name"]] = release
            self.update_latest(body["tag_name"], body.get("make_latest", "legacy"))
            return copy.deepcopy(release)
        if path.startswith("/releases/") and method == "PATCH":
            identifier = int(path.rsplit("/", 1)[-1])
            old_tag = next((tag for tag, release in self.releases.items() if release["id"] == identifier), None)
            if old_tag is None:
                raise HTTPFailure(404)
            release = {**self.releases.pop(old_tag), **body}
            self.releases[release["tag_name"]] = release
            if self.latest_tag == old_tag:
                self.latest_tag = release["tag_name"]
            self.update_latest(release["tag_name"], body.get("make_latest"))
            return copy.deepcopy(release)
        raise AssertionError((path, method))

    def update_latest(self, tag, mode):
        if mode == "true":
            self.latest_tag = tag
        elif mode == "legacy":
            current = tuple(map(int, self.latest_tag[1:].split("."))) if self.latest_tag and re.fullmatch(r"v\d+\.\d+\.\d+", self.latest_tag) else (0, 0, 0)
            candidate = tuple(map(int, tag[1:].split("."))) if re.fullmatch(r"v\d+\.\d+\.\d+", tag) else (0, 0, 0)
            if self.latest_tag is None or candidate > current:
                self.latest_tag = tag

    def files(self, ref=None):
        files = {}
        for path, sha in self.trees[self.commits[ref or self.head]["tree"]["sha"]].items():
            raw = self.storage[sha]
            files[path] = json.loads(raw) if path.endswith(".json") else raw.decode() if path.endswith(".txt") else raw
        return files


class BatchIntegration(unittest.TestCase):
    def setUp(self):
        clock_patch = patch("images.publish.datetime")
        self.clock = clock_patch.start()
        self.clock.now.return_value = datetime(2026, 12, 12, 1, tzinfo=timezone.utc)
        self.addCleanup(clock_patch.stop)
        self.objects, self.gets, self.callbacks = {}, [], []
        image = io.BytesIO()
        Image.new("RGB", (600, 400), "navy").save(image, "JPEG")
        self.objects["source"] = image.getvalue()
        self.task = batch()
        self.task["files"][0].update(size=len(image.getvalue()), sha256=hashlib.sha256(image.getvalue()).hexdigest())
        self.phase = "prepare"
        case = self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args): pass
            def do_GET(self):
                case.gets.append(self.path)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(case.objects[self.path.lstrip("/")])
            def do_PUT(self):
                case.objects[self.path.lstrip("/")] = self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.end_headers()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = "http://127.0.0.1:" + str(self.server.server_port)
        self.git = GitMemory()

    def post(self, path, body):
        action = path.rsplit("/", 1)[-1]
        self.callbacks.append((action, body))
        if action == "claim":
            return {"task": copy.deepcopy(self.task), "leaseToken": "lease", "phase": self.phase}
        if action == "objects":
            return {"files": [{**self.task["files"][0], "sourceUrl": self.base + "/source", "thumbnailUploadUrl": self.base + "/thumbnail", "previewUploadUrl": self.base + "/preview", "thumbnailUrl": self.base + "/thumbnail", "previewUrl": self.base + "/preview"}]}
        if action == "prepared":
            self.task["result"] = body["result"]
        if action == "progress":
            self.task.update({key: value for key, value in body.items() if key != "leaseToken"})
        if action == "mirrors":
            key = body["objects"][0]["key"]
            return {"objects": [{"key": key, "url": self.base + "/mirror/" + quote_path(key)}]}
        return {}

    def prepare(self):
        self.assertEqual(runner.run_one(self, self.git, object(), "deploy.yml", "main", "1"), 1)
        self.phase = "publish"

    def test_prepare_is_private_and_publish_is_atomic_despite_head_conflict(self):
        before = self.git.files()
        self.prepare()
        self.assertEqual(self.git.files(), before)
        self.assertIn("thumbnail", self.objects)
        self.git.conflict_once = True
        with patch("images.runner.deploy_and_wait", return_value={"dataSha": "deployed", "pagesDeploymentId": "pages"}), patch.object(self.git, "contains_ref", return_value=True):
            runner.run_one(self, self.git, object(), "deploy.yml", "main", "2")
        files = self.git.files()
        self.assertEqual(self.git.commit_count, 2)
        self.assertEqual(files["stats.json"]["concurrentPublisher"], "preserve-me")
        self.assertEqual(files["metadata-pending/future.json"], before["metadata-pending/future.json"])
        self.assertEqual(files["data/video.json"], before["data/video.json"])
        self.assertNotIn("metadata-pending/future.json", self.git.read_paths)
        keys = catalog.final_keys(self.task, self.task["files"][0])
        self.assertEqual(files[keys["original"]], self.objects["source"])
        self.assertEqual(files[keys["thumbnail"]], self.objects["thumbnail"])
        self.assertEqual(catalog.decode(files["data/desktop.json"])[0]["createdAt"], "2026-12-12T01:00:00.000Z")
        self.assertEqual(set(key for key in self.objects if key.startswith("mirror/")), {"mirror/" + quote_path(key) for key in catalog.data_paths(self.task)})
        record = files["stats.json"]["releases"][0]
        self.assertRegex(record["tag"], r"^v\d+\.\d+\.\d+$")
        self.assertEqual(record["resourceTag"], catalog.release_tag(self.task))
        self.assertEqual(self.git.releases[record["tag"]]["make_latest"], "legacy")

    def test_committed_deployment_failure_retries_without_media_or_second_commit(self):
        self.prepare()
        with patch("images.runner.deploy_and_wait", side_effect=RuntimeError("deployment failed")):
            with self.assertRaisesRegex(RuntimeError, "deployment failed"):
                runner.run_one(self, self.git, object(), "deploy.yml", "main", "2")
        frozen = copy.deepcopy(self.git.files())
        downloads = len(self.gets)
        with patch("images.runner.deploy_and_wait", return_value={"dataSha": self.git.head, "pagesDeploymentId": "pages"}):
            runner.run_one(self, self.git, object(), "deploy.yml", "main", "3")
        self.assertEqual(self.git.commit_count, 2)
        self.assertEqual(len(self.gets), downloads)
        self.assertEqual(self.git.files(), frozen)
        self.assertEqual(len(self.git.releases), 1)

    def test_changed_private_derivative_never_updates_public_branch(self):
        self.prepare()
        self.objects["thumbnail"] = b"tampered"
        before = self.git.head
        with self.assertRaisesRegex(ValueError, "size|SHA256"):
            runner.run_one(self, self.git, object(), "deploy.yml", "main", "2")
        self.assertEqual(self.git.head, before)
        self.assertEqual(self.git.commit_count, 0)
        self.assertNotIn("complete", [action for action, _ in self.callbacks])

    def test_existing_tag_without_batch_assets_cannot_publish(self):
        self.prepare()
        self.git.tags[catalog.release_tag(self.task)] = self.git.head
        with patch("images.runner.deploy_and_wait", return_value={"dataSha": self.git.head, "pagesDeploymentId": "pages"}), patch.object(self.git, "contains_ref", return_value=True):
            with self.assertRaisesRegex(ValueError, "tag"):
                runner.run_one(self, self.git, object(), "deploy.yml", "main", "2")
        self.assertNotIn("complete", [action for action, _ in self.callbacks])

    def test_wrong_repository_cannot_publish_a_claim(self):
        self.prepare()
        self.task["repository"]["repo"] = "another-data"
        before = self.git.head
        with patch("images.runner.deploy_and_wait", return_value={"dataSha": self.git.head, "pagesDeploymentId": "pages"}), patch.object(self.git, "contains_ref", return_value=True):
            with self.assertRaisesRegex(ValueError, "repository"):
                runner.run_one(self, self.git, object(), "deploy.yml", "main", "2")
        self.assertEqual(self.git.head, before)

    def test_retry_after_another_publication_preserves_new_history_without_commit(self):
        self.prepare()
        with patch("images.runner.deploy_and_wait", side_effect=RuntimeError("deployment failed")):
            with self.assertRaises(RuntimeError):
                runner.run_one(self, self.git, object(), "deploy.yml", "main", "2")
        newer = self.git.files()
        newer["stats.json"]["lastUpdated"] = "2026-12-13T01:00:00Z"
        for path in catalog.data_paths(self.task):
            newer[path]["generatedAt"] = "2026-12-13T01:00:00Z"
        self.git.install(newer)
        downloads = len(self.gets)
        with patch("images.runner.deploy_and_wait", return_value={"dataSha": self.git.head, "pagesDeploymentId": "pages"}):
            runner.run_one(self, self.git, object(), "deploy.yml", "main", "3")
        self.assertEqual(self.git.commit_count, 2)
        self.assertEqual(len(self.gets), downloads)
        self.assertEqual(self.git.files()["stats.json"]["lastUpdated"], "2026-12-13T01:00:00Z")

    def test_instant_generator_preserves_batch_deployment_retry(self):
        self.prepare()
        with patch("images.runner.deploy_and_wait", side_effect=RuntimeError("deployment failed")):
            with self.assertRaises(RuntimeError):
                runner.run_one(self, self.git, object(), "deploy.yml", "main", "2")
        newer = self.git.files()
        generator = str(Path(__file__).resolve().parents[2] / "process-metadata.js")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for path, value in newer.items():
                target = root / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(value if isinstance(value, bytes) else value.encode() if isinstance(value, str) else json_bytes(value))
            old_original = root / "wallpaper/desktop/风景/旧图.jpg"
            old_original.parent.mkdir(parents=True, exist_ok=True)
            old_original.write_bytes(b"historical-original")
            subprocess.run(["node", "-e", "const fs=require('fs'); const {generateFrontendData}=require(process.argv[1]); generateFrontendData({desktop:JSON.parse(fs.readFileSync('metadata/desktop.json'))},'data','v1.5.21')", generator], cwd=temporary, check=True, capture_output=True)
            for path in catalog.data_paths(self.task) | {"stats.json"}:
                newer[path] = json.loads((root / path).read_text())
        self.git.install(newer)
        with patch("images.runner.deploy_and_wait", return_value={"dataSha": self.git.head, "pagesDeploymentId": "pages"}):
            runner.run_one(self, self.git, object(), "deploy.yml", "main", "3")
        self.assertEqual(self.git.commit_count, 2)

    def test_catalog_order_change_does_not_republish_frozen_batch(self):
        self.prepare()
        with patch("images.runner.deploy_and_wait", side_effect=RuntimeError("deployment failed")):
            with self.assertRaises(RuntimeError):
                runner.run_one(self, self.git, object(), "deploy.yml", "main", "2")
        newer = self.git.files()
        for path in ("data/desktop.json", "data/desktop/风景.json", "data/desktop/latest.json"):
            newer[path]["blob"] = catalog.encode(list(reversed(catalog.decode(newer[path]))))
        self.git.install(newer)
        before = self.git.head
        with patch("images.runner.deploy_and_wait", return_value={"dataSha": before, "pagesDeploymentId": "pages"}), patch.object(self.git, "contains_ref", return_value=True):
            runner.run_one(self, self.git, object(), "deploy.yml", "main", "3")
        self.assertEqual(self.git.commit_count, 2)
        self.assertEqual(self.git.head, before)

    def seed_published_batch(self, task):
        objects = {}
        for file in task["files"]:
            for kind, key in catalog.final_keys(task, file).items():
                objects[key] = self.git.blob({"original": b"src", "thumbnail": b"thu", "preview": b"pre"}[kind])
        stamp = datetime.fromisoformat(task["publishedAt"].replace("Z", "+00:00"))
        with patch("images.publish.datetime") as clock:
            clock.now.return_value = stamp
            sha, _ = publish.commit_batch(self.git, task, objects)
        task["metadataCommitSha"] = sha
        self.git.ensure_release(task, sha)
        return sha

    def regenerate_instant(self, task):
        newer = self.git.files()
        generator = str(Path(__file__).resolve().parents[2] / "process-metadata.js")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for path, value in newer.items():
                target = root / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(value if isinstance(value, bytes) else value.encode() if isinstance(value, str) else json_bytes(value))
            old_original = root / "wallpaper/desktop/风景/旧图.jpg"
            old_original.parent.mkdir(parents=True, exist_ok=True)
            old_original.write_bytes(b"historical-original")
            subprocess.run(["node", "-e", "const fs=require('fs'); const {generateFrontendData}=require(process.argv[1]); generateFrontendData({desktop:JSON.parse(fs.readFileSync('metadata/desktop.json'))},'data','v1.5.21')", generator], cwd=temporary, check=True, capture_output=True)
            for path in catalog.data_paths(task) | {"stats.json"}:
                newer[path] = json.loads((root / path).read_text())
        self.git.install(newer)

    def test_same_time_locale_sort_and_latest_ties_do_not_republish_committed_batch(self):
        names = ["a", "A"] + [f"{case}{index:02d}" for index in range(20) for case in ("b", "B")]
        self.task = batch([image_file(f"file-{index}", name=name + ".jpg") for index, name in enumerate(names)])
        self.phase = "publish"
        frozen_sha = self.seed_published_batch(self.task)
        python_latest = catalog.decode(self.git.files()["data/desktop/latest.json"])
        python_index = catalog.decode(self.git.files()["data/desktop/index.json"])
        self.regenerate_instant(self.task)
        before = copy.deepcopy(self.git.files())
        javascript_latest = catalog.decode(before["data/desktop/latest.json"])
        self.assertNotEqual([item["filename"] for item in python_latest], [item["filename"] for item in javascript_latest])
        self.assertNotEqual({item["path"] for item in python_latest}, {item["path"] for item in javascript_latest})
        self.assertNotEqual(python_index[0]["thumbnail"], catalog.decode(before["data/desktop/index.json"])[0]["thumbnail"])
        with patch("images.runner.deploy_and_wait", return_value={"dataSha": self.git.head, "pagesDeploymentId": "pages"}), patch("images.runner.upload_media", side_effect=AssertionError("committed media must not be uploaded")):
            runner.run_one(self, self.git, object(), "deploy.yml", "main", "3")
        self.assertEqual(self.task["metadataCommitSha"], frozen_sha)
        self.assertEqual(self.git.commit_count, 2)
        self.assertEqual(self.git.files(), before)

    def test_committed_missing_category_fails_without_rewriting_commit(self):
        self.task = batch()
        self.phase = "publish"
        frozen_sha = self.seed_published_batch(self.task)
        files = self.git.files()
        del files["data/desktop/风景.json"]
        self.git.install(files)
        before = self.git.head
        with patch("images.runner.deploy_and_wait", return_value={"dataSha": before, "pagesDeploymentId": "pages"}):
            with self.assertRaisesRegex(ValueError, "Committed.*incomplete"):
                runner.run_one(self, self.git, object(), "deploy.yml", "main", "3")
        self.assertEqual(self.git.head, before)
        self.assertEqual(self.git.commit_count, 2)
        self.assertEqual(self.task["metadataCommitSha"], frozen_sha)

    def test_old_batch_retry_mirrors_current_catalog_without_rolling_back_newer_batch(self):
        self.task = batch()
        self.phase = "publish"
        frozen_sha = self.seed_published_batch(self.task)
        later = batch([image_file("later-file", name="later.jpg")])
        later["id"], later["publishedAt"] = "batch-later", "2026-12-13T01:00:00Z"
        for item in later["result"]["files"]:
            for kind in ("thumbnail", "preview"):
                item[kind]["key"] = item[kind]["key"].replace("batch-12345678", "batch-later")
        self.seed_published_batch(later)
        before = copy.deepcopy(self.git.files())
        with patch("images.runner.deploy_and_wait", return_value={"dataSha": self.git.head, "pagesDeploymentId": "pages"}):
            runner.run_one(self, self.git, object(), "deploy.yml", "main", "3")
        self.assertEqual(self.task["metadataCommitSha"], frozen_sha)
        self.assertEqual(self.git.commit_count, 4)
        self.assertEqual(self.git.files(), before)
        mirrored = json.loads(self.objects["mirror/data/desktop.json"])
        self.assertEqual(catalog.decode(mirrored)[0]["batchId"], "batch-later")

    def test_precommit_failure_uses_next_days_first_successful_publication_time(self):
        self.prepare()
        self.task.pop("publishedAt")
        with patch("images.runner.upload_media", side_effect=OSError("download failed")):
            with self.assertRaises(OSError):
                runner.run_one(self, self.git, object(), "deploy.yml", "main", "2")
        self.assertNotIn("publishedAt", self.task)
        with patch("images.publish.datetime") as clock, patch("images.runner.deploy_and_wait", return_value={"dataSha": "deployed", "pagesDeploymentId": "pages"}), patch.object(self.git, "contains_ref", return_value=True):
            clock.now.return_value = datetime(2026, 12, 13, 1, tzinfo=timezone.utc)
            runner.run_one(self, self.git, object(), "deploy.yml", "main", "3")
        self.assertEqual(catalog.decode(self.git.files()["data/desktop.json"])[0]["createdAt"], "2026-12-13T01:00:00.000Z")
        self.assertEqual(self.task["publishedAt"], "2026-12-13T01:00:00.000Z")

    def test_commit_callback_lost_recovers_original_publication_time_on_next_day(self):
        self.prepare()
        self.task.pop("publishedAt")
        original_post = self.post
        def lost_progress(path, body):
            if path.endswith("/progress"):
                raise OSError("checkpoint response lost")
            return original_post(path, body)
        with patch.object(self, "post", side_effect=lost_progress), patch("images.publish.datetime") as clock:
            clock.now.return_value = datetime(2026, 12, 12, 1, tzinfo=timezone.utc)
            with self.assertRaisesRegex(OSError, "checkpoint"):
                runner.run_one(self, self.git, object(), "deploy.yml", "main", "2")
        self.assertNotIn("metadataCommitSha", self.task)
        self.assertNotIn("publishedAt", self.task)
        frozen_sha = self.git.head
        with patch("images.publish.datetime") as clock, patch("images.runner.deploy_and_wait", return_value={"dataSha": frozen_sha, "pagesDeploymentId": "pages"}), patch("images.runner.upload_media", side_effect=AssertionError("already committed")):
            clock.now.return_value = datetime(2026, 12, 13, 1, tzinfo=timezone.utc)
            runner.run_one(self, self.git, object(), "deploy.yml", "main", "3")
        self.assertTrue(self.git.contains_ref(frozen_sha, self.git.head))
        self.assertEqual(self.git.commit_count, 2)
        self.assertEqual(self.task["metadataCommitSha"], frozen_sha)
        self.assertEqual(self.task["publishedAt"], "2026-12-12T01:00:00.000Z")

    def test_download_across_midnight_uses_commit_day_not_claim_day(self):
        self.prepare()
        self.task.pop("publishedAt")
        with patch("images.publish.datetime") as clock, patch("images.runner.deploy_and_wait", return_value={"dataSha": "deployed", "pagesDeploymentId": "pages"}), patch.object(self.git, "contains_ref", return_value=True):
            clock.now.return_value = datetime(2026, 12, 12, 15, 59, tzinfo=timezone.utc)
            actual_upload = runner.upload_media
            def cross_midnight(*args):
                result = actual_upload(*args)
                clock.now.return_value = datetime(2026, 12, 12, 16, 10, tzinfo=timezone.utc)
                return result
            with patch("images.runner.upload_media", side_effect=cross_midnight):
                runner.run_one(self, self.git, object(), "deploy.yml", "main", "2")
        files = self.git.files()
        self.assertEqual(catalog.decode(files["data/desktop.json"])[0]["createdAt"], "2026-12-12T16:10:00.000Z")
        self.assertEqual(files["stats.json"]["releases"][0]["date"], "2026-12-13")

    def test_head_conflict_recomputes_time_before_successful_commit(self):
        self.prepare()
        self.task.pop("publishedAt")
        self.git.conflict_once = True
        original_request = self.git.request
        def move_clock(path, method="GET", body=None):
            try:
                return original_request(path, method, body)
            except HTTPFailure as error:
                if error.status == 422:
                    self.clock.now.return_value = datetime(2026, 12, 12, 16, 10, tzinfo=timezone.utc)
                raise
        self.clock.now.return_value = datetime(2026, 12, 12, 15, 59, tzinfo=timezone.utc)
        with patch.object(self.git, "request", side_effect=move_clock), patch("images.runner.deploy_and_wait", return_value={"dataSha": "deployed", "pagesDeploymentId": "pages"}), patch.object(self.git, "contains_ref", return_value=True):
            runner.run_one(self, self.git, object(), "deploy.yml", "main", "2")
        self.assertEqual(self.git.commit_count, 2)
        self.assertEqual(self.task["publishedAt"], "2026-12-12T16:10:00.000Z")
        self.assertEqual(self.git.files()["stats.json"]["releases"][0]["date"], "2026-12-13")


def quote_path(value):
    from urllib.parse import quote
    return quote(value, safe="/")


class ImageDeploymentTests(unittest.TestCase):
    def test_scheduled_tag_does_not_replace_latest_numeric_tag(self):
        with tempfile.TemporaryDirectory() as temporary:
            def git(*args):
                return subprocess.check_output(["git", "-C", temporary, *args], text=True, stderr=subprocess.DEVNULL).strip()
            git("init")
            tree = subprocess.check_output(["git", "-C", temporary, "mktree"], input="", text=True).strip()
            commit = subprocess.check_output(["git", "-C", temporary, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit-tree", tree], input="fixture\n", text=True).strip()
            for tag in ("v0.0.1", "v1.5.20", catalog.release_tag(batch())):
                git("update-ref", "refs/tags/" + tag, commit)
            self.assertEqual(git("tag", "-l", "v*", "--sort=-version:refname").splitlines()[0], "v1.5.20")

    def test_image_dispatch_and_artifact_are_isolated_from_video(self):
        class Gallery:
            def __init__(self): self.dispatched = False
            def workflow_runs(self, workflow):
                return [{"id": 2, "display_title": "image:batch-1:" + "c" * 40}] if self.dispatched else []
            def dispatch(self, workflow, ref, identifier, sha, publication_kind="video"):
                self.dispatched = publication_kind == "image"
            def run(self, run_id):
                return {"id": run_id, "display_title": "image:batch-1:" + "c" * 40, "status": "completed", "conclusion": "success"}
            def deployment_result(self, run_id, publication_kind="video"):
                return {"publicationId": "batch-1", "publicationKind": publication_kind, "minimumDataRef": "c" * 40, "dataSha": "d" * 40, "pagesDeploymentId": "pages"}
        import time
        result = deploy_and_wait(Gallery(), "deploy.yml", "main", {"id": "batch-1"}, "c" * 40, lambda _: None, lambda: None, time.monotonic() + 2, poll_seconds=0, publication_kind="image")
        self.assertEqual(result["publicationKind"], "image")


if __name__ == "__main__":
    unittest.main()
