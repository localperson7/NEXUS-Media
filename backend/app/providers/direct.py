import asyncio
import json
import re
import tempfile
from pathlib import Path
from typing import Optional
from urllib.parse import unquote, urljoin, urlparse

import httpx

from app.config import settings
from app.models import (
    ExportCategory,
    ExportFormat,
    ExportOption,
    MediaInspectResponse,
    MediaType,
    ResolutionOption,
)
from app.providers.base import BaseMediaProvider, ProviderError
from app.process_utils import (
    release_isolated_pgid,
    spawn_isolated_subprocess,
    terminate_process_tree,
)
from app.security import (
    MediaSecurityError,
    _extract_security_error,
    create_ssrf_safe_async_client,
    validate_and_resolve_url,
    verify_response_peer_ip,
)

PROBE_PREFIX_MAX_BYTES = 2 * 1024 * 1024  # 2 MiB bounded local prefix for safe offline ffprobe

VIDEO_EXTENSIONS = {".mp4", ".webm", ".mov", ".m4v", ".mkv", ".ogv"}
AUDIO_EXTENSIONS = {".mp3", ".wav", ".ogg", ".m4a", ".flac", ".aac", ".opus"}
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif"}


def _human_resolution_label(width: Optional[int], height: Optional[int]) -> str:
    if width and height:
        short_dim = min(width, height)
        if height in {2160, 1440, 1080, 720, 480, 360, 240, 144} and width >= height:
            suffix = " Full HD" if height == 1080 else (" HD" if height == 720 else (" 4K" if height == 2160 else ""))
            return f"{height}p{suffix} ({width}×{height})"
        return f"Исходное ({width}×{height}, {short_dim}p)"
    if height:
        return f"{height}p (Исходное)"
    return "Исходное качество источника"


class DirectMediaProvider(BaseMediaProvider):
    provider_id = "direct"
    display_name = "Прямой медиафайл"
    domains = ["Любой разрешённый HTTPS/HTTP хост с прямой ссылкой на файл"]
    supported_types = [MediaType.VIDEO, MediaType.AUDIO, MediaType.IMAGE]
    status_label = "active"
    notes = "Прямые ссылки на видео (.mp4, .webm, .mov), аудио (.mp3, .wav, .m4a) и оригинальные изображения (.jpg, .png, .webp)."

    def _detect_media_type(
        self,
        url: str,
        content_type: Optional[str] = None,
    ) -> tuple[Optional[MediaType], str]:
        parsed = urlparse(url)
        ext = Path(unquote(parsed.path)).suffix.lower()
        ct = (content_type or "").split(";")[0].strip().lower()

        if ct.startswith("image/") or ext in IMAGE_EXTENSIONS:
            inferred_ext = ext.lstrip(".") if ext in IMAGE_EXTENSIONS else ct.replace("image/", "")
            if inferred_ext == "jpeg":
                inferred_ext = "jpg"
            return MediaType.IMAGE, inferred_ext or "jpg"

        if ct.startswith("video/") or ext in VIDEO_EXTENSIONS:
            inferred_ext = ext.lstrip(".") if ext in VIDEO_EXTENSIONS else ct.replace("video/", "")
            return MediaType.VIDEO, inferred_ext or "mp4"

        if ct.startswith("audio/") or ext in AUDIO_EXTENSIONS:
            inferred_ext = ext.lstrip(".") if ext in AUDIO_EXTENSIONS else ct.replace("audio/", "")
            if inferred_ext == "mpeg":
                inferred_ext = "mp3"
            return MediaType.AUDIO, inferred_ext or "mp3"

        return None, ""

    def matches(self, url: str, content_type: Optional[str] = None) -> bool:
        media_type, _ = self._detect_media_type(url, content_type)
        return media_type is not None

    async def _download_safe_probe_prefix(self, url: str, dest_path: Path) -> bool:
        """
        Safely fetch a bounded prefix (<= 2 MiB) using the IP-pinning SSRF-safe httpx client
        with manual redirect validation and fail-closed peer-IP verification.
        Raises MediaSecurityError on any SSRF/redirect violation.
        """
        max_bytes = min(PROBE_PREFIX_MAX_BYTES, settings.max_file_size_bytes)
        current_url = validate_and_resolve_url(url)
        headers = {
            "User-Agent": "NEXUS-Media/0.2 (+https://github.com/nexus-media; media-inspector)",
            "Range": f"bytes=0-{max_bytes - 1}",
        }
        try:
            async with create_ssrf_safe_async_client(
                timeout=httpx.Timeout(10.0, connect=4.0),
                headers=headers,
            ) as client:
                for _ in range(6):
                    async with client.stream("GET", current_url) as resp:
                        verify_response_peer_ip(resp)
                        if resp.status_code in {301, 302, 303, 307, 308} and resp.headers.get("location"):
                            next_target = urljoin(current_url, resp.headers["location"])
                            current_url = validate_and_resolve_url(next_target)
                            continue
                        if resp.status_code not in {200, 206}:
                            return False
                        ct = (resp.headers.get("content-type") or "").lower()
                        # Reject playlist manifests disguised behind media extensions
                        if any(tok in ct for tok in ("mpegurl", "m3u8", "dash+xml", "text/html")):
                            return False
                        written = 0
                        with dest_path.open("wb") as fh:
                            async for chunk in resp.aiter_bytes(chunk_size=32768):
                                remaining = max_bytes - written
                                if remaining <= 0:
                                    break
                                piece = chunk[:remaining]
                                fh.write(piece)
                                written += len(piece)
                                if written >= max_bytes:
                                    break
                        return written > 0
        except MediaSecurityError:
            raise
        except httpx.HTTPError as exc:
            sec_err = _extract_security_error(exc)
            if sec_err is not None:
                raise sec_err from exc
            return False
        return False

    async def _probe_local_file(self, file_path: Path) -> dict:
        """Run ffprobe strictly offline (-protocol_whitelist file,pipe) with guaranteed timeout kill."""
        cmd = [
            "ffprobe",
            "-v",
            "error",
            "-protocol_whitelist",
            "file,pipe",
            "-show_entries",
            "format=duration,size:stream=codec_type,codec_name,width,height,r_frame_rate",
            "-of",
            "json",
            str(file_path),
        ]
        proc: Optional[asyncio.subprocess.Process] = None
        try:
            proc = await spawn_isolated_subprocess(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=12.0)
            release_isolated_pgid(proc)
            if proc.returncode == 0 and stdout:
                return json.loads(stdout.decode("utf-8", errors="replace"))
        except asyncio.CancelledError:
            await terminate_process_tree(proc, force=True)
            raise
        except asyncio.TimeoutError:
            await terminate_process_tree(proc, force=True)
        except Exception:
            await terminate_process_tree(proc, force=True)
        return {}

    async def _probe_stream(self, url: str) -> dict:
        """
        Safely probe stream metadata WITHOUT giving ffprobe network access:
        downloads a bounded prefix via the IP-pinning SSRF-safe httpx client into an isolated
        temp file and runs ffprobe strictly offline (-protocol_whitelist file,pipe).
        """
        parsed = urlparse(url)
        raw_suffix = Path(unquote(parsed.path)).suffix.lower()
        safe_suffix = raw_suffix if re.fullmatch(r"\.[a-z0-9]{1,8}", raw_suffix) else ".bin"

        settings.storage_root.mkdir(parents=True, exist_ok=True)
        tmp_path: Optional[Path] = None
        try:
            with tempfile.NamedTemporaryFile(
                prefix="probe_",
                suffix=safe_suffix,
                dir=str(settings.storage_root),
                delete=False,
            ) as tmp:
                tmp_path = Path(tmp.name)

            downloaded = await self._download_safe_probe_prefix(url, tmp_path)
            if not downloaded:
                return {}
            return await self._probe_local_file(tmp_path)
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    async def inspect(
        self,
        url: str,
        headers: Optional[httpx.Headers] = None,
    ) -> MediaInspectResponse:
        if headers is not None:
            raw_status = headers.get("x-nexus-http-status")
            if raw_status and raw_status.isdigit():
                http_status = int(raw_status)
                if http_status in {404, 410}:
                    raise ProviderError(
                        "MEDIA_UNAVAILABLE",
                        f"Файл по указанной ссылке не найден на сервере источника (HTTP {http_status}).",
                        status_code=404,
                    )
                if http_status == 403:
                    raise ProviderError(
                        "SOURCE_FORBIDDEN",
                        "Сервер источника запретил доступ к файлу (HTTP 403).",
                        status_code=403,
                    )
                if http_status == 429:
                    raise ProviderError(
                        "SOURCE_RATE_LIMITED",
                        "Сервер источника временно ограничил частоту запросов (HTTP 429). Повторите позже.",
                        status_code=429,
                    )
                if http_status >= 400:
                    raise ProviderError(
                        "MEDIA_UNAVAILABLE",
                        f"Сервер источника вернул ошибку HTTP {http_status} при проверке файла.",
                        status_code=422,
                    )

        content_type = headers.get("content-type") if headers else None
        content_length_raw = headers.get("content-length") if headers else None
        filesize = int(content_length_raw) if (content_length_raw and content_length_raw.isdigit()) else None

        if filesize and filesize > settings.max_file_size_bytes:
            max_mb = settings.max_file_size_bytes // (1024 * 1024)
            raise ProviderError(
                "LIMIT_EXCEEDED",
                f"Размер файла ({filesize // (1024 * 1024)} МБ) превышает допустимый лимит ({max_mb} МБ).",
                status_code=413,
            )

        media_type, ext = self._detect_media_type(url, content_type)
        if not media_type:
            raise ProviderError(
                "UNSUPPORTED_MEDIA",
                "Не удалось определить тип прямого медиафайла.",
            )

        parsed = urlparse(url)
        raw_name = Path(unquote(parsed.path)).stem or "media-file"
        title = raw_name.replace("_", " ").replace("-", " ").strip() or "Медиафайл"
        host_label = parsed.hostname or "Прямой источник"

        if media_type == MediaType.IMAGE:
            ext_upper = ext.upper()
            export_options = [
                ExportOption(
                    format=ExportFormat.IMAGE_ORIGINAL,
                    category=ExportCategory.IMAGE,
                    label=f"Оригинальное изображение ({ext_upper})",
                    badge="Оригинал",
                    description=f"Прямое сохранение исходного файла .{ext} без пережатия и потери качества.",
                    output_ext=ext,
                    requires_transcoding=False,
                    transcoding_note="Без перекодирования — побитовая копия исходного изображения",
                    resolutions=[],
                )
            ]
            return MediaInspectResponse(
                url=url,
                title=title,
                source_id=self.provider_id,
                source_name=f"Прямой файл ({host_label})",
                media_type=MediaType.IMAGE,
                thumbnail_url=url,
                original_ext=ext,
                filesize_approx=filesize,
                export_options=export_options,
            )

        probe_data = await self._probe_stream(url)
        fmt_info = probe_data.get("format", {})
        streams = probe_data.get("streams", [])

        duration: Optional[float] = None
        if fmt_info.get("duration"):
            try:
                duration = round(float(fmt_info["duration"]), 2)
            except (ValueError, TypeError):
                duration = None

        if duration and duration > settings.max_duration_seconds:
            raise ProviderError(
                "LIMIT_EXCEEDED",
                f"Длительность медиа ({int(duration // 60)} мин) превышает максимальный лимит ({settings.max_duration_seconds // 60} мин).",
                status_code=413,
            )

        if not filesize and fmt_info.get("size"):
            try:
                filesize = int(fmt_info["size"])
            except (ValueError, TypeError):
                pass

        if media_type == MediaType.AUDIO:
            audio_codec = next(
                (s.get("codec_name") for s in streams if s.get("codec_type") == "audio"),
                ext,
            )
            needs_transcode = ext != "mp3" or audio_codec != "mp3"
            note = (
                "Без перекодирования — исходный файл уже в формате MP3"
                if not needs_transcode
                else f"Конвертация из {ext.upper()} ({audio_codec}) в MP3 192 кбит/с через FFmpeg"
            )
            return MediaInspectResponse(
                url=url,
                title=title,
                source_id=self.provider_id,
                source_name=f"Прямое аудио ({host_label})",
                media_type=MediaType.AUDIO,
                duration_seconds=duration,
                original_ext=ext,
                filesize_approx=filesize,
                export_options=[
                    ExportOption(
                        format=ExportFormat.MP3,
                        category=ExportCategory.AUDIO_EXPORT,
                        label="Аудиоэкспорт MP3",
                        badge="Аудиоэкспорт",
                        description="Сохранение аудиодорожки в универсальном формате MP3.",
                        output_ext="mp3",
                        requires_transcoding=needs_transcode,
                        transcoding_note=note,
                        resolutions=[],
                    )
                ],
            )

        # Video inspection: use only the real probed resolution from the stream
        v_stream = next((s for s in streams if s.get("codec_type") == "video"), {})
        a_stream = next((s for s in streams if s.get("codec_type") == "audio"), {})
        width = v_stream.get("width")
        height = v_stream.get("height")
        vcodec = v_stream.get("codec_name")
        acodec = a_stream.get("codec_name")

        fps: Optional[int] = None
        r_frame_rate = v_stream.get("r_frame_rate", "")
        if "/" in str(r_frame_rate):
            num, den = str(r_frame_rate).split("/", 1)
            try:
                if float(den) > 0:
                    fps = round(float(num) / float(den))
            except ValueError:
                pass

        is_native_mp4 = ext == "mp4" and vcodec in {None, "h264", "avc1", "hevc"}
        video_note = (
            "Прямое копирование потока MP4 без перекодирования"
            if is_native_mp4
            else f"Перекодирование контейнера/потока ({ext.upper()} → MP4 H.264/AAC) через FFmpeg"
        )
        res_id = f"{height}p" if height else "source"
        res_label = _human_resolution_label(width, height)

        resolution_option = ResolutionOption(
            id=res_id,
            label=res_label,
            width=width,
            height=height,
            fps=fps,
            vcodec=vcodec,
            acodec=acodec,
            source_ext=ext,
            format_selector="direct_source",
            filesize_bytes=filesize,
            requires_transcoding=not is_native_mp4,
            requires_muxing=False,
            processing_note=video_note,
        )

        export_options = [
            ExportOption(
                format=ExportFormat.MP4,
                category=ExportCategory.VIDEO,
                label="Видео MP4",
                badge="Видео",
                description="Видеофайл в контейнере MP4 в реальном исходном разрешении файла.",
                output_ext="mp4",
                requires_transcoding=not is_native_mp4,
                transcoding_note=video_note,
                resolutions=[resolution_option],
            ),
            ExportOption(
                format=ExportFormat.MP3,
                category=ExportCategory.AUDIO_EXPORT,
                label="Аудиоэкспорт MP3",
                badge="Аудиоэкспорт",
                description="Извлечение аудиодорожки из видеофайла в формат MP3 (192 кбит/с).",
                output_ext="mp3",
                requires_transcoding=True,
                transcoding_note="Требуется извлечение и перекодирование аудиодорожки через FFmpeg (Видео → MP3)",
                resolutions=[],
            ),
        ]

        return MediaInspectResponse(
            url=url,
            title=title,
            source_id=self.provider_id,
            source_name=f"Прямой видеофайл ({host_label})",
            media_type=MediaType.VIDEO,
            duration_seconds=duration,
            original_ext=ext,
            filesize_approx=filesize,
            width=width,
            height=height,
            export_options=export_options,
        )
