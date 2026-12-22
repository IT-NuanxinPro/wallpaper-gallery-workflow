"""预约图片沿用数字发布版本，资源标签和发布时统计保持冻结。"""
import base64
import re
import json
from collections import Counter
from urllib.parse import quote

from video.api import HTTPFailure
from video.publish import HeadConflict

from .catalog import release_tag


SERIES = (("desktop", "🖥️ Desktop"), ("mobile", "📱 Mobile"), ("avatar", "👤 Avatar"))


def version(tag):
    match = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)", tag)
    return tuple(map(int, match.groups())) if match else None


def read_stats(github, sha):
    blob = github.request("/contents/stats.json?ref=" + quote(sha, safe=""))
    if blob.get("encoding") != "base64":
        raise ValueError("Unexpected GitHub stats encoding")
    return json.loads(base64.b64decode(blob["content"]))


def numeric_tags(github):
    tags, page = {}, 1
    while True:
        entries = github.request(f"/tags?per_page=100&page={page}")
        tags.update((item["name"], item["commit"]["sha"]) for item in entries if version(item["name"]))
        if len(entries) < 100:
            return tags
        page += 1


def reserve_tag(github, sha):
    for _ in range(5):
        tags = numeric_tags(github)
        existing = next((tag for tag, target in tags.items() if target == sha), None)
        if existing:
            return existing, tags
        if tags:
            major, minor, patch = max(map(version, tags))
            patch += 1
            if patch >= 100:
                minor, patch = minor + 1, 0
            if minor >= 10:
                major, minor = major + 1, 0
            tag = f"v{major}.{minor}.{patch}"
        else:
            tag = "v1.0.1"
        try:
            github.request("/git/refs", "POST", {"ref": "refs/tags/" + tag, "sha": sha})
            return tag, tags
        except HTTPFailure as error:
            if error.status != 422:
                raise
    raise HeadConflict("Release version kept changing; retry publication")


def update_history(github, record):
    for _ in range(5):
        head = github.request("/git/ref/heads/" + quote(github.branch, safe=""))["object"]["sha"]
        stats = read_stats(github, head)
        entry = next((item for item in stats.get("releases", []) if item.get("batchId") == record["batchId"]), None)
        if entry is None:
            raise ValueError("Scheduled batch is missing from release history")
        updated = {**entry, **record}
        if updated == entry:
            return
        entry.update(updated)
        try:
            github.commit(head, {"stats.json": stats}, {}, "fix: normalize scheduled release " + record["tag"])
            return
        except HeadConflict:
            continue
    raise HeadConflict("Release history kept changing; retry publication")


def optional_release(github, tag):
    try:
        return github.request("/releases/tags/" + quote(tag, safe=""))
    except HTTPFailure as error:
        if error.status != 404:
            raise
        return None


def publish_release(github, task, sha):
    stats = read_stats(github, sha)
    frozen = next((item for item in stats.get("releases", []) if item.get("batchId") == task["id"]), None)
    if frozen is None:
        raise ValueError("Frozen publication has no batch statistics")
    added = {series: frozen.get("added", {}).get(series, 0) for series, _ in SERIES}
    expected = Counter(file["series"] for file in task["files"])
    total = frozen.get("total", stats["total"])
    if any(type(total.get(series)) is not int or total[series] < added[series] or added[series] != expected[series] for series, _ in SERIES):
        raise ValueError("Frozen release counts do not match the published batch")
    tag, _ = reserve_tag(github, sha)
    record = {**frozen, "tag": tag, "resourceTag": release_tag(task), "total": total, "added": added}
    update_history(github, record)
    rows = "\n".join(f"| {label} | {total[series]} | {'+' + str(added[series]) if added[series] else '-'} |" for series, label in SERIES)
    body = f"""## 📅 壁纸同步 - {frozen['date']}

### 📊 统计
| 系列 | 总数 | 本次增量 |
|------|------|----------|
{rows}

### 📝 提交信息
```
chore: 预约发布 {sum(added.values())} 张新图片
```

---
*自动发布 by GitHub Actions*"""
    existing = optional_release(github, tag)
    payload = {"name": tag, "body": body}
    if existing:
        if any(existing.get(key) != value for key, value in payload.items()):
            github.request("/releases/" + str(existing["id"]), "PATCH", payload)
        return tag
    # 迟到的旧批次可以补发布记录，但不能把较新的目录降回 Latest。
    tags = numeric_tags(github)
    latest = max((other for other in tags if other != tag), key=version, default=None)
    promote = latest is None or version(latest) < version(tag) and github.contains_ref(tags[latest], sha)
    payload.update(tag_name=tag, make_latest="legacy" if promote else "false")
    legacy = optional_release(github, release_tag(task))
    if legacy:
        github.request("/releases/" + str(legacy["id"]), "PATCH", payload)
    else:
        github.request("/releases", "POST", payload)
    return tag
