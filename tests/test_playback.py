import httpx
import pytest
from fastapi import HTTPException
from test_core import RAW

from fnmusic.config import Config
from fnmusic.media import Media, public_url
from fnmusic.media import stream_response
from fnmusic.official import Official
from fnmusic.store import Store


class FakeLX:
    async def qualities(self, source):
        return ["flac", "320k", "128k"]

    async def resolve(self, raw, quality):
        return {"url": "https://93.184.216.34/audio.mp3"}


def official_response(req):
    if req.url.path.endswith("user/me"):
        if req.headers.get("cookie") != "music-token=ok":
            return httpx.Response(401)
        return httpx.Response(200, json={"code": 0, "data": {"guid": "a"}})
    return httpx.Response(200, json={"code": 0, "data": {"list": []}})


@pytest.mark.asyncio
async def test_auth_is_fail_closed():
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(official_response), base_url="http://official"
    ) as c:
        official = Official(c, Config())
        for headers in ({}, {"cookie": "wrong"}):
            with pytest.raises(HTTPException):
                await official.user(headers)
        assert await official.user({"cookie": "music-token=ok"}) == "a"


@pytest.mark.asyncio
async def test_missing_user_identity_is_not_shared():
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(200, json={"code": 0, "data": {}})
        ),
        base_url="http://official",
    ) as c:
        with pytest.raises(HTTPException):
            await Official(c, Config()).user({"cookie": "x"})


@pytest.mark.asyncio
async def test_direct_play_does_not_write_audio(tmp_path):
    store = Store(tmp_path / "state.db")
    track = store.save_track(RAW)

    def upstream(req):
        assert "cookie" not in req.headers
        assert "authorization" not in req.headers
        return httpx.Response(
            206,
            headers={"content-type": "audio/mpeg", "content-range": "bytes 0-0/100"},
            content=b"x",
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as c:
        media = Media(c, FakeLX(), None, store, Config(download_dir=tmp_path / "music"))
        response = await media.play(track, "a", {"cookie": "secret"}, None, False)
        assert response.status_code == 302
        assert not (tmp_path / "music").exists()
        assert store.jobs("a") == []
    store.close()


@pytest.mark.asyncio
async def test_proxy_range_is_same_resource(tmp_path):
    store = Store(tmp_path / "s.db")
    track = store.save_track(RAW)
    seen = []

    def handle(req):
        seen.append(req.headers.get("range"))
        return httpx.Response(
            206,
            content=b"audio",
            headers={"content-type": "audio/mpeg", "content-range": "bytes 5-9/10"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as c:
        media = Media(c, FakeLX(), None, store, Config(play_mode="proxy"))
        with pytest.raises(HTTPException) as error:
            await media.play(track, "a", {}, "bytes=5-", False)
        assert error.value.status_code == 409
        media.remember("a", track["guid"], {"url": "https://93.184.216.34/a"})
        response = await media.play(track, "a", {}, "bytes=5-", False)
        assert response.status_code == 206
        assert b"".join([x async for x in response.body_iterator]) == b"audio"
        assert seen == ["bytes=5-"]
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("head", [False, True])
async def test_local_is_preferred_and_range_keeps_same_resource(tmp_path, head):
    store = Store(tmp_path / "s.db")
    track = store.save_track(RAW)

    class Broken(FakeLX):
        async def qualities(self, *args):
            pytest.fail("local playback must not query online sources")

    class Local:
        searches = 0
        requests = []

        async def find_local(self, *args, **kwargs):
            self.searches += 1
            return {"guid": "local"}

        async def stream(self, *args):
            from starlette.responses import Response

            self.requests.append(args)
            return Response("local-stream")

    async with httpx.AsyncClient() as c:
        media = Media(c, Broken(), Local(), store, Config())
        response = await media.play(track, "a", {}, None, head)
        assert response.body == b"local-stream"
        assert response.fnmusic_mode == "local"
        await media.play(track, "a", {}, "bytes=5-", False)
        assert media.official.searches == 1
        assert media.official.requests == [
            ("local", {}, None, head), ("local", {}, "bytes=5-", False)
        ]
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["missing", "search", "stream", "status"])
async def test_local_unavailable_falls_back_to_online(tmp_path, failure):
    from starlette.responses import Response

    calls = []

    class Local:
        async def find_local(self, *args):
            calls.append("local")
            if failure == "search":
                raise ValueError("unavailable")
            return None if failure == "missing" else {"guid": "local"}

        async def stream(self, *args):
            if failure == "stream":
                raise httpx.ReadError("unavailable")
            return Response(status_code=404)

    class Online(FakeLX):
        async def qualities(self, source):
            calls.append("online")
            return await super().qualities(source)

    store = Store(tmp_path / "s.db")
    track = store.save_track(RAW)
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, content=b"audio", headers={"content-type": "audio/mpeg"})
    )) as client:
        media = Media(client, Online(), Local(), store, Config(data_dir=tmp_path))
        response = await media.play(track, "a", {}, None, False)
        assert response.status_code == 302
        assert calls == ["local", "online"]
        assert "url" in media.bindings[("a", track["guid"])][1]
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
async def test_local_auth_failure_does_not_switch_to_online(tmp_path, status):
    from starlette.responses import Response

    class Local:
        async def find_local(self, *args):
            return {"guid": "local"}

        async def stream(self, *args):
            return Response(status_code=status)

    class Online(FakeLX):
        async def qualities(self, *args):
            pytest.fail("authentication failure must not switch to online")

    store = Store(tmp_path / "s.db")
    async with httpx.AsyncClient() as client:
        media = Media(client, Online(), Local(), store, Config(data_dir=tmp_path))
        with pytest.raises(HTTPException) as caught:
            await media.play(store.save_track(RAW), "a", {}, None, False)
        assert caught.value.status_code == status
        assert media.bindings == {}
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/a",
        "https://[::1]/",
        "https://169.254.169.254/",
        "file:///etc/passwd",
        "https://user:pass@93.184.216.34/a",
    ],
)
async def test_private_media_rejected(url):
    with pytest.raises(ValueError):
        await public_url(url)


@pytest.mark.asyncio
async def test_stream_closed_even_before_body_starts():
    class Body(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            yield b"a" * 65536
            yield b"b" * 65536

        async def aclose(self):
            self.closed = True

    upstream = Body()
    response = httpx.Response(
        200, stream=upstream, headers={"content-type": "audio/mpeg"}
    )
    result = await stream_response(response)
    await result.aclose()
    assert upstream.closed


@pytest.mark.asyncio
async def test_unavailable_play_quality_downgrades_to_declared_quality(tmp_path):
    class Limited(FakeLX):
        async def qualities(self, source):
            return ["128k"]

    s = Store(tmp_path / "s.db")
    t = s.save_track(RAW)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(
                200, content=b"x", headers={"content-type": "audio/mpeg"}
            )
        )
    ) as client:
        m = Media(client, Limited(), None, s, Config(play_quality="320k"))
        response = await m.play(t, "a", {}, None, False)
        assert response.status_code == 302
    s.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('status', [204, 403, 404, 429, 500])
async def test_media_rejection_keeps_status_and_safe_request_diagnostics(status):
    from fnmusic.media import open_media
    from fnmusic.logs import error_summary
    import json

    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(status, headers={'x-private': 'private-header'})
    )) as client:
        with pytest.raises(ValueError) as caught:
            await open_media(client, 'GET', 'https://93.184.216.34/private/audio?signature=private-key')
        detail = error_summary(caught.value)
        assert detail['http_status'] == status
        assert detail['reason'] == 'http_status'
        assert detail['upstream'] == 'media'
        assert detail['route'] == '[remote-media]'
        assert caught.value.response.is_closed
        assert 'private' not in json.dumps(detail)


@pytest.mark.asyncio
async def test_media_html_response_is_distinct_from_http_failure():
    from fnmusic.media import open_media
    from fnmusic.logs import error_summary

    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, headers={'content-type': 'text/html'}, text='private body')
    )) as client:
        with pytest.raises(ValueError) as caught:
            await open_media(client, 'GET', 'https://93.184.216.34/audio')
        detail = error_summary(caught.value)
        assert detail['http_status'] == 200 and detail['reason'] == 'not_audio'
        assert caught.value.response.is_closed


@pytest.mark.asyncio
async def test_final_play_failure_retains_safe_last_media_cause(tmp_path):
    from fnmusic.logs import error_summary

    store = Store(tmp_path / 's.db')
    track = store.save_track(RAW)
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(403)
    )) as client:
        media = Media(client, FakeLX(), None, store, Config(data_dir=tmp_path / 'data'))
        with pytest.raises(HTTPException) as caught:
            await media.play(track, 'a', {}, None, False, force_proxy=True)
        detail = error_summary(caught.value)
        assert detail['http_status'] == 502
        assert detail['cause']['http_status'] == 403
        assert detail['cause']['upstream'] == 'media'
        assert detail['cause']['reason'] == 'http_status'
    store.close()


@pytest.mark.asyncio
async def test_open_media_sets_browser_user_agent_by_default():
    from fnmusic.media import DEFAULT_MEDIA_UA, open_media

    seen = []

    def handler(req):
        seen.append(req.headers.get("user-agent"))
        return httpx.Response(200, content=b"audio", headers={"content-type": "audio/mpeg"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        r1 = await open_media(client, "GET", "https://93.184.216.34/a.mp3")
        await r1.aclose()
        r2 = await open_media(
            client, "GET", "https://93.184.216.34/b.mp3", {"User-Agent": "CustomUA/1.0"}
        )
        await r2.aclose()
    assert seen == [DEFAULT_MEDIA_UA, "CustomUA/1.0"]


@pytest.mark.asyncio
async def test_play_falls_back_to_other_platform_when_primary_returns_403(tmp_path):
    store = Store(tmp_path / "s.db")
    kw_raw = {
        "name": "下完这场雨 (Live)",
        "singer": "杨坤、王赫野",
        "albumName": "Live",
        "interval": "04:10",
        "id": "kw-123",
        "source": "kw",
    }
    track = store.save_track(kw_raw)
    resolved_sources = []

    class FallbackLX:
        async def qualities(self, source):
            return ["320k", "128k"]

        async def search(self, keyword, page=1, limit=20, *, exclude_sources=None):
            assert exclude_sources == {"kw"}
            return [
                {
                    "name": "下完这场雨 (Live)",
                    "singer": "王赫野/杨坤",
                    "albumName": "Live",
                    "interval": "04:10",
                    "songmid": "tx-456",
                    "source": "tx",
                }
            ]

        async def resolve(self, raw, quality):
            resolved_sources.append((raw["source"], quality))
            if raw["source"] == "kw":
                return {"url": "https://93.184.216.34/kw-403.mp3"}
            return {"url": "https://93.184.216.34/tx-ok.mp3"}

    def upstream(req):
        if "kw-403" in str(req.url):
            return httpx.Response(403)
        return httpx.Response(
            200,
            content=b"tx-audio-bytes",
            headers={"content-type": "audio/mpeg", "content-length": "14"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        media = Media(
            client,
            FallbackLX(),
            None,
            store,
            Config(data_dir=tmp_path / "data", play_mode="proxy", play_quality="320k"),
        )
        res = await media.play(track, "u1", {}, None, False, force_proxy=True)
        assert res.status_code == 200
        body = b"".join([chunk async for chunk in res.body_iterator])
        assert body == b"tx-audio-bytes"
        assert resolved_sources == [("kw", "320k"), ("kw", "128k"), ("tx", "320k")]
        assert media.bindings[("u1", track["guid"])][1]["fnmusic_raw"]["source"] == "tx"
        assert res.fnmusic_source == "tx"
        media.close()
    store.close()


def test_playback_matcher_rejects_loose_and_wrong_candidates():
    from fnmusic.media import _match_playback_candidate

    base = {
        "name": "一言难尽",
        "singer": "张宇",
        "albumName": "一言难尽",
        "interval": "04:05",
        "songmid": "tx-1",
        "source": "tx",
    }
    assert _match_playback_candidate(base, "一言难尽", "张宇", 245_000) is not None
    # Reject empty / generic artist when original has a known artist
    assert _match_playback_candidate({**base, "singer": "未知歌手"}, "一言难尽", "张宇", 245_000) is None
    assert _match_playback_candidate({**base, "singer": "群星"}, "一言难尽", "张宇", 245_000) is None
    # Reject substring-only artist mismatch
    assert _match_playback_candidate({**base, "singer": "张宇鹏"}, "一言难尽", "张宇", 245_000) is None
    # Reject substring-only title or variant mismatch
    assert _match_playback_candidate({**base, "name": "一言"}, "一言难尽", "张宇", 245_000) is None
    assert _match_playback_candidate({**base, "name": "一言难尽 (DJ版)"}, "一言难尽", "张宇", 245_000) is None
    assert _match_playback_candidate({**base, "name": "一言难尽 (伴奏)"}, "一言难尽", "张宇", 245_000) is None
    assert _match_playback_candidate({**base, "name": "一言难尽 (Live)"}, "一言难尽", "张宇", 245_000) is None
    # Reject duration mismatch > 10s
    assert _match_playback_candidate({**base, "interval": "02:30"}, "一言难尽", "张宇", 245_000) is None
    # Accept benign bracket metadata with same duration
    assert _match_playback_candidate({**base, "name": "一言难尽 (国语)"}, "一言难尽", "张宇", 245_000) is not None


@pytest.mark.asyncio
async def test_lx_search_interleaves_platforms_before_limit():
    from fnmusic.lx import LX

    def handler(req):
        src = req.url.params["source"]
        return httpx.Response(
            200,
            json=[
                {"name": f"{src}-1", "singer": "A", "songmid": f"{src}1", "source": src},
                {"name": f"{src}-2", "singer": "A", "songmid": f"{src}2", "source": src},
                {"name": f"{src}-3", "singer": "A", "songmid": f"{src}3", "source": src},
            ],
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://lx"
    ) as client:
        lx = LX(client, "pw", ["kg", "tx", "wy"])
        rows = await lx.search("一言难尽", 1, 4)
        assert [r["source"] for r in rows] == ["kg", "tx", "wy", "kg"]


@pytest.mark.asyncio
async def test_play_rejects_preview_or_cross_source_mismatch_and_falls_back(tmp_path):
    store = Store(tmp_path / "s.db")
    kw_raw = {
        "name": "一言难尽",
        "singer": "张宇",
        "albumName": "一言难尽",
        "interval": "04:05",
        "songmid": "kw-999",
        "source": "kw",
    }
    track = store.save_track(kw_raw)

    class MismatchLX:
        async def qualities(self, source):
            return ["320k"]

        async def search(self, keyword, page=1, limit=20, *, exclude_sources=None):
            return [
                {
                    "name": "一言难尽",
                    "singer": "张宇",
                    "albumName": "一言难尽",
                    "interval": "04:05",
                    "songmid": "tx-888",
                    "source": "tx",
                }
            ]

        async def resolve(self, raw, quality):
            if raw["source"] == "kw":
                return {
                    "url": "https://93.184.216.34/kw-preview.mp3",
                    "requestedSource": "kw",
                    "downloadSource": "wy",
                }
            return {
                "url": "https://93.184.216.34/tx-full.mp3",
                "requestedSource": "tx",
                "downloadSource": "tx",
            }

    def upstream(req):
        if "kw-preview" in str(req.url):
            # 30s preview (~480 KB) for a 245s song -> should be rejected as audio_mismatch
            return httpx.Response(
                206,
                content=b"bad",
                headers={
                    "content-type": "audio/mpeg",
                    "content-range": "bytes 0-2/480000",
                },
            )
        return httpx.Response(
            206,
            content=b"good-tx",
            headers={
                "content-type": "audio/mpeg",
                "content-range": "bytes 0-6/9800000",
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        media = Media(
            client,
            MismatchLX(),
            None,
            store,
            Config(data_dir=tmp_path / "data", play_mode="proxy", play_quality="320k"),
        )
        res = await media.play(track, "u1", {}, "bytes=0-1048575", False, force_proxy=True)
        assert res.status_code == 206
        assert res.fnmusic_source == "tx"
        assert res.fnmusic_download_source == "tx"
        body = b"".join([chunk async for chunk in res.body_iterator])
        assert body == b"good-tx"
        media.close()
    store.close()


@pytest.mark.asyncio
async def test_fallback_continuation_hits_cached_stream(tmp_path):
    store = Store(tmp_path / "s.db")
    kw_raw = {
        "name": "一言难尽",
        "singer": "张宇",
        "albumName": "一言难尽",
        "interval": "04:05",
        "songmid": "kw-1",
        "source": "kw",
    }
    track = store.save_track(kw_raw)
    upstream_hits = []

    class FallbackLX:
        async def qualities(self, source):
            return ["320k"]

        async def search(self, keyword, page=1, limit=20, *, exclude_sources=None):
            return [
                {
                    "name": "一言难尽",
                    "singer": "张宇",
                    "albumName": "一言难尽",
                    "interval": "04:05",
                    "songmid": "tx-1",
                    "source": "tx",
                }
            ]

        async def resolve(self, raw, quality):
            if raw["source"] == "kw":
                return {"url": "https://93.184.216.34/kw-fail.mp3"}
            return {"url": "https://93.184.216.34/tx-ok.mp3"}

    def upstream(req):
        upstream_hits.append(str(req.url))
        if "kw-fail" in str(req.url):
            return httpx.Response(403)
        return httpx.Response(
            200,
            content=b"0123456789",
            headers={"content-type": "audio/mpeg", "content-length": "10"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        media = Media(
            client,
            FallbackLX(),
            None,
            store,
            Config(data_dir=tmp_path / "data", play_mode="proxy", play_quality="320k"),
        )
        first = await media.play(track, "u1", {}, None, False, force_proxy=True)
        assert b"".join([c async for c in first.body_iterator]) == b"0123456789"
        # Continuation range request should be served from stream-cache using fallback cache_guid
        cont = await media.play(track, "u1", {}, "bytes=4-7", False, force_proxy=True)
        assert cont.status_code == 206
        assert cont.fnmusic_source == "tx"
        assert b"".join([c async for c in cont.body_iterator]) == b"4567"
        assert upstream_hits == [
            "https://93.184.216.34/kw-fail.mp3",
            "https://93.184.216.34/tx-ok.mp3",
        ]
        media.close()
    store.close()
