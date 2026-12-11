"""每次只领取一个图片批次，准备与到期发布由服务端 phase 决定。"""
import hashlib
import io
import tempfile
import time
from pathlib import Path
from urllib.parse import quote

from video.api import put_stream, upload_file
from video.publish import deploy_and_wait, json_bytes
from video.runner import LeaseHeartbeat, download_source

from . import catalog, media
from .publish import commit_batch


def signed_files(callback, task):
    files = callback("objects")["files"]
    if len(files) != len(task["files"]) or {file["id"] for file in files} != {file["id"] for file in task["files"]}:
        raise ValueError("Signed files do not match the frozen batch")
    return {file["id"]: file for file in files}


def prepare_batch(callback, task, directory, deadline, check):
    results = []
    for file in task["files"]:
        check()
        urls = signed_files(callback, task)[file["id"]]
        output = directory / file["id"]
        output.mkdir(parents=True, exist_ok=True)
        source = output / "source"
        download_source(urls["sourceUrl"], source, file["size"], file["sha256"], deadline, check, max_bytes=25 * 1024 * 1024)
        result = media.prepare_image(source, output, task["id"], file)
        for kind in ("thumbnail", "preview"):
            if kind in result:
                upload_file(urls[kind + "UploadUrl"], output / (kind + ".webp"), {**result[kind], "contentType": "image/webp"}, deadline, check)
        results.append(result)
    return {"files": results}


def upload_media(callback, github, task, directory, deadline, check):
    results = {item["id"]: item for item in task["result"]["files"]}
    blobs = {}
    for file in task["files"]:
        signed = signed_files(callback, task)[file["id"]]
        keys, prepared = catalog.final_keys(task, file), results[file["id"]]
        for kind, key in keys.items():
            check()
            info = file if kind == "original" else prepared[kind]
            url = signed["sourceUrl"] if kind == "original" else signed[kind + "Url"]
            path = directory / (file["id"] + "-" + kind)
            download_source(url, path, info["size"], info["sha256"], deadline, check, max_bytes=25 * 1024 * 1024)
            blobs[key] = github.blob(path.read_bytes())
    return blobs


def run_one(api, github, gallery, workflow, ref, run_id, timeout_seconds=5400):
    claim = api.post("/internal/image/claim", {"runId": run_id})
    task = claim.get("task")
    if task is None:
        return 0
    phase, token = claim["phase"], claim["leaseToken"]
    root = "/internal/image/batches/" + quote(task["id"], safe="")
    deadline, stage = time.monotonic() + timeout_seconds, phase
    def callback(action, **body):
        return api.post(root + "/" + action, {"leaseToken": token, **body})
    try:
        with LeaseHeartbeat(api, root + "/heartbeat", token) as heartbeat, tempfile.TemporaryDirectory(prefix="scheduled-images-") as temporary:
            directory = Path(temporary)
            if phase == "prepare":
                result = prepare_batch(callback, task, directory, deadline, heartbeat.check)
                heartbeat.check()
                callback("prepared", result=result)
            elif phase == "publish":
                stage = "metadata"
                repository = task["repository"]
                if github.repository != repository["owner"] + "/" + repository["repo"] or github.branch != repository["branch"]:
                    raise ValueError("Claimed image repository does not match workflow configuration")
                head, previous = github.snapshot(task)
                if github.contains_batch(previous, task):
                    data_sha = task.get("metadataCommitSha") or head
                    if not github.contains_ref(data_sha, head):
                        raise ValueError("Saved image commit is not in the current branch")
                    files = {path: previous[path] for path in catalog.data_paths(task)}
                else:
                    if task.get("metadataCommitSha"):
                        raise ValueError("Committed image batch is incomplete or changed; refusing to rewrite its frozen commit")
                    stage = "objects"
                    blobs = upload_media(callback, github, task, directory, deadline, heartbeat.check)
                    stage = "metadata"
                    heartbeat.check()
                    data_sha, files = commit_batch(github, task, blobs)
                callback("progress", status="publishing", stage="release", metadataCommitSha=data_sha, publishedAt=task["publishedAt"])
                stage = "release"
                heartbeat.check()
                github.ensure_release(task, data_sha)
                stage = "mirrors"
                for key in sorted(catalog.data_paths(task)):
                    heartbeat.check()
                    signed = callback("mirrors", objects=[{"key": key, "contentType": "application/json"}])["objects"][0]
                    if signed["key"] != key:
                        raise ValueError("Signed mirror does not match the requested image JSON")
                    data = json_bytes(files[key])
                    put_stream(signed["url"], io.BytesIO(data), len(data), "application/json", hashlib.sha256(data).hexdigest(), deadline, heartbeat.check)
                stage = "deployment"
                callback("progress", status="deploying", stage=stage, metadataCommitSha=data_sha, publishedAt=task["publishedAt"])
                def progress(deployment_run_id):
                    callback("progress", status="deploying", stage=stage, metadataCommitSha=data_sha, publishedAt=task["publishedAt"], deploymentRunId=deployment_run_id)
                deployment = deploy_and_wait(gallery, workflow, ref, task, data_sha, progress, heartbeat.check, deadline, publication_kind="image")
                if not github.contains_ref(data_sha, deployment["dataSha"]):
                    raise ValueError("Actual gallery data SHA does not contain the image publication")
                stage = "complete"
                heartbeat.check()
                callback("complete", metadataCommitSha=data_sha, dataSha=deployment["dataSha"], deploymentId=deployment["pagesDeploymentId"])
            else:
                raise ValueError("Unknown image claim phase")
        print(f"Image batch {task['id']}: {phase} complete", flush=True)
        return 1
    except Exception as error:
        callback("fail", stage=stage, message=f"{stage} failed ({type(error).__name__}); inspect Actions diagnostics")
        raise
