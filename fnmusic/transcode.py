"""AAC-in-ADTS HLS delivery using pipes only, with bounded concurrency."""

import asyncio
import anyio
import math
from pathlib import Path
import re
import shutil
import time

from fastapi import HTTPException
from starlette.background import BackgroundTask
from starlette.responses import FileResponse, StreamingResponse
from .streams import ClosingStream
from .tools import MediaTools, MissingTool
from .config import Config
from .logs import event

HLS_SEGMENT_SECONDS = 6
HLS_MAX_TRACKS = 5
HLS_MAX_BYTES = 64 * 1024 * 1024
GUID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
SEGMENT_RE = re.compile(r"seg_[0-9]{3,5}\.ts")


class Transcode:
    def __init__(self, media, config=None):
        self.media = media
        self.config = config or Config()
        self.tools = MediaTools(self.config)
        self.slots = asyncio.Semaphore(2)
        self.cleanups = set()
        self.hls_root = Path(self.config.data_dir) / "hls-cache"
        self.hls_locks = {}
        self.hls_access = {}

    @staticmethod
    def playlist(track):
        duration = max(1, track["duration"] / 1000)
        return (
            "#EXTM3U\n#EXT-X-VERSION:3\n"
            + f"#EXT-X-TARGETDURATION:{math.ceil(duration)}\n"
            "#EXT-X-PLAYLIST-TYPE:VOD\n#EXT-X-MEDIA-SEQUENCE:0\n"
            + f"#EXTINF:{duration:.3f},\naudio.aac\n#EXT-X-ENDLIST\n"
        )

    async def stop(self):
        for cleanup in list(self.cleanups):
            await cleanup()
        if self.hls_root.exists():
            shutil.rmtree(self.hls_root, ignore_errors=True)
        self.hls_access.clear()
        self.hls_locks.clear()

    def _evict_hls_cache(self, keep_guid=None):
        if not self.hls_root.is_dir():
            return
        entries = []
        total_bytes = 0
        for child in self.hls_root.iterdir():
            if not child.is_dir():
                continue
            size = sum(f.stat().st_size for f in child.iterdir() if f.is_file())
            total_bytes += size
            access = self.hls_access.get(child.name, child.stat().st_mtime)
            entries.append((access, child, size))
        entries.sort(key=lambda item: item[0])
        while entries and (len(entries) > HLS_MAX_TRACKS or total_bytes > HLS_MAX_BYTES):
            _access, folder, size = entries.pop(0)
            if folder.name == keep_guid:
                continue
            shutil.rmtree(folder, ignore_errors=True)
            self.hls_access.pop(folder.name, None)
            total_bytes -= size

    async def segment_playlist(self, track, user, headers, *, request_id=""):
        """Transcode into 6-second MPEG-TS HLS segments in a bounded private LRU cache."""
        guid = str(track.get("guid") or "")
        if not GUID_RE.fullmatch(guid):
            raise HTTPException(400, "无效曲目标识")
        lock = self.hls_locks.setdefault(guid, asyncio.Lock())
        async with lock:
            track_dir = self.hls_root / guid
            m3u8 = track_dir / "preset.m3u8"
            if m3u8.is_file():
                text = m3u8.read_text()
                if "#EXT-X-ENDLIST" in text:
                    self.hls_access[guid] = time.monotonic()
                    return text
            try:
                executable = await self.tools.require("ffmpeg")
            except MissingTool as exc:
                raise HTTPException(503, str(exc)) from None
            try:
                await asyncio.wait_for(self.slots.acquire(), 5)
            except TimeoutError:
                raise HTTPException(503, "转码繁忙，请稍后重试") from None
            source = None
            process = None
            feed = None
            try:
                self.hls_root.mkdir(parents=True, exist_ok=True, mode=0o700)
                if track_dir.exists():
                    shutil.rmtree(track_dir, ignore_errors=True)
                track_dir.mkdir(mode=0o700)
                source = await self.media.play(
                    track, user, headers, None, False, force_proxy=True
                )
                if not isinstance(source, StreamingResponse) or source.status_code not in (200, 206):
                    raise ValueError("No audio input for HLS segmentation")
                process = await asyncio.create_subprocess_exec(
                    executable,
                    "-nostdin",
                    "-v",
                    "error",
                    "-protocol_whitelist",
                    "pipe,file",
                    "-i",
                    "pipe:0",
                    "-vn",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "128k",
                    "-f",
                    "hls",
                    "-hls_time",
                    str(HLS_SEGMENT_SECONDS),
                    "-hls_list_size",
                    "0",
                    "-hls_playlist_type",
                    "vod",
                    "-hls_segment_type",
                    "mpegts",
                    "-hls_flags",
                    "independent_segments",
                    "-hls_segment_filename",
                    str(track_dir / "seg_%03d.ts"),
                    str(m3u8),
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.PIPE,
                )

                async def pump():
                    try:
                        async for chunk in source.body_iterator:
                            process.stdin.write(chunk)
                            await process.stdin.drain()
                    finally:
                        try:
                            process.stdin.close()
                        except Exception:
                            pass

                feed = asyncio.create_task(pump())
                _, stderr = await asyncio.wait_for(process.communicate(), 45)
                await feed
                if process.returncode or not m3u8.is_file():
                    event(
                        self.config.data_dir,
                        "proxy",
                        "play.ffmpeg_failed",
                        level="ERROR",
                        mode="hls_segment",
                        task=guid,
                        exit_code=process.returncode or -1,
                        request_id=request_id,
                    )
                    raise ValueError("HLS segmentation failed")
                text = m3u8.read_text()
                if "#EXT-X-ENDLIST" not in text:
                    raise ValueError("Incomplete HLS playlist")
                self.hls_access[guid] = time.monotonic()
                self._evict_hls_cache(keep_guid=guid)
                return text
            except BaseException:
                if feed:
                    feed.cancel()
                    await asyncio.gather(feed, return_exceptions=True)
                if process and process.returncode is None:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass
                    await process.wait()
                shutil.rmtree(track_dir, ignore_errors=True)
                raise
            finally:
                if source:
                    if hasattr(source, "aclose"):
                        await source.aclose()
                    elif hasattr(source.body_iterator, "aclose"):
                        await source.body_iterator.aclose()
                self.slots.release()

    def segment_file(self, guid, filename):
        if not GUID_RE.fullmatch(str(guid or "")) or not SEGMENT_RE.fullmatch(str(filename or "")):
            raise HTTPException(404)
        path = (self.hls_root / guid / filename).resolve()
        root = self.hls_root.resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise HTTPException(404)
        self.hls_access[guid] = time.monotonic()
        return FileResponse(
            path,
            media_type="video/mp2t",
            headers={"Cache-Control": "private, max-age=1800"},
        )

    async def audio(self, track, user, headers, *, request_id=""):
        try:
            executable = await self.tools.require("ffmpeg")
        except MissingTool as exc:
            raise HTTPException(503, str(exc)) from None
        try:
            await asyncio.wait_for(self.slots.acquire(), 1)
        except TimeoutError:
            raise HTTPException(503, "转码繁忙，请稍后重试") from None
        process = None
        feed = None
        diagnostics = None
        source = None
        cleanup_task = None

        async def finalize():
            try:
                if feed:
                    feed.cancel()
                    await asyncio.gather(feed, return_exceptions=True)
                try:
                    if process:
                        forced = process.returncode is None
                        if forced:
                            try:
                                process.kill()
                            except ProcessLookupError:
                                forced = False
                        exit_code = await process.wait()
                        if diagnostics:
                            reason = await diagnostics
                            if not forced and exit_code:
                                event(
                                    self.config.data_dir, "proxy", "play.ffmpeg_failed",
                                    level="ERROR", mode="hls", task=track["guid"],
                                    exit_code=exit_code, code=reason, request_id=request_id,
                                )
                finally:
                    if source:
                        if hasattr(source, "aclose"):
                            await source.aclose()
                        elif hasattr(source.body_iterator, "aclose"):
                            await source.body_iterator.aclose()
            finally:
                self.slots.release()
                self.cleanups.discard(cleanup)

        async def cleanup():
            nonlocal cleanup_task
            if cleanup_task is None:
                cleanup_task = asyncio.create_task(finalize())
            with anyio.CancelScope(shield=True):
                await asyncio.shield(cleanup_task)

        self.cleanups.add(cleanup)
        try:
            source = await self.media.play(
                track, user, headers, None, False, force_proxy=True
            )
            if not isinstance(source, StreamingResponse) or source.status_code not in (
                200,
                206,
            ):
                raise ValueError("No audio input for transcoding")
            process = await asyncio.create_subprocess_exec(
                executable,
                "-nostdin",
                "-v",
                "error",
                "-protocol_whitelist",
                "pipe",
                "-i",
                "pipe:0",
                "-vn",
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                "-f",
                "adts",
                "pipe:1",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )

            async def read_diagnostics():
                tail = b""
                while block := await process.stderr.read(4096):
                    tail = (tail + block)[-8192:]
                # Classify known messages without retaining FFmpeg's raw text.
                tail = tail.lower()
                for marker, code in (
                    (b"invalid data", "invalid_input"),
                    (b"error while decoding", "decode_failed"),
                    (b"error opening input", "input_open_failed"),
                    (b"error while opening encoder", "encoder_failed"),
                    (b"broken pipe", "broken_pipe"),
                ):
                    if marker in tail:
                        return code
                return "other" if tail else "no_stderr"

            async def pump():
                try:
                    async for chunk in source.body_iterator:
                        process.stdin.write(chunk)
                        await process.stdin.drain()
                finally:
                    process.stdin.close()

            diagnostics = asyncio.create_task(read_diagnostics())
            feed = asyncio.create_task(pump())
            first = await asyncio.wait_for(process.stdout.read(16384), 30)
            if not first:
                await asyncio.wait_for(process.wait(), 5)
                raise ValueError("AAC conversion failed")

            async def body():
                try:
                    yield first
                    while block := await asyncio.wait_for(
                        process.stdout.read(65536), 45
                    ):
                        yield block
                    await feed
                    if await process.wait():
                        raise ValueError("AAC conversion interrupted")
                finally:
                    await cleanup()

            return ClosingStream(
                body(),
                media_type="audio/aac",
                headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
                background=BackgroundTask(cleanup),
                close=cleanup,
            )
        except BaseException:
            await cleanup()
            raise
