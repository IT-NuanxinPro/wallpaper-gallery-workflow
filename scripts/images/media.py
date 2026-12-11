"""完整解码源图后生成私有衍生图；截断图不能进入已预约状态。"""
import hashlib
from pathlib import Path

from PIL import Image, ImageFile, ImageOps


def prepare_image(source, output, batch_id, file):
    source, output = Path(source), Path(output)
    raw = source.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if len(raw) != file["size"] or digest != file["sha256"]:
        raise ValueError("Source size or SHA256 differs from approved upload")
    ImageFile.LOAD_TRUNCATED_IMAGES = False
    # verify 检查容器结构，load 解码所有像素；JPEG 截断通常只在 load 时暴露。
    with Image.open(source) as image:
        image.verify()
    with Image.open(source) as image:
        format_name = image.format.lower()
        expected_format = {".jpg": "jpeg", ".jpeg": "jpeg", ".png": "png", ".webp": "webp"}.get(Path(file["name"]).suffix.lower())
        if format_name != expected_format:
            raise ValueError("Unsupported image format or original filename mismatch")
        for frame in range(getattr(image, "n_frames", 1)):
            image.seek(frame)
            image.load()
        image.seek(0)
        image = ImageOps.exif_transpose(image).convert("RGBA")
    width, height = image.size
    thresholds = ((15360, "16K", "danger"), (7680, "8K", "danger"), (5120, "5K+", "danger"),
                  (4096, "4K+", "warning"), (3840, "4K", "success"), (2048, "2K", "info"),
                  (1920, "超清", "primary"), (1280, "高清", "secondary"), (0, "标清", "secondary"))
    label, badge_type = next((label, badge_type) for minimum, label, badge_type in thresholds if max(width, height) >= minimum)
    result = {"id": file["id"], "size": len(raw), "sha256": digest, "format": format_name,
              "resolution": {"width": width, "height": height, "label": label, "type": badge_type}}
    output.mkdir(parents=True, exist_ok=True)
    limits = {"thumbnail": 350}
    if file["series"] != "avatar":
        limits["preview"] = 1920 if file["series"] == "desktop" else 1080
    for kind, limit in limits.items():
        derivative = image.copy()
        derivative.thumbnail((limit, limit), Image.Resampling.LANCZOS)
        path = output / (kind + ".webp")
        derivative.save(path, "WEBP", quality=85, method=6)
        data = path.read_bytes()
        result[kind] = {"key": f"scheduled-images/{batch_id}/{file['id']}/{kind}.webp",
                        "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    return result
