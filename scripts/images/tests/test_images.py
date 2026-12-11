import copy
import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

try:
    from images import media, catalog, publish, runner
except ImportError:
    media = catalog = publish = runner = None


def image_file(identifier="file-one", series="desktop", name="风景.jpg"):
    return {"id": identifier, "name": name, "series": series, "category": "风景", "subcategory": "山川", "size": 3, "sha256": hashlib.sha256(b"src").hexdigest(), "contentType": "image/jpeg", "ai": {"displayTitle": "山川", "keywords": ["山峰"], "description": "远山"}}


def batch(files=None):
    files = files or [image_file()]
    result = []
    for file in files:
        base = f"scheduled-images/batch-12345678/{file['id']}"
        item = {"id": file["id"], "size": file["size"], "sha256": file["sha256"], "format": "jpeg", "resolution": {"width": 2400, "height": 1600, "label": "2K", "type": "info"}, "thumbnail": {"key": base + "/thumbnail.webp", "size": 3, "sha256": hashlib.sha256(b"thu").hexdigest()}}
        if file["series"] != "avatar":
            item["preview"] = {"key": base + "/preview.webp", "size": 3, "sha256": hashlib.sha256(b"pre").hexdigest()}
        result.append(item)
    return {"id": "batch-12345678", "owner": "owner", "repository": {"owner": "org", "repo": "data", "branch": "main"}, "files": files, "publishedAt": "2026-12-12T01:00:00.000Z", "result": {"files": result}}


def history():
    old = {"id": "desktop-old", "filename": "旧图.jpg", "path": "/wallpaper/desktop/风景/旧图.jpg", "category": "风景", "createdAt": "2026-12-01T01:00:00.000Z", "thumbnailPath": "/thumbnail/desktop/风景/old.webp", "custom": {"keep": True}}
    return {"metadata/desktop.json": {"images": {"wallpaper/desktop/风景/旧图.jpg": {"category": "风景", "createdAt": old["createdAt"], "customMetadata": 1}}, "customEnvelope": 1}, "data/desktop.json": {"blob": catalog.encode([old]), "customEnvelope": 2}, "data/desktop/index.json": {"blob": catalog.encode([{"name": "风景", "customIndex": 3}])}, "data/desktop/风景.json": {"blob": catalog.encode([old]), "customEnvelope": 4}, "stats.json": {"total": {"desktop": 1, "video": 72, "bing": 800}, "series": {"video": {"count": 72}, "desktop": {"customSeries": 5}}, "releases": [{"tag": "v1.2.3", "customRelease": 6}], "customStats": 7}, "timestamps-backup-all.txt": "desktop|风景/旧图.jpg|100|v1.2.3\n", "metadata-pending/future.json": {"images": [{"name": "must-not-leak.jpg"}]}, "data/video.json": {"blob": "untouched"}}


class MediaTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(media, "scheduled image processing is not implemented")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def source(self, size=(2400, 1600), format="JPEG"):
        path = self.root / "source"
        Image.new("RGB", size, "navy").save(path, format)
        content = path.read_bytes()
        return path, {**image_file(), "size": len(content), "sha256": hashlib.sha256(content).hexdigest()}

    def test_full_decode_rejects_truncated_source_even_with_matching_sha(self):
        source, file = self.source()
        content = source.read_bytes()[:-100]
        source.write_bytes(content)
        file.update(size=len(content), sha256=hashlib.sha256(content).hexdigest())
        with self.assertRaises((OSError, ValueError)):
            media.prepare_image(source, self.root / "out", "batch-12345678", file)

    def test_source_hash_mismatch_rejected_before_prepared(self):
        source, file = self.source()
        file["sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "SHA256"):
            media.prepare_image(source, self.root / "out", "batch-12345678", file)

    def test_format_must_match_supported_original_filename(self):
        source, file = self.source(format="PNG")
        with self.assertRaisesRegex(ValueError, "format"):
            media.prepare_image(source, self.root / "out", "batch-12345678", file)

    def test_derivatives_respect_series_limits_and_do_not_upscale(self):
        for series, dimensions, expected_preview in [("desktop", (2400, 1600), (1920, 1280)), ("mobile", (1600, 2400), (720, 1080)), ("desktop", (120, 80), (120, 80)), ("avatar", (120, 80), None)]:
            with self.subTest(series=series, dimensions=dimensions):
                source, file = self.source(dimensions)
                file["series"] = series
                out = self.root / (series + str(dimensions[0]))
                result = media.prepare_image(source, out, "batch-12345678", file)
                self.assertEqual(result["sha256"], file["sha256"])
                self.assertEqual(result["resolution"]["width"], dimensions[0])
                with Image.open(out / "thumbnail.webp") as thumbnail:
                    self.assertLessEqual(max(thumbnail.size), min(350, max(dimensions)))
                if expected_preview:
                    with Image.open(out / "preview.webp") as preview:
                        self.assertEqual(preview.size, expected_preview)
                else:
                    self.assertNotIn("preview", result)
                    self.assertFalse((out / "preview.webp").exists())


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(catalog, "scheduled image catalog is not implemented")

    def test_only_requested_batch_published_and_historical_fields_survive(self):
        previous = history()
        original = copy.deepcopy(previous)
        task = batch()
        files = catalog.build_catalog(previous, task)
        self.assertEqual(previous, original)
        items = catalog.decode(files["data/desktop.json"])
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["batchId"], task["id"])
        self.assertEqual(items[0]["batchSize"], 1)
        self.assertEqual(items[0]["createdAt"], task["publishedAt"])
        self.assertEqual(items[1]["custom"], {"keep": True})
        self.assertEqual(files["data/desktop.json"]["customEnvelope"], 2)
        self.assertEqual(files["data/desktop/风景.json"]["customEnvelope"], 4)
        self.assertEqual(catalog.decode(files["data/desktop/index.json"])[0]["customIndex"], 3)
        self.assertEqual(files["metadata/desktop.json"]["images"]["wallpaper/desktop/风景/旧图.jpg"]["customMetadata"], 1)
        self.assertEqual(files["stats.json"]["total"]["video"], 72)
        self.assertEqual(files["stats.json"]["series"]["desktop"]["customSeries"], 5)
        self.assertNotIn("data/video.json", files)
        self.assertNotIn("metadata-pending/future.json", files)
        self.assertNotIn("must-not-leak", str(files))
        self.assertTrue(files["timestamps-backup-all.txt"].startswith(original["timestamps-backup-all.txt"]))

    def test_same_batch_retry_has_identical_timestamps_and_no_duplicate_release(self):
        task = batch()
        first = catalog.build_catalog(history(), task)
        again = catalog.build_catalog({**history(), **first}, task)
        self.assertEqual(first, again)
        self.assertEqual(len(again["stats.json"]["releases"]), 2)
        changed = copy.deepcopy(task)
        changed["publishedAt"] = "2026-12-13T01:00:00Z"
        with self.assertRaisesRegex(ValueError, "Frozen"):
            catalog.build_catalog(first, changed)

    def test_path_does_not_collide_for_same_stem_different_extensions(self):
        task = batch([image_file("id-jpg"), image_file("id-png", name="风景.png")])
        keys = [catalog.final_keys(task, file) for file in task["files"]]
        self.assertNotEqual(keys[0]["thumbnail"], keys[1]["thumbnail"])
        self.assertNotEqual(keys[0]["original"], keys[1]["original"])

    def test_mixed_legacy_local_time_and_new_iso_time_sort_chronologically(self):
        previous = history()
        old = catalog.decode(previous["data/desktop.json"])[0]
        old["createdAt"] = "2026-12-12 12:00:00"
        previous["data/desktop.json"]["blob"] = catalog.encode([old])
        files = catalog.build_catalog(previous, batch())
        self.assertEqual(catalog.decode(files["data/desktop.json"])[0]["id"], "desktop-old")

    def test_release_statistics_use_shanghai_calendar_day(self):
        task = batch()
        task["publishedAt"] = "2026-12-11T17:00:00.000Z"
        files = catalog.build_catalog(history(), task)
        self.assertEqual(files["stats.json"]["releases"][0]["date"], "2026-12-12")
        self.assertEqual(files["stats.json"]["lastUpdated"], "2026-12-12 01:00:00")
        self.assertEqual(catalog.decode(files["data/desktop.json"])[0]["createdAt"], task["publishedAt"])

    def test_missing_frozen_published_time_or_incomplete_result_fails(self):
        task = batch()
        task["publishedAt"] = None
        with self.assertRaises(ValueError):
            catalog.build_catalog(history(), task)
        task = batch()
        task["result"]["files"] = []
        with self.assertRaises(ValueError):
            catalog.build_catalog(history(), task)


class PublisherTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(publish, "scheduled image publisher is not implemented")

    def test_head_conflict_rebuilds_on_latest_history(self):
        class Git:
            reads = 0
            commits = []
            def snapshot(self, task):
                self.reads += 1
                files = history()
                files["stats.json"]["customStats"] = self.reads
                return str(self.reads), files
            def contains_batch(self, previous, task):
                return False
            def commit(self, head, files, objects, message):
                self.commits.append((head, files))
                if len(self.commits) == 1:
                    raise publish.HeadConflict("head moved")
                return "c" * 40
        git = Git()
        task = batch()
        objects = {path: "b" * 40 for path in catalog.final_keys(task, task["files"][0]).values()}
        sha, files = publish.commit_batch(git, task, objects)
        self.assertEqual(sha, "c" * 40)
        self.assertEqual(files["stats.json"]["customStats"], 2)
        self.assertEqual(git.reads, 2)

    def test_existing_commit_skips_media_republication_on_deploy_retry(self):
        task = batch()
        task["metadataCommitSha"] = "c" * 40
        files = {**history(), **catalog.build_catalog(history(), task)}
        class Git:
            repository, branch = "org/data", "main"
            def snapshot(self, task): return "c" * 40, files
            def contains_batch(self, files, task): return True
            def contains_ref(self, minimum, actual): return True
            def ensure_release(self, task, sha): return None
        class API:
            def __init__(self): self.completed = None
            def post(self, path, body):
                if path.endswith("/claim"): return {"phase": "publish", "task": task, "leaseToken": "lease"}
                if path.endswith("/mirrors"): return {"objects": [{"key": body["objects"][0]["key"], "url": "https://storage/put"}]}
                if path.endswith("/complete"): self.completed = body
                return {}
        api = API()
        with patch("images.runner.upload_media", side_effect=AssertionError("already committed media must not be uploaded")), patch("images.runner.put_stream"), patch("images.runner.deploy_and_wait", return_value={"dataSha": "d" * 40, "pagesDeploymentId": "deployment-id"}) as deployment:
            self.assertEqual(runner.run_one(api, Git(), object(), "deploy.yml", "main", "123"), 1)
        self.assertEqual(api.completed["metadataCommitSha"], "c" * 40)
        self.assertEqual(deployment.call_args.kwargs["publication_kind"], "image")

    def test_prepare_failure_never_publishes_or_marks_prepared(self):
        task = batch()
        class API:
            def __init__(self): self.actions = []
            def post(self, path, body):
                self.actions.append(path.rsplit("/", 1)[-1])
                if path.endswith("/claim"): return {"phase": "prepare", "task": task, "leaseToken": "lease"}
                return {}
        api = API()
        with patch("images.runner.prepare_batch", side_effect=OSError("truncated")):
            with self.assertRaises(OSError):
                runner.run_one(api, object(), object(), "deploy.yml", "main", "123")
        self.assertIn("fail", api.actions)
        self.assertNotIn("prepared", api.actions)
        self.assertNotIn("complete", api.actions)


if __name__ == "__main__":
    unittest.main()
