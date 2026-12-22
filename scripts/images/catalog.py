"""仅把冻结图片批次合入现有 JSON，不扫描媒体或读取即时上传 pending。"""
import copy
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import PurePosixPath
from urllib.parse import unquote

from video.catalog import decode, encode, public_path, safe_segment


def release_tag(task):
    # 固定低版本前缀，避免影响即时图片链按版本号寻找最新数字版本。
    return "v0.0.0-schedule-" + safe_segment(task["id"])


def final_keys(task, file):
    name = PurePosixPath(safe_segment(file["name"]))
    stem = safe_segment(name.stem)
    series, category = safe_segment(file["series"]), safe_segment(file["category"])
    parts = [series, category]
    if file.get("subcategory"):
        parts.append(safe_segment(file["subcategory"]))
    parts.append(f"{stem}-{safe_segment(task['id'])[:12]}-{safe_segment(file['id'])}")
    tail = "/".join(parts)
    keys = {"original": "wallpaper/" + tail + name.suffix.lower(), "thumbnail": "thumbnail/" + tail + ".webp"}
    if series != "avatar":
        keys["preview"] = "preview/" + tail + ".webp"
    return keys


def data_paths(task):
    paths = set()
    for file in task["files"]:
        series, category = file["series"], file["category"]
        paths.update((f"data/{series}.json", f"data/{series}/index.json", f"data/{series}/latest.json", f"data/{series}/{category}.json"))
    return paths


def created_timestamp(item):
    value = item.get("createdAt")
    if not value:
        return 0
    date = datetime.fromisoformat(value.replace("Z", "+00:00"))
    # 旧目录的无时区时间按既有业务时区解释，新批次保持 ISO UTC。
    return (date if date.tzinfo else date.replace(tzinfo=ZoneInfo("Asia/Shanghai"))).timestamp()


def published_file(task, file, prepared):
    keys, ai = final_keys(task, file), copy.deepcopy(file.get("ai") or {})
    metadata = {"id": f"{file['series']}-{task['id']}-{file['id']}", "batchId": task["id"], "batchSize": len(task["files"]),
                "fileId": file["id"], "filename": keys["original"].rsplit("/", 1)[1], "category": file["category"],
                "createdAt": task["publishedAt"], "size": prepared["size"], "sha256": prepared["sha256"],
                "format": prepared["format"], "resolution": prepared["resolution"], "ai": ai, "cdnTag": release_tag(task)}
    if file.get("subcategory"):
        metadata["subcategory"] = file["subcategory"]
    item = {**copy.deepcopy(metadata), "path": public_path(keys["original"]), "thumbnailPath": public_path(keys["thumbnail"]),
            "format": prepared["format"].upper(), "sha": prepared["sha256"], "keywords": ai.get("keywords", []),
            "description": ai.get("description", ""), "displayTitle": ai.get("displayTitle", "")}
    del item["ai"], item["sha256"]
    item["tags"] = list(dict.fromkeys([file["category"], *([file["subcategory"]] if file.get("subcategory") else []), *item["keywords"]]))
    if "preview" in keys:
        item["previewPath"] = public_path(keys["preview"])
    return keys["original"], metadata, item


def validate_task(task):
    if not task.get("publishedAt"):
        raise ValueError("Publication time must be frozen before publishing")
    datetime.fromisoformat(task["publishedAt"].replace("Z", "+00:00"))
    files, prepared = task["files"], task.get("result", {}).get("files", [])
    if not 1 <= len(files) <= 100 or len({file["id"] for file in files}) != len(files):
        raise ValueError("Invalid frozen image batch")
    if len(prepared) != len(files) or {item["id"] for item in prepared} != {file["id"] for file in files}:
        raise ValueError("Prepared image manifest is incomplete")
    results = {item["id"]: item for item in prepared}
    paths = set()
    for file in files:
        if file["series"] not in ("desktop", "mobile", "avatar") or file["category"] in ("index", "latest"):
            raise ValueError("Invalid image series or reserved category")
        item = results[file["id"]]
        if item["size"] != file["size"] or item["sha256"] != file["sha256"]:
            raise ValueError("Prepared source differs from frozen upload")
        for kind, key in final_keys(task, file).items():
            if key in paths:
                raise ValueError("Frozen image object paths collide")
            paths.add(key)
            if kind != "original" and item.get(kind, {}).get("key") != f"scheduled-images/{task['id']}/{file['id']}/{kind}.webp":
                raise ValueError("Prepared derivative is outside the batch")
    return results


def build_catalog(previous, task):
    results = validate_task(task)
    now, tag = task["publishedAt"], release_tag(task)
    local_time = datetime.fromisoformat(now.replace("Z", "+00:00")).astimezone(ZoneInfo("Asia/Shanghai"))
    updated_at = local_time.strftime("%Y-%m-%d %H:%M:%S")
    files, stats = {}, copy.deepcopy(previous["stats.json"])
    timestamps = previous["timestamps-backup-all.txt"]
    stamp = int(datetime.fromisoformat(now.replace("Z", "+00:00")).timestamp())
    counts = {}
    for series in sorted({file["series"] for file in task["files"]}):
        metadata_path, data_path = f"metadata/{series}.json", f"data/{series}.json"
        metadata = copy.deepcopy(previous[metadata_path])
        by_path = {unquote(item["path"]).lstrip("/"): copy.deepcopy(item) for item in decode(previous[data_path])}
        if len(by_path) != len(decode(previous[data_path])):
            raise ValueError("Historical image paths are duplicated")
        # 历史目录不完整时停止，不用扫描或猜测补入其他图片。
        if set(metadata["images"]) != set(by_path):
            raise ValueError("Historical metadata and public image catalog do not match")
        added = [file for file in task["files"] if file["series"] == series]
        counts[series] = len(added)
        for file in added:
            key, data, item = published_file(task, file, results[file["id"]])
            old_metadata, old_item = metadata["images"].get(key), by_path.get(key)
            if old_metadata is not None and any(old_metadata.get(field) != value for field, value in data.items()):
                raise ValueError("Frozen image metadata changed or path already exists")
            if old_item is not None and any(old_item.get(field) != value for field, value in item.items()):
                raise ValueError("Frozen image publication changed or path already exists")
            metadata["images"][key] = {**(old_metadata or {}), **data}
            by_path[key] = {**(old_item or {}), **item}
            relative = key.removeprefix(f"wallpaper/{series}/")
            line = f"{series}|{relative}|{stamp}|{tag}"
            # 从两端解析，允许历史文件名包含 |。
            matching = [row for row in timestamps.splitlines() if row.startswith(series + "|") and row.rsplit("|", 2)[0] == f"{series}|{relative}"]
            if matching and matching != [line]:
                raise ValueError("Frozen image timestamp conflicts with history")
            if not matching:
                timestamps += ("" if not timestamps or timestamps.endswith("\n") else "\n") + line + "\n"
        items = sorted(by_path.values(), key=lambda item: item["filename"])
        items.sort(key=created_timestamp, reverse=True)
        groups = {}
        for item in items:
            groups.setdefault(item["category"], []).append(item)
        index_path = f"data/{series}/index.json"
        old_index = {item["name"]: item for item in decode(previous[index_path])} if index_path in previous else {}
        categories = []
        for category, entries in groups.items():
            subcategories = {}
            for item in entries:
                if item.get("subcategory"):
                    subcategories[item["subcategory"]] = subcategories.get(item["subcategory"], 0) + 1
            index = {**old_index.get(category, {}), "id": "-".join(category.lower().split()), "name": category,
                     "count": len(entries), "thumbnail": entries[0].get("thumbnailPath") or entries[0]["path"], "file": category + ".json"}
            if subcategories:
                index["subcategories"] = [{"name": name, "count": count} for name, count in sorted(subcategories.items(), key=lambda pair: (-pair[1], pair[0]))]
            categories.append(index)
        categories.sort(key=lambda item: (-item["count"], item["name"]))
        metadata.update({"count": len(by_path), "lastUpdated": updated_at})
        files[metadata_path] = metadata
        def envelope(path, entries, **fields):
            files[path] = {**copy.deepcopy(previous.get(path, {})), "generatedAt": updated_at, "series": series,
                           "total": len(entries), "blob": encode(entries), "schema": 2, **fields}
        envelope(data_path, items, schema=1, seriesName=metadata.get("series", series), env="production")
        envelope(index_path, categories, total=len(items), categoryCount=len(categories), seriesName=metadata.get("series", series), env="production")
        envelope(f"data/{series}/latest.json", items[:40], category="latest")
        for category in {file["category"] for file in added}:
            envelope(f"data/{series}/{category}.json", groups[category], category=category)
        stats.setdefault("total", {})[series] = len(items)
        stats.setdefault("series", {})[series] = {**stats.get("series", {}).get(series, {}), "count": len(items), "categories": [item["name"] for item in categories]}
    old_release = next((item for item in stats.get("releases", []) if item.get("batchId") == task["id"]), {})
    release = {**old_release, "tag": old_release.get("tag", tag), "resourceTag": tag, "batchId": task["id"],
               "date": local_time.strftime("%Y-%m-%d"), "added": {series: counts.get(series, 0) for series in ("desktop", "mobile", "avatar")},
               "total": copy.deepcopy(old_release.get("total", stats["total"])), "publisher": task["owner"]}
    stats.update({"lastUpdated": updated_at, "releases": [release] + [item for item in stats.get("releases", []) if item.get("batchId") != task["id"]]})
    files.update({"stats.json": stats, "timestamps-backup-all.txt": timestamps})
    return files
