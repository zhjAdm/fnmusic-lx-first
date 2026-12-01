import time
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from fnmusic.config import Config
from fnmusic.history import History
from fnmusic.insights import (
    library_health,
    listening_profile,
    probe_lossless,
    quality_upgrade_radar,
    trash_library_files,
    versions_and_duplicates,
)
from fnmusic.library import Library
from fnmusic.manager import create_manager


def _seed_library_db(library, rows):
    library.save(["/vol1/music"], False)
    db = library.connect()
    try:
        for row in rows:
            library.store_metadata(db, row, "/vol1/music", "run1")
        db.commit()
    finally:
        db.close()


def test_quality_upgrade_radar_prioritizes_played_lossy_and_excludes_lossless(tmp_path):
    config = Config(data_dir=tmp_path / "state")
    library = Library(config, validator=lambda roots: roots)
    history = History(config.data_dir)

    _seed_library_db(
        library,
        [
            {
                "path": "/vol1/music/fav_low.mp3",
                "title": "常听低码",
                "artist": "歌手A",
                "album": "专辑1",
                "genre": "Pop",
                "duration": 200000,
                "bitrate": 128,
                "sample_rate": 44100,
                "size": 3_200_000,
                "mtime_ns": 1,
            },
            {
                "path": "/vol1/music/unplayed.mp3",
                "title": "未听标准",
                "artist": "歌手B",
                "album": "专辑2",
                "genre": "Rock",
                "duration": 200000,
                "bitrate": 320,
                "sample_rate": 44100,
                "size": 8_000_000,
                "mtime_ns": 1,
            },
            {
                "path": "/vol1/music/already.mp3",
                "title": "已有无损",
                "artist": "歌手C",
                "album": "专辑3",
                "genre": "Jazz",
                "duration": 200000,
                "bitrate": 192,
                "sample_rate": 44100,
                "size": 4_800_000,
                "mtime_ns": 1,
            },
            {
                "path": "/vol1/music/already.flac",
                "title": "已有无损",
                "artist": "歌手C",
                "album": "专辑3",
                "genre": "Jazz",
                "duration": 200000,
                "bitrate": 980,
                "sample_rate": 44100,
                "size": 25_000_000,
                "mtime_ns": 1,
            },
        ],
    )
    now = time.time()
    for _ in range(5):
        history.record("u1", {"title": "常听低码", "artist": "歌手A", "style": "Pop"}, at=now)

    res = quality_upgrade_radar(library, history)
    assert res["total"] == 2
    assert res["items"][0]["title"] == "常听低码"
    assert res["items"][0]["play_count"] == 5
    assert res["items"][0]["quality_tier"] == "低码率"
    assert res["summary"]["played_candidates"] == 1
    assert res["summary"]["low_bitrate_candidates"] == 1

    only_played = quality_upgrade_radar(library, history, only_played=True)
    assert only_played["total"] == 1
    assert only_played["items"][0]["title"] == "常听低码"


def test_listening_profile_and_library_health(tmp_path):
    config = Config(data_dir=tmp_path / "state")
    library = Library(config, validator=lambda roots: roots)
    history = History(config.data_dir)

    _seed_library_db(
        library,
        [
            {
                "path": "/vol1/music/a.flac",
                "title": "Track A",
                "artist": "Artist 1",
                "album": "Album 1",
                "genre": "Rock",
                "duration": 210000,
                "bitrate": 950,
                "sample_rate": 44100,
                "size": 25_000_000,
                "mtime_ns": 1,
            },
            {
                "path": "/vol1/music/a_dup.mp3",
                "title": "Track A",
                "artist": "Artist 1",
                "album": "Album 1",
                "genre": "",
                "duration": 210000,
                "bitrate": 128,
                "sample_rate": 44100,
                "size": 3_400_000,
                "mtime_ns": 1,
            },
            {
                "path": "/vol1/music/b.mp3",
                "title": "Track B",
                "artist": "",
                "album": "",
                "genre": "",
                "duration": 8000,
                "bitrate": 128,
                "sample_rate": 44100,
                "size": 128_000,
                "mtime_ns": 1,
            },
        ],
    )
    now = time.time()
    history.record("u1", {"title": "Track A", "artist": "Artist 1", "style": "Rock"}, at=now)
    history.record("u1", {"title": "Track A", "artist": "Artist 1", "style": "Rock"}, at=now)
    history.record("u1", {"title": "Online Hit", "artist": "Artist 2", "style": "Pop"}, at=now)

    profile = listening_profile(library, history, days=30, now=now)
    assert profile["overview"]["total_plays"] == 3
    assert profile["overview"]["local_plays"] == 2
    assert profile["overview"]["online_plays"] == 1
    assert profile["top_tracks"][0]["title"] == "Track A"
    assert profile["top_tracks"][0]["is_lossless"] is True
    assert profile["top_artists"][0]["artist"] == "Artist 1"
    assert any(g["genre"] == "摇滚" for g in profile["genres"])

    health = library_health(library)
    assert health["overview"]["total_tracks"] == 3
    assert health["overview"]["lossless_count"] == 1
    assert health["overview"]["duplicate_groups"] == 1
    assert health["overview"]["reclaimable_bytes"] == 3_400_000
    assert health["metadata_gaps"]["missing_artist"]["count"] == 1
    assert health["metadata_gaps"]["missing_genre"]["count"] == 2
    assert health["metadata_gaps"]["short_or_broken"]["count"] == 1
    assert 0 <= health["score"] <= 100


@pytest.mark.asyncio
async def test_probe_lossless_returns_platform_candidates():
    class FakeLX:
        async def search(self, keyword, page=1, limit=20):
            return [
                {
                    "name": "晴天",
                    "singer": "周杰伦",
                    "albumName": "叶惠美",
                    "interval": "04:29",
                    "songmid": "tx-1",
                    "source": "tx",
                },
                {
                    "name": "晴天",
                    "singer": "周杰伦",
                    "albumName": "叶惠美",
                    "interval": "04:29",
                    "songmid": "kg-1",
                    "source": "kg",
                },
            ]

        async def qualities(self, source):
            return ["flac24bit", "flac", "320k"] if source == "tx" else ["320k", "128k"]

    found = await probe_lossless(FakeLX(), "晴天", "周杰伦", 269000)
    assert found["total"] == 1
    assert found["matches"][0]["source"] == "tx"
    assert found["matches"][0]["highest_quality"] == "flac24bit"


def test_manager_exposes_all_new_endpoints(tmp_path):
    class FakeControl:
        async def running(self):
            return False

    class FakeLX:
        async def qualities(self, source):
            return ["flac", "320k"]

        async def search(self, keyword, page=1, limit=20):
            return [
                {
                    "name": "Song",
                    "singer": "Singer",
                    "albumName": "Alb",
                    "interval": "03:20",
                    "hash": "m1",
                    "source": "kg",
                }
            ]

    config = Config(data_dir=tmp_path / "state", lx_password="pw")
    env = tmp_path / "env"
    env.write_text("")
    app = create_manager(
        config,
        env,
        control=FakeControl(),
        lx=FakeLX(),
        validate_dir=lambda p: Path(p),
    )
    admin_get = {"x-trim-isadmin": "true"}
    admin_post = {
        "x-trim-isadmin": "true",
        "x-fnmusic-request": "1",
        "content-type": "application/json",
    }
    with TestClient(app) as client:
        # State includes lyrics and source_routing
        st = client.get("/api/state", headers=admin_get)
        assert st.status_code == 200
        assert "lyrics" in st.json() and "source_routing" in st.json()

        # Lyrics settings
        r = client.post(
            "/api/lyrics/settings",
            headers=admin_post,
            json={"complete_local": True, "bilingual_mode": "merge", "include_romaji": True},
        )
        assert r.status_code == 200 and r.json()["include_romaji"] is True

        # Source health endpoints
        h = client.get("/api/health/sources", headers=admin_get)
        assert h.status_code == 200 and len(h.json()["platforms"]) == len(config.platforms)
        hs = client.post("/api/health/sources/settings", headers=admin_post, json={"auto_demote": False})
        assert hs.status_code == 200 and hs.json()["auto_demote"] is False
        hr = client.post("/api/health/sources/reset", headers=admin_post, json={})
        assert hr.status_code == 200

        # Insights endpoints
        assert client.get("/api/insights/profile?days=30", headers=admin_get).status_code == 200
        assert client.get("/api/insights/health", headers=admin_get).status_code == 200
        assert client.get("/api/insights/upgrades?only_played=true", headers=admin_get).status_code == 200
        pr = client.post(
            "/api/insights/upgrades/probe",
            headers=admin_post,
            json={"title": "Song", "artist": "Singer", "duration": 200000},
        )
        assert pr.status_code == 200 and pr.json()["total"] == 1
        assert client.get("/api/insights/versions", headers=admin_get).status_code == 200


def test_versions_and_duplicates_and_safe_trash(tmp_path):
    config = Config(data_dir=tmp_path / "state")
    library = Library(config, validator=lambda roots: roots)
    root = tmp_path / "music"
    root.mkdir()
    flac_file = root / "song.flac"
    mp3_file = root / "song.mp3"
    live_file = root / "song_live.mp3"
    outside = tmp_path / "outside.mp3"
    for f, content in [(flac_file, b"f" * 4000), (mp3_file, b"m" * 1000), (live_file, b"l" * 1200), (outside, b"x")]:
        f.write_bytes(content)

    library.save([str(root)], False)
    db = library.connect()
    try:
        for path, title, br, sz in [
            (flac_file, "我的天空", 980, 4000),
            (mp3_file, "我的天空", 320, 1000),
            (live_file, "我的天空 (Live)", 320, 1200),
        ]:
            library.store_metadata(
                db,
                {
                    "path": str(path),
                    "title": title,
                    "artist": "南征北战",
                    "album": "专辑",
                    "genre": "Pop",
                    "duration": 200000,
                    "bitrate": br,
                    "sample_rate": 44100,
                    "size": sz,
                    "mtime_ns": 1,
                },
                str(root),
                "run1",
            )
        db.commit()
    finally:
        db.close()

    res = versions_and_duplicates(library)
    assert res["total"] == 1
    grp = res["items"][0]
    assert grp["kind"] == "mixed"
    assert grp["cleanable_paths"] == [str(mp3_file)]
    assert grp["reclaimable_bytes"] == 1000
    # Live version is distinct and NOT marked cleanable
    live_entry = next(f for f in grp["files"] if f["version"] == "Live")
    assert live_entry["cleanable"] is False

    # Trash mp3_file and try outside path (must reject outside safely)
    trashed = trash_library_files(library, [str(mp3_file), str(outside)])
    assert trashed["moved_count"] == 1
    assert trashed["freed_bytes"] == 1000
    assert len(trashed["failed"]) == 1
    assert not mp3_file.exists()
    assert (root / ".fnmusic-trash" / "song.mp3").is_file()
    assert outside.exists()

    # After trashing mp3, only flac and live remain (variants, 0 cleanable)
    after = versions_and_duplicates(library)
    assert after["items"][0]["kind"] == "variants"
    assert after["items"][0]["cleanable_paths"] == []
