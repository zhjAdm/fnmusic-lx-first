import httpx
import pytest
from starlette.testclient import TestClient

from fnmusic.app import create_app
from fnmusic.config import Config
from fnmusic.lyrics import LyricsService, format_lyrics


def test_bilingual_lrc_merge_separate_and_original():
    raw = {
        "lyric": "[ti:Test]\n[00:10.00]Hello world\n[00:15.50]Good night",
        "tlyric": "[00:10.02]你好世界\n[00:15.50]晚安",
        "rlyric": "[00:10.00]haro warudo",
    }
    merged = format_lyrics(raw, bilingual_mode="merge", include_romaji=False)
    assert "[00:10.00]Hello world\n[00:10.00]你好世界" in merged["lyric"]
    assert "[00:15.50]Good night\n[00:15.50]晚安" in merged["lyric"]
    assert "haro warudo" not in merged["lyric"]

    with_romaji = format_lyrics(raw, bilingual_mode="merge", include_romaji=True)
    assert "[00:10.00]haro warudo" in with_romaji["lyric"]

    separate = format_lyrics(raw, bilingual_mode="separate")
    assert "你好世界" not in separate["lyric"]
    assert "你好世界" in separate["tlyric"]

    original = format_lyrics(raw, bilingual_mode="original")
    assert original["tlyric"] == "" and original["rlyric"] == ""


def test_lyrics_settings_validation(tmp_path):
    svc = LyricsService(tmp_path)
    assert svc.settings() == {
        "complete_local": True,
        "bilingual_mode": "merge",
        "include_romaji": False,
    }
    saved = svc.save_settings(False, "separate", True)
    assert saved == {
        "complete_local": False,
        "bilingual_mode": "separate",
        "include_romaji": True,
    }
    with pytest.raises(ValueError):
        svc.save_settings(True, "invalid")


def test_app_completes_missing_local_lyrics_and_preserves_existing(tmp_path):
    def official_handler(request: httpx.Request):
        path = request.url.path
        if path == "/music/api/v1/user/me":
            return httpx.Response(200, json={"code": 0, "data": {"guid": "u1"}})
        if path == "/music/api/v1/track/lyrics":
            guid = request.url.params.get("guid")
            if guid == "local-missing":
                return httpx.Response(200, json={"code": 0, "data": {"guid": guid, "lyric": ""}})
            return httpx.Response(
                200,
                json={"code": 0, "data": {"guid": guid, "lyric": "[00:01.00]Local lyric"}},
            )
        if path == "/music/api/v1/track/metadata":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "guid": "local-missing",
                        "title": "Lemon",
                        "artists": [{"name": "米津玄师"}],
                        "duration": 255000,
                    },
                },
            )
        return httpx.Response(404)

    def lx_handler(request: httpx.Request):
        if request.url.path == "/api/music/search":
            return httpx.Response(
                200,
                json=[
                    {
                        "name": "Lemon",
                        "singer": "米津玄师",
                        "albumName": "Lemon",
                        "interval": "04:15",
                        "hash": "lemon-1",
                        "source": request.url.params.get("source"),
                    }
                ],
            )
        if request.url.path == "/api/music/lyric":
            return httpx.Response(
                200,
                json={
                    "lyric": "[00:05.00]夢ならばどれほどよかったでしょう",
                    "tlyric": "[00:05.00]如果这是一场梦该有多好",
                },
            )
        return httpx.Response(404)

    config = Config(data_dir=tmp_path, lx_password="pw", platforms=["kg"])
    oc = httpx.AsyncClient(transport=httpx.MockTransport(official_handler), base_url="http://official")
    lc = httpx.AsyncClient(transport=httpx.MockTransport(lx_handler), base_url="http://lx")
    app = create_app(config, official_client=oc, lx_client=lc, worker=False)
    headers = {"cookie": "session=ok"}

    with TestClient(app) as client:
        # Local track with missing lyrics gets transparently completed & bilingual merged.
        resp = client.get("/music/api/v1/track/lyrics", params={"guid": "local-missing"}, headers=headers)
        assert resp.status_code == 200
        body = resp.json()["data"]
        assert "夢ならばどれほどよかったでしょう" in body["lyric"]
        assert "如果这是一场梦该有多好" in body["lyric"]

        # Local track that already has lyrics keeps its own lyrics.
        resp2 = client.get("/music/api/v1/track/lyrics", params={"guid": "local-has"}, headers=headers)
        assert resp2.status_code == 200
        assert resp2.json()["data"]["lyric"] == "[00:01.00]Local lyric"


def test_app_upgrades_untimed_local_lyrics_and_falls_back_if_online_untimed(tmp_path):
    def official_handler(request: httpx.Request):
        path = request.url.path
        if path == "/music/api/v1/user/me":
            return httpx.Response(200, json={"code": 0, "data": {"guid": "u1"}})
        if path == "/music/api/v1/track/lyrics":
            guid = request.url.params.get("guid")
            return httpx.Response(
                200,
                json={"code": 0, "data": {"guid": guid, "lyric": "纯文本歌词\n没有时间轴"}},
            )
        if path == "/music/api/v1/track/metadata":
            guid = request.url.params.get("guid")
            title = "TimedOnline" if guid == "untimed-upgrade" else "UntimedOnline"
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {"guid": guid, "title": title, "artists": [{"name": "歌手"}], "duration": 200000},
                },
            )
        return httpx.Response(404)

    def lx_handler(request: httpx.Request):
        if request.url.path == "/api/music/search":
            keyword = request.url.params.get("name", "")
            title = "TimedOnline" if "TimedOnline" in keyword else "UntimedOnline"
            return httpx.Response(
                200,
                json=[{"name": title, "singer": "歌手", "albumName": "A", "interval": "03:20", "hash": title, "source": "kg"}],
            )
        if request.url.path == "/api/music/lyric":
            song_info = request.read().decode()
            if "TimedOnline" in song_info:
                return httpx.Response(200, json={"lyric": "[00:02.00]可滚动在线歌词", "tlyric": "[00:02.00]翻译"})
            return httpx.Response(200, json={"lyric": "在线也是纯文本没有时间轴"})
        return httpx.Response(404)

    config = Config(data_dir=tmp_path, lx_password="pw", platforms=["kg"])
    oc = httpx.AsyncClient(transport=httpx.MockTransport(official_handler), base_url="http://official")
    lc = httpx.AsyncClient(transport=httpx.MockTransport(lx_handler), base_url="http://lx")
    app = create_app(config, official_client=oc, lx_client=lc, worker=False)
    headers = {"cookie": "session=ok"}

    with TestClient(app) as client:
        # Local untimed lyrics upgraded to online timed bilingual lyrics.
        r1 = client.get("/music/api/v1/track/lyrics", params={"guid": "untimed-upgrade"}, headers=headers)
        assert r1.status_code == 200
        assert "[00:02.00]可滚动在线歌词\n[00:02.00]翻译" in r1.json()["data"]["lyric"]

        # When online also lacks timestamps, fall back and keep local plain-text lyrics.
        r2 = client.get("/music/api/v1/track/lyrics", params={"guid": "untimed-fallback"}, headers=headers)
        assert r2.status_code == 200
        assert r2.json()["data"]["lyric"] == "纯文本歌词\n没有时间轴"


def test_non_scrolling_fake_timestamps_multi_artist_and_cross_platform_upgrade(tmp_path):
    from fnmusic.lyrics import _is_scrolling_lrc

    assert not _is_scrolling_lrc("[00:00.00]茶花开了 - 王睿卓\n茶花开了\n春风吹过\n山谷回响")
    assert not _is_scrolling_lrc("[00:00.00]第一句\n[00:00.00]第二句\n[00:00.00]第三句")
    assert _is_scrolling_lrc("[00:05.00]第一句\n[00:10.00]第二句\n[00:15.00]第三句")

    def official_handler(request: httpx.Request):
        path = request.url.path
        if path == "/music/api/v1/user/me":
            return httpx.Response(200, json={"code": 0, "data": {"guid": "u1"}})
        if path == "/music/api/v1/track/lyrics":
            guid = request.url.params.get("guid")
            if guid == "plain-text-lrc":
                return httpx.Response(
                    200,
                    text="[00:00.00]茶花开了\n第一句歌词\n第二句歌词",
                    headers={"content-type": "text/plain; charset=utf-8"},
                )
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "guid": guid,
                        "lyric": "[00:00.00]茶花开了\n第一句歌词\n第二句歌词\n第三句歌词",
                    },
                },
            )
        if path == "/music/api/v1/track/metadata":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "guid": request.url.params.get("guid"),
                        "title": "茶花开了",
                        "artists": [{"name": "歌手甲"}, {"name": "歌手乙"}],
                        "duration": 210000,
                    },
                },
            )
        return httpx.Response(404)

    def lx_handler(request: httpx.Request):
        if request.url.path == "/api/music/search":
            src = request.url.params.get("source")
            if src == "kg":
                return httpx.Response(
                    200,
                    json=[
                        {"name": "茶花开了", "singer": "歌手乙/歌手甲", "albumName": "A", "interval": "03:30", "hash": "kg-1", "source": "kg"},
                        {"name": "茶花开了", "singer": "歌手乙/歌手甲", "albumName": "A", "interval": "03:30", "hash": "kg-2", "source": "kg"},
                    ],
                )
            return httpx.Response(
                200,
                json=[
                    {"name": "茶花开了", "singer": "歌手乙 / 歌手甲", "albumName": "A", "interval": "03:30", "songmid": "tx-1", "source": "tx"},
                ],
            )
        if request.url.path == "/api/music/lyric":
            body = request.read().decode()
            if '"source": "kg"' in body or '"source":"kg"' in body:
                # First platform only has non-scrolling [00:00.00] lyrics
                return httpx.Response(200, json={"lyric": "[00:00.00]第一句\n[00:00.00]第二句"})
            return httpx.Response(
                200,
                json={"lyric": "[00:05.00]茶花开了\n[00:12.00]春风吹过山坡\n[00:20.00]花香满山谷"},
            )
        return httpx.Response(404)

    config = Config(data_dir=tmp_path, lx_password="pw", platforms=["kg", "tx"])
    oc = httpx.AsyncClient(transport=httpx.MockTransport(official_handler), base_url="http://official")
    lc = httpx.AsyncClient(transport=httpx.MockTransport(lx_handler), base_url="http://lx")
    app = create_app(config, official_client=oc, lx_client=lc, worker=False)
    headers = {"cookie": "session=ok"}

    with TestClient(app) as client:
        r = client.get("/music/api/v1/track/lyrics", params={"guid": "chahua-1"}, headers=headers)
        assert r.status_code == 200
        assert "[00:12.00]春风吹过山坡" in r.json()["data"]["lyric"]

        r_raw = client.get("/music/api/v1/track/lyrics", params={"guid": "plain-text-lrc"}, headers=headers)
        assert r_raw.status_code == 200
        assert "[00:12.00]春风吹过山坡" in r_raw.text
