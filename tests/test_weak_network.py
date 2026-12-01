import asyncio
import time
import wave

import httpx
import pytest
from fastapi import HTTPException
from starlette.responses import StreamingResponse
from starlette.testclient import TestClient
from test_core import RAW

from fnmusic.app import create_app
from fnmusic.config import Config
from fnmusic.media import Media
from fnmusic.store import Store
from fnmusic.transcode import Transcode


def test_carplay_playlist_list_returns_stale_snapshot_immediately_and_caches_identity(tmp_path):
    user_calls = 0

    def official(req):
        nonlocal user_calls
        if req.url.path.endswith("user/me"):
            user_calls += 1
            return httpx.Response(200, json={"code": 0, "data": {"guid": "u1"}})
        return httpx.Response(200, json={"code": 0, "data": {"list": [], "total": 0}})

    app = create_app(
        Config(data_dir=tmp_path),
        httpx.AsyncClient(base_url="http://official", transport=httpx.MockTransport(official)),
        httpx.AsyncClient(),
        httpx.AsyncClient(),
        worker=False,
    )
    with TestClient(app) as client:
        playlists = app.state.playlists
        key = playlists.discovery_key("u1", "explore")
        # Seed yesterday's snapshot
        app.state.store.save_playlist_snapshot(key, "2020-01-01", 1.0, [app.state.store.save_track(RAW)])

        async def slow_explore(user, hot):
            await asyncio.sleep(5)
            return []

        async def slow_archaeology(user, headers, api):
            await asyncio.sleep(5)
            return []

        playlists.discovery.explore = slow_explore
        playlists.discovery.archaeology = slow_archaeology
        # Seed archaeology snapshot too so neither blocks
        arch_key = playlists.discovery_key("u1", "archaeology")
        app.state.store.save_playlist_snapshot(arch_key, "2020-01-01", 1.0, [{"guid": "n1"}, {"guid": "n2"}])

        headers = {"cookie": "carplay=1"}
        started = time.monotonic()
        resp = client.get("/music/api/v1/playlist/list", headers=headers)
        elapsed = time.monotonic() - started
        assert resp.status_code == 200
        assert elapsed < 1.0
        # Calling again reuses the cached identity instead of hitting /user/me repeatedly
        resp2 = client.get("/music/api/v1/playlist/list", headers=headers)
        assert resp2.status_code == 200
        assert user_calls == 1


@pytest.mark.asyncio
async def test_hls_six_second_segments_and_lru_cleanup(tmp_path):
    sample = tmp_path / "long.wav"
    with wave.open(str(sample), "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(8000)
        # 8 seconds of silence -> should produce 2 segments with 6s target duration
        f.writeframes(b"\0\0" * 8000 * 8)
    data = sample.read_bytes()
    play_calls = 0

    class FakeMedia:
        async def play(self, *args, **kwargs):
            nonlocal play_calls
            play_calls += 1

            async def body():
                yield data

            return StreamingResponse(body(), status_code=200)

    config = Config(data_dir=tmp_path / "state")
    transcode = Transcode(FakeMedia(), config)
    track = {"guid": "b" * 32, "duration": 8000}

    m3u8 = await transcode.segment_playlist(track, "u1", {})
    assert "#EXT-X-PLAYLIST-TYPE:VOD" in m3u8
    assert "#EXT-X-ENDLIST" in m3u8
    assert "seg_000.ts" in m3u8
    assert play_calls == 1

    # Second call hits cached VOD playlist without re-transcoding
    m3u8_cached = await transcode.segment_playlist(track, "u1", {})
    assert m3u8_cached == m3u8
    assert play_calls == 1

    # Segment file is directly servable
    seg = transcode.segment_file(track["guid"], "seg_000.ts")
    assert seg.media_type == "video/mp2t"
    assert seg.path.is_file() and seg.path.stat().st_size > 0

    await transcode.stop()
    assert not (config.data_dir / "hls-cache").exists()


@pytest.mark.asyncio
async def test_proxy_stream_cache_serves_range_after_upstream_drops(tmp_path):
    store = Store(tmp_path / "s.db")
    track = store.save_track(RAW)
    payload = b"0123456789abcdef"
    upstream_hits = 0

    class FakeLX:
        async def qualities(self, source):
            return ["320k"]

        async def resolve(self, raw, quality):
            return {"url": "https://93.184.216.34/song.mp3"}

    def handle(req):
        nonlocal upstream_hits
        upstream_hits += 1
        if upstream_hits > 1:
            return httpx.Response(503)
        return httpx.Response(
            200,
            content=payload,
            headers={"content-type": "audio/mpeg", "content-length": str(len(payload))},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        media = Media(client, FakeLX(), None, store, Config(data_dir=tmp_path, play_mode="proxy"))
        first = await media.play(track, "u1", {}, None, False)
        body = b"".join([chunk async for chunk in first.body_iterator])
        assert body == payload
        assert upstream_hits == 1

        # Upstream is now broken (503), but Range resume succeeds from local LRU buffer
        resumed = await media.play(track, "u1", {}, "bytes=4-9", False)
        assert resumed.status_code == 206
        assert resumed.headers["content-range"] == "bytes 4-9/16"
        resumed_body = b"".join([chunk async for chunk in resumed.body_iterator])
        assert resumed_body == b"456789"
        assert upstream_hits == 1
        media.close()
    store.close()


@pytest.mark.asyncio
async def test_resume_re_resolves_expired_url_and_verifies_byte_length(tmp_path):
    store = Store(tmp_path / "s.db")
    track = store.save_track(RAW)
    resolve_count = 0

    class RefreshLX:
        async def qualities(self, source):
            return ["320k"]

        async def resolve(self, raw, quality):
            nonlocal resolve_count
            resolve_count += 1
            return {"url": f"https://93.184.216.34/fresh-{resolve_count}.mp3"}

    def handle_matching(req):
        if "v1.mp3" in str(req.url):
            return httpx.Response(403)
        return httpx.Response(
            206,
            content=b"456789",
            headers={"content-type": "audio/mpeg", "content-range": "bytes 4-9/16"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle_matching)) as client:
        media = Media(client, RefreshLX(), None, store, Config(data_dir=tmp_path, play_mode="proxy"))
        media.remember(
            "u1",
            track["guid"],
            {"url": "https://93.184.216.34/v1.mp3", "fnmusic_quality": "320k", "fnmusic_total_bytes": 16},
        )
        res = await media.play(track, "u1", {}, "bytes=4-9", False)
        assert res.status_code == 206
        assert b"".join([c async for c in res.body_iterator]) == b"456789"
        assert resolve_count == 1

    # Now test mismatched total byte length -> must reject with 409 safely
    def handle_mismatch(req):
        if "v1.mp3" in str(req.url):
            return httpx.Response(403)
        return httpx.Response(
            206,
            content=b"456789",
            headers={"content-type": "audio/mpeg", "content-range": "bytes 4-9/99"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle_mismatch)) as client:
        media = Media(client, RefreshLX(), None, store, Config(data_dir=tmp_path, play_mode="proxy"))
        media.remember(
            "u1",
            track["guid"],
            {"url": "https://93.184.216.34/v1.mp3", "fnmusic_quality": "320k", "fnmusic_total_bytes": 16},
        )
        with pytest.raises(HTTPException) as exc:
            await media.play(track, "u1", {}, "bytes=4-9", False)
        assert exc.value.status_code == 409
    store.close()
