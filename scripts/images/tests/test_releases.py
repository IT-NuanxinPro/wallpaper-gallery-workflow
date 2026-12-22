import copy
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from images import catalog, publish
from video.api import HTTPFailure
from video.publish import json_bytes
from test_images import batch, image_file
from test_integration import GitMemory, blob_sha


class ScheduledReleaseTests(unittest.TestCase):
    def setUp(self):
        self.git = GitMemory()
        files = self.git.files()
        files["stats.json"]["total"].update(mobile=0, avatar=0)
        self.git.install(files)
        self.initial_sha = self.git.head
        self.git.tags["v1.2.3"] = self.initial_sha
        self.git.request("/releases", "POST", {"tag_name": "v1.2.3", "name": "v1.2.3", "body": "historical release", "make_latest": "true"})

    def commit_batch(self, identifier="batch-first", day=12):
        task = batch([image_file(identifier + "-file")])
        task["id"] = identifier
        for item in task["result"]["files"]:
            for kind in ("thumbnail", "preview"):
                item[kind]["key"] = item[kind]["key"].replace("batch-12345678", identifier)
        objects = {key: self.git.blob({"original": b"src", "thumbnail": b"thu", "preview": b"pre"}[kind]) for file in task["files"] for kind, key in catalog.final_keys(task, file).items()}
        with patch("images.publish.datetime") as clock:
            clock.now.return_value = datetime(2026, 12, day, 1, tzinfo=timezone.utc)
            sha, _ = publish.commit_batch(self.git, task, objects)
        task["metadataCommitSha"] = sha
        return task, sha

    def batch_release(self, task):
        return next(item for item in self.git.files()["stats.json"]["releases"] if item.get("batchId") == task["id"])

    def test_release_uses_frozen_counts_and_preserves_resource_tag(self):
        task, sha = self.commit_batch()
        newer = self.git.files()
        newer["stats.json"]["total"]["desktop"] = 99
        newer["stats.json"]["lastUpdated"] = "2026-12-15 09:00:00"
        self.git.install(newer)
        self.git.ensure_release(task, sha)
        record = self.batch_release(task)
        self.assertEqual(record["tag"], "v1.2.4")
        self.assertEqual(record["resourceTag"], catalog.release_tag(task))
        self.assertEqual(record["total"]["desktop"], 2)
        self.assertEqual(record["added"]["desktop"], 1)
        self.assertEqual(self.git.files()["stats.json"]["total"]["desktop"], 99)
        self.assertEqual(self.git.files()["stats.json"]["lastUpdated"], "2026-12-15 09:00:00")
        release = self.git.releases[record["tag"]]
        self.assertRegex(release["body"], r"Desktop\s*\|\s*2\s*\|\s*\+1")
        self.assertNotIn("99", release["body"])
        self.assertEqual(self.git.tags[record["tag"]], sha)
        self.assertEqual(self.git.tags[catalog.release_tag(task)], sha)
        items = catalog.decode(self.git.files()["data/desktop.json"])
        self.assertEqual(items[0]["cdnTag"], catalog.release_tag(task))
        self.assertEqual(self.git.latest_tag, record["tag"])

    def test_old_batch_retry_keeps_newer_release_latest_and_does_not_commit(self):
        first, first_sha = self.commit_batch()
        self.git.ensure_release(first, first_sha)
        later, later_sha = self.commit_batch("batch-later", day=13)
        self.git.ensure_release(later, later_sha)
        before, count = copy.deepcopy(self.git.files()), self.git.commit_count
        latest = self.git.latest_tag
        start = len(self.git.request_calls)
        self.git.ensure_release(first, first_sha)
        self.assertEqual(self.git.commit_count, count)
        self.assertEqual(self.git.files(), before)
        self.assertEqual(self.git.latest_tag, latest)
        self.assertEqual(len(self.git.releases), 3)
        self.assertEqual(self.batch_release(first)["total"]["desktop"], 2)
        self.assertEqual(self.batch_release(later)["total"]["desktop"], 3)
        self.assertFalse(any(method in ("POST", "PATCH") for _, method, _ in self.git.request_calls[start:]))

    def test_delayed_old_batch_release_does_not_take_latest_from_newer_batch(self):
        first, first_sha = self.commit_batch()
        later, later_sha = self.commit_batch("batch-later", day=13)
        self.git.ensure_release(later, later_sha)
        latest = self.git.latest_tag
        before = self.git.files()["stats.json"]
        order = [item.get("batchId") for item in before["releases"]]
        self.git.ensure_release(first, first_sha)
        after = self.git.files()["stats.json"]
        self.assertEqual(self.git.latest_tag, latest)
        self.assertEqual(after["total"], before["total"])
        self.assertEqual([item.get("batchId") for item in after["releases"]], order)
        first_record = self.batch_release(first)
        self.assertEqual(first_record["total"]["desktop"], 2)
        self.assertEqual(self.git.releases[first_record["tag"]]["make_latest"], "false")

    def test_existing_release_body_repair_does_not_change_latest(self):
        first, first_sha = self.commit_batch()
        self.git.ensure_release(first, first_sha)
        first_record = self.batch_release(first)
        later, later_sha = self.commit_batch("batch-later", day=13)
        self.git.ensure_release(later, later_sha)
        latest = self.git.latest_tag
        self.git.releases[first_record["tag"]]["body"] = "outdated notes"
        start = len(self.git.request_calls)
        self.git.ensure_release(first, first_sha)
        patches = [body for path, method, body in self.git.request_calls[start:] if path.startswith("/releases/") and method == "PATCH"]
        self.assertEqual(len(patches), 1)
        self.assertNotIn("make_latest", patches[0])
        self.assertEqual(self.git.latest_tag, latest)

    def test_numeric_tag_collision_allocates_the_next_version(self):
        task, sha = self.commit_batch()
        request = self.git.request
        collided = False

        def competing_tag(path, method="GET", body=None):
            nonlocal collided
            if path == "/git/refs" and method == "POST" and body["ref"] == "refs/tags/v1.2.4" and not collided:
                collided = True
                self.git.tags["v1.2.4"] = self.initial_sha
            return request(path, method, body)

        with patch.object(self.git, "request", side_effect=competing_tag):
            self.git.ensure_release(task, sha)
        self.assertTrue(collided)
        self.assertEqual(self.git.tags["v1.2.4"], self.initial_sha)
        self.assertEqual(self.batch_release(task)["tag"], "v1.2.5")
        self.assertEqual(self.git.tags["v1.2.5"], sha)

    def test_newer_release_between_version_reservation_and_creation_keeps_latest(self):
        for checkpoint in ("reserved", "creating"):
            with self.subTest(checkpoint=checkpoint):
                self.setUp()
                task, sha = self.commit_batch()
                request = self.git.request
                raced = False

                def concurrent_release(path, method="GET", body=None):
                    nonlocal raced
                    reserve = path == "/git/refs" and method == "POST" and body["ref"] == "refs/tags/v1.2.4"
                    create = path == "/releases" and method == "POST" and body["tag_name"] == "v1.2.4"
                    if not raced and (reserve if checkpoint == "reserved" else create):
                        raced = True
                        if reserve:
                            result = request(path, method, body)
                        newer = self.git.files()
                        newer["stats.json"]["concurrentPublisher"] = "later"
                        self.git.install(newer)
                        request("/git/refs", "POST", {"ref": "refs/tags/v1.2.5", "sha": self.git.head})
                        request("/releases", "POST", {"tag_name": "v1.2.5", "name": "v1.2.5", "body": "newer release", "make_latest": "true"})
                        if reserve:
                            return result
                    return request(path, method, body)

                with patch.object(self.git, "request", side_effect=concurrent_release):
                    self.git.ensure_release(task, sha)
                self.assertTrue(raced)
                self.assertEqual(self.git.latest_tag, "v1.2.5")
                self.assertEqual(self.batch_release(task)["tag"], "v1.2.4")
                self.assertEqual(self.git.releases["v1.2.4"]["make_latest"], "false" if checkpoint == "reserved" else "legacy")
                self.assertEqual(self.git.files()["stats.json"]["concurrentPublisher"], "later")

    def test_legacy_release_is_migrated_in_place_without_duplicate(self):
        task, sha = self.commit_batch()
        resource_tag = catalog.release_tag(task)
        self.git.tags[resource_tag] = sha
        legacy = self.git.request("/releases", "POST", {"tag_name": resource_tag, "name": resource_tag, "body": "预约图片批次，共 1 张。", "make_latest": "false"})
        start = len(self.git.request_calls)
        self.git.ensure_release(task, sha)
        record = self.batch_release(task)
        self.assertEqual(len(self.git.releases), 2)
        self.assertNotIn(resource_tag, self.git.releases)
        self.assertEqual(self.git.releases[record["tag"]]["id"], legacy["id"])
        calls = self.git.request_calls[start:]
        self.assertTrue(any(path == f"/releases/{legacy['id']}" and method == "PATCH" for path, method, _ in calls))
        self.assertFalse(any(path == "/releases" and method == "POST" for path, method, _ in calls))
        self.assertEqual(sum(item.get("batchId") == task["id"] for item in self.git.files()["stats.json"]["releases"]), 1)

    def test_missing_frozen_statistics_never_creates_a_release(self):
        task, sha = self.commit_batch()
        request = self.git.request
        before = copy.deepcopy(self.git.releases)

        def missing_snapshot(path, method="GET", body=None):
            if path.startswith("/contents/stats.json?") and sha in path:
                raise HTTPFailure(404)
            return request(path, method, body)

        with patch.object(self.git, "request", side_effect=missing_snapshot):
            with self.assertRaises((ValueError, HTTPFailure)):
                self.git.ensure_release(task, sha)
        self.assertEqual(self.git.releases, before)

    def test_inconsistent_frozen_batch_count_never_creates_a_release(self):
        task, sha = self.commit_batch()
        tree = self.git.trees[self.git.commits[sha]["tree"]["sha"]]
        stats = self.git.files(sha)["stats.json"]
        stats["releases"][0]["added"]["desktop"] = 2
        data = json_bytes(stats)
        digest = blob_sha(data)
        self.git.storage[digest] = data
        tree["stats.json"] = digest
        before = copy.deepcopy(self.git.releases)
        with self.assertRaises(ValueError):
            self.git.ensure_release(task, sha)
        self.assertEqual(self.git.releases, before)

    def test_numbered_tags_after_first_page_are_considered(self):
        task, sha = self.commit_batch()
        for number in range(105):
            self.git.tags[f"z-unrelated-{number:03d}"] = self.initial_sha
        self.git.tags["v9.9.99"] = self.initial_sha
        self.git.ensure_release(task, sha)
        self.assertEqual(self.batch_release(task)["tag"], "v10.0.0")
        self.assertTrue(any(path.startswith("/tags?") and "page=2" in path for path, _, _ in self.git.request_calls))


if __name__ == "__main__":
    unittest.main()
