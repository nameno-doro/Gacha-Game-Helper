"""Safe local preview, hashing and cache maintenance for guide media."""
from __future__ import annotations

import hashlib
import io
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import Request, urlopen

try:
    from PIL import Image, ImageStat
except ImportError:  # pragma: no cover - optional in lightweight test installs
    Image = None
    ImageStat = None

from bili_content_gateway import BiliImage, BiliPost


class MediaValidationError(ValueError):
    pass


@dataclass
class ImageAsset:
    sha256: str
    perceptual_hash: str
    width: int
    height: int
    content_type: str
    path: Path | None = None


class GuideMediaExtractor:
    MAX_BYTES = 20 * 1024 * 1024
    MIN_WIDTH = 640
    MIN_HEIGHT = 360
    ALLOWED_HOST_SUFFIXES = ("bilibili.com", "hdslb.com", "b23.tv")

    def __init__(self, base_dir: Path | str | None = None, *, max_bytes: int = MAX_BYTES, allowed_domains: tuple[str, ...] | None = None) -> None:
        self.base_dir = Path(base_dir or Path(__file__).resolve().parent)
        self.cache_root = (self.base_dir / "cache" / "bili_guides").resolve()
        self.cache_root.mkdir(parents=True, exist_ok=True)
        self.max_bytes = max(1024, int(max_bytes))
        self.allowed_domains = allowed_domains or self.ALLOWED_HOST_SUFFIXES

    @staticmethod
    def is_safe_url(url: str, allowed_domains: tuple[str, ...] | None = None) -> bool:
        parsed = urlparse(str(url or ""))
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return False
        domains = allowed_domains or GuideMediaExtractor.ALLOWED_HOST_SUFFIXES
        host = parsed.hostname.lower().rstrip(".")
        return any(host == domain or host.endswith("." + domain) for domain in domains)

    def validate_image_bytes(self, data: bytes, *, content_type: str = "", source_url: str = "") -> ImageAsset:
        if not isinstance(data, (bytes, bytearray)) or not data:
            raise MediaValidationError("图片为空")
        if len(data) > self.max_bytes:
            raise MediaValidationError("图片超过大小上限")
        if source_url and not self.is_safe_url(source_url, self.allowed_domains):
            raise MediaValidationError("图片来源域名不在允许范围")
        if content_type and not content_type.lower().split(";", 1)[0].startswith("image/"):
            raise MediaValidationError("响应不是图片类型")
        if Image is None:
            raise MediaValidationError("未安装 Pillow，无法校验图片")
        try:
            with Image.open(io.BytesIO(data)) as image:
                image.verify()
            with Image.open(io.BytesIO(data)) as image:
                width, height = image.size
                image_format = image.format or ""
        except Exception as exc:
            raise MediaValidationError("图片文件损坏或类型伪装") from exc
        if width < self.MIN_WIDTH or height < self.MIN_HEIGHT:
            raise MediaValidationError("图片分辨率过低")
        digest = hashlib.sha256(bytes(data)).hexdigest()
        return ImageAsset(digest, self.perceptual_hash(data), width, height, content_type or f"image/{image_format.lower()}")

    @staticmethod
    def perceptual_hash(data: bytes, *, size: int = 16) -> str:
        if Image is None:
            return hashlib.sha256(data).hexdigest()[:32]
        with Image.open(io.BytesIO(data)) as image:
            gray = image.convert("L").resize((size, size))
            pixels = list(gray.getdata())
        average = sum(pixels) / max(1, len(pixels))
        bits = "".join("1" if pixel >= average else "0" for pixel in pixels)
        return f"{int(bits, 2):0{(size * size + 3) // 4}x}"

    @staticmethod
    def perceptual_distance(first: str, second: str) -> int:
        try:
            return (int(first, 16) ^ int(second, 16)).bit_count()
        except (TypeError, ValueError):
            return 10**9

    def save_image(self, data: bytes, *, source_url: str = "", content_type: str = "") -> ImageAsset:
        asset = self.validate_image_bytes(data, content_type=content_type, source_url=source_url)
        suffix = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif"}.get(asset.content_type.split(";", 1)[0].lower(), ".img")
        target = self.cache_path(asset.sha256, suffix)
        if not target.exists():
            partial = target.with_suffix(target.suffix + ".part")
            partial.write_bytes(data)
            os.replace(partial, target)
        asset.path = target
        return asset

    def cache_path(self, sha256: str, suffix: str = ".img") -> Path:
        if not re.fullmatch(r"[0-9a-f]{64}", str(sha256)):
            raise MediaValidationError("非法缓存哈希")
        suffix = suffix if re.fullmatch(r"\.[a-z0-9]{1,8}", suffix.lower()) else ".img"
        path = (self.cache_root / f"{sha256}{suffix}").resolve()
        if self.cache_root not in path.parents:
            raise MediaValidationError("缓存路径越界")
        return path

    def download_image(self, url: str, *, timeout: float = 15.0) -> ImageAsset:
        if not self.is_safe_url(url, self.allowed_domains):
            raise MediaValidationError("图片来源域名不在允许范围")
        request = Request(url, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://www.bilibili.com/"})
        with urlopen(request, timeout=timeout) as response:
            content_type = str(response.headers.get("Content-Type", ""))
            length = response.headers.get("Content-Length")
            try:
                if length and int(length) > self.max_bytes:
                    raise MediaValidationError("图片超过大小上限")
            except ValueError:
                pass
            data = response.read(self.max_bytes + 1)
        return self.save_image(data, source_url=url, content_type=content_type)

    @staticmethod
    def image_urls_from_post(post: BiliPost) -> list[BiliImage]:
        output = list(post.attachments or [])
        seen = {item.url for item in output}
        for url in re.findall(r"https?://[^\s<>\"']+", post.text):
            clean = url.rstrip("),.;，。；")
            if clean not in seen and re.search(r"\.(?:jpe?g|png|webp|gif)(?:[?#]|$)", clean, re.I):
                output.append(BiliImage(clean, source="description"))
                seen.add(clean)
        return output

    def cleanup(self, *, indexed_paths: list[str] | None = None, max_mb: int = 512, keep_hashes: set[str] | None = None) -> list[Path]:
        """Remove only indexed cache files inside the cache root.

        Unindexed files are intentionally left alone; this prevents a bad
        index from turning a cleanup action into a broad directory delete.
        """
        keep_hashes = keep_hashes or set()
        candidates: list[Path] = []
        protected: list[Path] = []
        for raw in indexed_paths or []:
            path = Path(raw)
            try:
                resolved = path.resolve()
            except OSError:
                continue
            if self.cache_root not in resolved.parents or not resolved.is_file():
                continue
            digest = resolved.name.split(".", 1)[0]
            if digest in keep_hashes:
                protected.append(resolved)
            else:
                candidates.append(resolved)
        all_files = candidates + protected
        total = sum(path.stat().st_size for path in all_files if path.exists())
        limit = max(0, int(max_mb)) * 1024 * 1024
        removed: list[Path] = []
        for path in sorted(candidates, key=lambda item: item.stat().st_atime if item.exists() else 0):
            if total <= limit:
                break
            try:
                size = path.stat().st_size
                path.unlink()
                total -= size
                removed.append(path)
            except OSError:
                continue
        # Confirmed guide assets are protected during ordinary cleanup. The
        # explicit "clear all" path passes an empty keep set and may remove
        # them after its second confirmation.
        if total > limit and not keep_hashes:
            for path in sorted(protected, key=lambda item: item.stat().st_atime if item.exists() else 0):
                if total <= limit:
                    break
                try:
                    size = path.stat().st_size
                    path.unlink()
                    total -= size
                    removed.append(path)
                except OSError:
                    continue
        return removed

    def extract_video_frames(self, video_url: str, *, duration: int | None = None, timeout: int = 45) -> list[ImageAsset]:
        """Best-effort first/last-frame extraction; never raises for ffmpeg absence."""
        if not self.is_safe_url(video_url, self.allowed_domains):
            return []
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            return []
        with tempfile.TemporaryDirectory(prefix="bili-guide-frames-") as temp_dir:
            output_pattern = str(Path(temp_dir) / "frame-%02d.jpg")
            try:
                subprocess.run(
                    [ffmpeg, "-hide_banner", "-loglevel", "error", "-user_agent", "Mozilla/5.0", "-i", video_url, "-vf", "select='eq(n,0)+eq(n,1)'", "-vsync", "vfr", output_pattern],
                    check=True,
                    capture_output=True,
                    timeout=timeout,
                )
            except (OSError, subprocess.SubprocessError):
                return []
            assets: list[ImageAsset] = []
            for path in sorted(Path(temp_dir).glob("frame-*.jpg"))[:3]:
                try:
                    assets.append(self.save_image(path.read_bytes(), content_type="image/jpeg"))
                except MediaValidationError:
                    continue
            return assets


AssetExtractor = GuideMediaExtractor
