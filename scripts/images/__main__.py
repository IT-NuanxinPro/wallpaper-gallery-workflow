"""python -m images：消费一个私有图片准备或到期发布任务。"""
import os
import re
import sys

from video.api import ServiceAPI
from video.publish import GitHub as Gallery

from .publish import GitHub
from .runner import run_one


def main():
    if os.environ.get("IMAGE_SCHEDULE_ENABLED") != "true":
        print("Image scheduling is disabled")
        return
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    if not run_id.isdigit():
        raise ValueError("Image consumer requires a numeric GITHUB_RUN_ID")
    workflow = os.environ.get("VIDEO_GALLERY_WORKFLOW", "")
    if not workflow:
        raise ValueError("VIDEO_GALLERY_WORKFLOW is required")
    token = os.environ.get("REPO_TOKEN", "")
    api = ServiceAPI(os.environ.get("VIDEO_API_URL"), os.environ.get("VIDEO_SERVICE_TOKEN"))
    github = GitHub(os.environ.get("VIDEO_DATA_REPOSITORY", "IT-NuanxinPro/nuanXinProPic"), token, os.environ.get("VIDEO_DATA_BRANCH", "main"))
    gallery = Gallery(os.environ.get("VIDEO_GALLERY_REPOSITORY", "IT-NuanxinPro/wallpaper-gallery"), token)
    run_one(api, github, gallery, workflow, os.environ.get("VIDEO_GALLERY_REF", "main"), run_id)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        message = re.sub(r"https?://\S+", "[remote URL]", str(error))
        print(f"Image pipeline failed: {type(error).__name__}: {message}", file=sys.stderr)
        raise SystemExit(1)
