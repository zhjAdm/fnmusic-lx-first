"""Bounded streaming only; this module never writes an audio file."""

import asyncio
import ipaddress
import os
from pathlib import Path
import re
import shutil
import socket
import time
import uuid
from urllib.parse import urljoin, urlsplit

import httpx
from fastapi import HTTPException
from starlette.responses import RedirectResponse, Response
from .streams import ClosingStream
from .models import QUALITIES, quality_order
from .logs import event
from .lyrics import _match_candidate

BINDING_TTL = 1800
DEFAULT_MEDIA_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
STREAM_CACHE_MAX_FILES = 4
STREAM_CACHE_MAX_BYTES = 80 * 1024 * 1024
STREAM_CACHE_MAX_SINGLE = 32 * 1024 * 1024
RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)")
CONTENT_RANGE_TOTAL_RE = re.compile(r"bytes\s+\d+-\d+/(\d+)")

MEDIA_HEADERS = {
    "content-type",
    "content-length",
    "content-range",
    "accept-ranges",
    "etag",
    "last-modified",
}


class MediaResponseError(ValueError):
    """Keep response metadata for safe diagnostics, without a URL in the message."""

    def __init__(self, response, reason):
        super().__init__("Audio response rejected")
        self.response = response
        self.request = response.request
        self.reason = reason


async def public_url(url):
    value = urlsplit(url)
    if (
        value.scheme not in ("http", "https")
        or not value.hostname
        or value.username
        or value.password
    ):
        raise ValueError("Invalid public media URL")
    try:
        addresses = [ipaddress.ip_address(value.hostname)]
    except ValueError:
        resolved = await asyncio.get_running_loop().getaddrinfo(
            value.hostname,
            value.port or (443 if value.scheme == "https" else 80),
            type=socket.SOCK_STREAM,
        )
        addresses = [ipaddress.ip_address(item[4][0]) for item in resolved]
    if not addresses or any(not ip.is_global for ip in addresses):
        raise ValueError("Private media target rejected")
    return url


async def open_media(client, method, url, headers=None):
    # Validate every redirect; no official credentials are accepted by this API.
    safe = {
        k: str(v)
        for k, v in (headers or {}).items()
        if k.lower() in {"range", "user-agent", "referer", "origin", "accept"}
    }
    if not any(k.lower() == "user-agent" for k in safe):
        safe["user-agent"] = DEFAULT_MEDIA_UA
    safe["accept-encoding"] = "identity"
    for _ in range(6):
        await public_url(url)
        response = await client.send(
            client.build_request(
                method, url, headers=safe, extensions={"fnmusic_upstream": "media"}
            ),
            stream=True,
            follow_redirects=False,
        )
        if response.status_code in (301, 302, 303, 307, 308):
            location = response.headers.get("location")
            await response.aclose()
            if not location:
                raise MediaResponseError(response, "redirect_without_location")
            url = urljoin(url, location)
            continue
        if response.status_code not in (200, 206):
            await response.aclose()
            raise MediaResponseError(response, "http_status")
        content_type = response.headers.get("content-type", "").lower()
        if not (
            content_type.startswith("audio/")
            or "octet-stream" in content_type
            or "application/ogg" in content_type
        ):
            await response.aclose()
            raise MediaResponseError(response, "not_audio")
        return response
    raise MediaResponseError(response, "redirect_limit")


def _response_total_bytes(status_code, headers):
    cr = headers.get("content-range", "")
    match = CONTENT_RANGE_TOTAL_RE.fullmatch(cr.strip())
    if match:
        return int(match.group(1))
    if status_code == 200:
        cl = headers.get("content-length", "")
        if cl.isdigit():
            return int(cl)
    return 0


def _serve_cached_file(path, content_type, range_header, head):
    size = path.stat().st_size
    if size <= 0:
        return None
    start, end = 0, size - 1
    status = 200
    if range_header:
        match = RANGE_RE.fullmatch(range_header.strip())
        if not match:
            return None
        s_str, e_str = match.group(1), match.group(2)
        if not s_str and not e_str:
            return None
        if s_str:
            start = int(s_str)
            end = min(int(e_str), size - 1) if e_str else size - 1
        else:
            suffix = int(e_str)
            start = max(0, size - suffix)
            end = size - 1
        if start >= size or start > end:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
        status = 206
    length = end - start + 1
    headers = {
        "content-type": content_type or "audio/mpeg",
        "content-length": str(length),
        "accept-ranges": "bytes",
        "X-Accel-Buffering": "no",
        "Cache-Control": "no-store",
    }
    if status == 206:
        headers["content-range"] = f"bytes {start}-{end}/{size}"
    if head:
        return Response(status_code=status, headers=headers)

    async def body():
        remaining = length
        with path.open("rb") as fh:
            fh.seek(start)
            while remaining > 0:
                chunk = fh.read(min(65536, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk

    async def noop():
        return None

    return ClosingStream(body(), status_code=status, headers=headers, close=noop)


async def stream_response(response, head=False, *, cache_sink=None):
    headers = {k: v for k, v in response.headers.items() if k.lower() in MEDIA_HEADERS}
    headers.update({"X-Accel-Buffering": "no", "Cache-Control": "no-store"})
    if head:
        await response.aclose()
        return Response(status_code=response.status_code, headers=headers)
    iterator = response.aiter_bytes(65536)
    try:
        first = await anext(iterator)
    except BaseException:
        await response.aclose()
        raise

    async def body():
        sink = None
        written = 0
        expected = int(headers.get("content-length") or 0) if response.status_code == 200 else 0
        if (
            cache_sink is not None
            and response.status_code == 200
            and 0 < expected <= STREAM_CACHE_MAX_SINGLE
        ):
            try:
                sink = cache_sink.open_writer()
            except OSError:
                sink = None
        completed = False
        try:
            if sink:
                sink.write(first)
                written += len(first)
            yield first
            async for chunk in iterator:
                if sink:
                    written += len(chunk)
                    if written <= STREAM_CACHE_MAX_SINGLE:
                        sink.write(chunk)
                    else:
                        cache_sink.abort(sink)
                        sink = None
                yield chunk
            completed = True
        finally:
            await response.aclose()
            if sink:
                if completed and written == expected:
                    cache_sink.commit(sink, headers.get("content-type", "audio/mpeg"))
                else:
                    cache_sink.abort(sink)

    return ClosingStream(
        body(), status_code=response.status_code, headers=headers, close=response.aclose
    )


class _CacheSink:
    def __init__(self, media, key):
        self.media = media
        self.key = key
        self.tmp = None

    def open_writer(self):
        self.media.cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.tmp = self.media.cache_dir / f".{self.key}-{uuid.uuid4().hex}.part"
        fd = os.open(self.tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        return os.fdopen(fd, "wb")

    def commit(self, fh, content_type):
        try:
            fh.close()
            final = self.media.cache_dir / f"{self.key}.bin"
            self.tmp.replace(final)
            self.media._record_cache(self.key, final, content_type)
        except OSError:
            self.abort(fh)

    def abort(self, fh):
        try:
            fh.close()
        except OSError:
            pass
        if self.tmp:
            self.tmp.unlink(missing_ok=True)


class Media:
    def __init__(self, client, lx, official, store, config):
        self.client, self.lx, self.official, self.store, self.config = (
            client,
            lx,
            official,
            store,
            config,
        )
        self.bindings = {}
        self.cache_dir = Path(config.data_dir) / "stream-cache"
        self.cache_index = {}

    def close(self):
        if self.cache_dir.exists():
            shutil.rmtree(self.cache_dir, ignore_errors=True)
        self.cache_index.clear()

    def _cache_key(self, guid, quality):
        safe_g = re.sub(r"[^A-Za-z0-9_-]", "", str(guid or ""))[:48]
        safe_q = re.sub(r"[^A-Za-z0-9_-]", "", str(quality or "raw"))[:16]
        return f"{safe_g}-{safe_q}"

    def _record_cache(self, key, path, content_type):
        self.cache_index[key] = (time.monotonic(), path, content_type)
        self._evict_cache(keep=key)

    def _evict_cache(self, keep=None):
        entries = []
        total = 0
        for key, (ts, path, ct) in list(self.cache_index.items()):
            if not path.is_file():
                self.cache_index.pop(key, None)
                continue
            sz = path.stat().st_size
            total += sz
            entries.append((ts, key, path, sz))
        entries.sort(key=lambda item: item[0])
        while entries and (len(entries) > STREAM_CACHE_MAX_FILES or total > STREAM_CACHE_MAX_BYTES):
            _ts, key, path, sz = entries.pop(0)
            if key == keep:
                continue
            path.unlink(missing_ok=True)
            self.cache_index.pop(key, None)
            total -= sz

    def _try_cache(self, guid, quality, range_header, head):
        key = self._cache_key(guid, quality)
        entry = self.cache_index.get(key)
        if not entry:
            return None
        _ts, path, content_type = entry
        if not path.is_file():
            self.cache_index.pop(key, None)
            return None
        self.cache_index[key] = (time.monotonic(), path, content_type)
        return _serve_cached_file(path, content_type, range_header, head)

    def remember(self, user, guid, target):
        now = time.monotonic()
        self.bindings = {k: v for k, v in self.bindings.items() if v[0] > now}
        if len(self.bindings) >= 2048:
            self.bindings.pop(next(iter(self.bindings)))
        self.bindings[(user, guid)] = (now + BINDING_TTL, target)

    async def play(
        self, track, user, headers, range_header, head, *, force_proxy=False
    ):
        continuation = bool(range_header and not range_header.startswith("bytes=0-"))
        binding = self.bindings.get((user, track["guid"]))
        if continuation:
            if not binding or binding[0] <= time.monotonic():
                raise HTTPException(409, "播放资源已过期，请重新播放")
            target = binding[1]
            if "local" in target:
                result = await self.official.stream(
                    target["local"], headers, range_header, head
                )
                result.fnmusic_mode = "local"
                return result
            quality = target.get("fnmusic_quality", "")
            cached = self._try_cache(track["guid"], quality, range_header, head)
            if cached is not None:
                cached.fnmusic_mode = "proxy"
                cached.fnmusic_quality = quality
                return cached
            try:
                result = await self.deliver(
                    target, range_header, head, force_proxy=force_proxy
                )
            except (httpx.HTTPError, ValueError, OSError) as exc:
                if not quality:
                    raise HTTPException(409, "播放资源已过期，请重新播放") from exc
                # Upstream signed URL may have expired; re-resolve the same quality
                # and verify total byte length before allowing seamless resume.
                try:
                    fresh = await self.lx.resolve(
                        target.get("fnmusic_raw") or track["raw"], quality
                    )
                    result = await self.deliver(
                        fresh, range_header, head, force_proxy=True
                    )
                except (httpx.HTTPError, ValueError, OSError) as exc2:
                    raise HTTPException(409, "播放资源已过期，请重新播放") from exc2
                expected_total = int(target.get("fnmusic_total_bytes") or 0)
                actual_total = _response_total_bytes(result.status_code, result.headers)
                if expected_total and actual_total and actual_total != expected_total:
                    if hasattr(result, "aclose"):
                        await result.aclose()
                    raise HTTPException(409, "播放资源已变化，请重新播放")
                remembered = {
                    **fresh,
                    "fnmusic_quality": quality,
                    "fnmusic_total_bytes": actual_total or expected_total,
                }
                if "fnmusic_raw" in target:
                    remembered["fnmusic_raw"] = target["fnmusic_raw"]
                self.remember(user, track["guid"], remembered)
            result.fnmusic_mode = "direct" if result.status_code == 302 else "proxy"
            result.fnmusic_quality = quality
            return result
        last_error = None
        if self.official:
            try:
                local = await self.official.find_local(track, headers)
                if local:
                    result = await self.official.stream(
                        local["guid"], headers, range_header, head
                    )
                    if result.status_code not in (200, 206):
                        if hasattr(result, "aclose"):
                            await result.aclose()
                        if result.status_code in (401, 403):
                            raise HTTPException(result.status_code, "本地曲库访问被拒绝")
                        raise ValueError("Local audio unavailable")
                    self.remember(user, track["guid"], {"local": local["guid"]})
                    result.fnmusic_mode = "local"
                    return result
            except (httpx.HTTPError, ValueError, OSError, StopAsyncIteration) as exc:
                last_error = exc
                event(
                    self.config.data_dir,
                    "proxy",
                    "play.local_failed",
                    level="WARNING",
                    error=exc,
                    task=track["guid"],
                )
        result, online_error = await self._try_online_candidate(
            track,
            track,
            user,
            range_header,
            head,
            force_proxy=force_proxy,
        )
        if result is not None:
            return result
        if online_error is not None:
            last_error = online_error
        fallback = await self._fallback_other_platforms(
            track,
            user,
            range_header,
            head,
            force_proxy=force_proxy,
        )
        if fallback is not None:
            return fallback
        raise HTTPException(502, "在线音源和本地曲库均无可用资源") from last_error

    async def _try_online_candidate(
        self,
        primary_track,
        candidate,
        user,
        range_header,
        head,
        *,
        force_proxy=False,
    ):
        last_error = None
        source = candidate.get("source", "")
        is_fallback = candidate is not primary_track
        try:
            qualities = await self.lx.qualities(source)
            floor = QUALITIES.index(self.config.play_quality)
            qualities = [
                q for q in quality_order(qualities) if QUALITIES.index(q) >= floor
            ]
            for quality in qualities:
                cache_guid = candidate["guid"] if is_fallback else primary_track["guid"]
                cached = (
                    self._try_cache(cache_guid, quality, range_header, head)
                    if (force_proxy or self.config.play_mode == "proxy")
                    else None
                )
                if cached is not None:
                    binding = {
                        "url": "",
                        "fnmusic_quality": quality,
                        "fnmusic_total_bytes": _response_total_bytes(
                            cached.status_code, cached.headers
                        ),
                    }
                    if is_fallback:
                        binding["fnmusic_raw"] = candidate["raw"]
                    self.remember(user, primary_track["guid"], binding)
                    cached.fnmusic_mode = "proxy"
                    cached.fnmusic_quality = quality
                    return cached, None
                try:
                    target = await self.lx.resolve(candidate["raw"], quality)
                    sink = (
                        _CacheSink(self, self._cache_key(cache_guid, quality))
                        if (force_proxy or self.config.play_mode == "proxy")
                        else None
                    )
                    result = await self.deliver(
                        target,
                        range_header,
                        head,
                        force_proxy=force_proxy,
                        cache_sink=sink,
                    )
                    total_bytes = _response_total_bytes(
                        result.status_code, result.headers
                    )
                    binding = {
                        **target,
                        "fnmusic_quality": quality,
                        "fnmusic_total_bytes": total_bytes,
                    }
                    if is_fallback:
                        binding["fnmusic_raw"] = candidate["raw"]
                    self.remember(user, primary_track["guid"], binding)
                    result.fnmusic_mode = (
                        "direct" if result.status_code == 302 else "proxy"
                    )
                    result.fnmusic_quality = quality
                    return result, None
                except (
                    httpx.HTTPError,
                    ValueError,
                    OSError,
                    StopAsyncIteration,
                ) as exc:
                    last_error = exc
                    health = getattr(self.lx, "health", None)
                    if health and source:
                        try:
                            health.record(
                                source,
                                "resolve",
                                False,
                                0,
                                quality=quality,
                                error=f"{type(exc).__name__}: {getattr(exc, 'reason', '')}",
                            )
                        except Exception:
                            pass
                    event(
                        self.config.data_dir,
                        "proxy",
                        "play.quality_failed",
                        level="WARNING",
                        error=exc,
                        task=primary_track["guid"],
                        quality=quality,
                        source=source,
                    )
                    continue
        except (httpx.HTTPError, ValueError, OSError, RuntimeError) as exc:
            last_error = exc
            event(
                self.config.data_dir,
                "proxy",
                "play.source_failed",
                level="WARNING",
                error=exc,
                task=primary_track["guid"],
                source=source,
            )
        return None, last_error

    async def _fallback_other_platforms(
        self, track, user, range_header, head, *, force_proxy=False
    ):
        if not hasattr(self.lx, "search"):
            return None
        title = str(track.get("title") or "").strip()
        artist = str(track.get("artist") or "").strip()
        if not title or title == "未知歌曲":
            return None
        keyword = f"{title} {artist}".strip() if artist and artist != "未知歌手" else title
        failed_source = str(track.get("source") or "")
        try:
            raws = await self.lx.search(
                keyword,
                1,
                16,
                exclude_sources={failed_source} if failed_source else None,
            )
        except (httpx.HTTPError, ValueError, RuntimeError, TypeError):
            return None
        duration = int(track.get("duration") or 0)
        scored = []
        for raw in raws:
            if not isinstance(raw, dict):
                continue
            if failed_source and raw.get("source") == failed_source:
                continue
            matched = _match_candidate(raw, title, artist, duration)
            if matched is not None:
                scored.append(matched)
        scored.sort(key=lambda pair: pair[0], reverse=True)
        chosen = []
        seen_sources = set()
        for _score, candidate in scored:
            src = candidate.get("source", "")
            if not src or src in seen_sources:
                continue
            seen_sources.add(src)
            chosen.append(candidate)
            if len(chosen) >= 3:
                break
        for candidate in chosen:
            result, _err = await self._try_online_candidate(
                track,
                candidate,
                user,
                range_header,
                head,
                force_proxy=force_proxy,
            )
            if result is not None:
                event(
                    self.config.data_dir,
                    "proxy",
                    "play.platform_fallback",
                    task=track["guid"],
                    source=candidate.get("source", ""),
                    quality=getattr(result, "fnmusic_quality", ""),
                )
                return result
        return None

    async def deliver(self, target, range_header, head, *, force_proxy=False, cache_sink=None):
        url = target["url"]
        media_headers = dict(target.get("headers") or {})
        if (
            not force_proxy
            and self.config.play_mode == "direct"
            and url.startswith("https://")
            and not media_headers
        ):
            try:
                probe = await open_media(
                    self.client, "GET", url, {"range": "bytes=0-0"}
                )
                await probe.aclose()
                return RedirectResponse(
                    url,
                    status_code=302,
                    headers={
                        "Cache-Control": "no-store",
                        "Referrer-Policy": "no-referrer",
                    },
                )
            except (httpx.HTTPError, ValueError, OSError) as exc:
                event(self.config.data_dir, "proxy", "play.direct_fallback", error=exc)
        if range_header:
            media_headers["range"] = range_header
        response = await open_media(
            self.client, "HEAD" if head else "GET", url, media_headers
        )
        if (
            range_header
            and not range_header.startswith("bytes=0-")
            and response.status_code != 206
        ):
            await response.aclose()
            raise HTTPException(409, "音源不支持当前断点，请重新播放")
        return await stream_response(response, head, cache_sink=cache_sink)
