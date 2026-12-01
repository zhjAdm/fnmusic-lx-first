"""Audio quality upgrade radar, personal listening profile, and library health analytics."""

from collections import Counter
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import time

import httpx

from .audio import Audio
from .health import LOSSLESS_QUALITIES, PLATFORM_NAMES
from .models import normalize, quality_order, track_from_raw
from .preferences import song_key, style_names
from .versions import version_title

BEIJING = timezone(timedelta(hours=8))
LOSSLESS_SUFFIXES = {".flac", ".wav", ".ape", ".wv", ".aif", ".aiff", ".dsf", ".dff"}
LOSSY_SUFFIXES = {".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wma", ".m4b", ".mp4"}


def _library_rows(library):
    roots = library.read()["directories"]
    if not roots or not library.database.exists():
        return []
    db = library.connect()
    try:
        return [
            dict(row)
            for row in db.execute(
                "SELECT title,artist,album,duration,path,size,genre,bitrate,sample_rate "
                "FROM audio WHERE root IN (" + ",".join("?" for _ in roots) + ") ORDER BY path",
                roots,
            )
        ]
    finally:
        db.close()


def _effective_bitrate(row):
    bitrate = int(row.get("bitrate") or 0)
    if bitrate > 0:
        return bitrate, False
    duration = int(row.get("duration") or 0)
    size = int(row.get("size") or 0)
    if duration > 0 and size > 0:
        return round(size * 8 / (duration / 1000) / 1000), True
    return 0, True


def _format_name(path):
    return Path(path).suffix[1:].upper() or "AUDIO"


def _is_lossless(path):
    return Path(path).suffix.lower() in LOSSLESS_SUFFIXES


def _aggregate_playback(history, *, days=0, now=None):
    rows = history.all_songs()
    now = time.time() if now is None else float(now)
    cutoff = now - days * 86400 if days > 0 else 0
    by_song = {}
    filtered = []
    for row in rows:
        last_at = float(row.get("last_at") or 0)
        if cutoff and last_at < cutoff:
            continue
        filtered.append(row)
        key = song_key(row)
        if not key[0]:
            continue
        cur = by_song.get(key)
        count = int(row.get("count") or 0)
        if cur is None:
            by_song[key] = {
                "title": row.get("title") or "",
                "artist": row.get("artist") or "",
                "style": row.get("style") or "",
                "count": count,
                "last_at": last_at,
                "first_at": float(row.get("first_at") or last_at),
            }
        else:
            cur["count"] += count
            cur["last_at"] = max(cur["last_at"], last_at)
            cur["first_at"] = min(cur["first_at"], float(row.get("first_at") or last_at))
            if not cur["style"] and row.get("style"):
                cur["style"] = row["style"]
    return filtered, by_song


def quality_upgrade_radar(library, history, q="", page=1, size=25, only_played=False):
    """Find lossy local tracks without a local lossless counterpart, prioritized by play frequency."""
    if (
        not isinstance(q, str)
        or len(q) > 200
        or type(page) is not int
        or not 1 <= page <= 1000000
        or type(size) is not int
        or not 1 <= size <= 100
        or type(only_played) is not bool
    ):
        raise ValueError("音质升舱查询参数无效")

    rows = _library_rows(library)
    _, playback = _aggregate_playback(history, days=0)
    lossless_keys = set()
    for row in rows:
        if _is_lossless(row["path"]):
            lossless_keys.add(song_key(row))

    candidates = []
    played_lossy_count = 0
    low_bitrate_count = 0
    keyword = normalize(q)

    for row in rows:
        suffix = Path(row["path"]).suffix.lower()
        if suffix not in LOSSY_SUFFIXES:
            continue
        key = song_key(row)
        if key in lossless_keys:
            continue
        bitrate, estimated = _effective_bitrate(row)
        stats = playback.get(key) or {}
        play_count = int(stats.get("count") or 0)
        last_played_at = float(stats.get("last_at") or 0)
        if play_count > 0:
            played_lossy_count += 1
        if 0 < bitrate < 256:
            low_bitrate_count += 1
        if only_played and play_count <= 0:
            continue
        if keyword and keyword not in normalize(
            f"{row['title']} {row['artist']} {row['album']} {row['path']}"
        ):
            continue
        tier = (
            "低码率"
            if 0 < bitrate < 192
            else "标准有损"
            if 0 < bitrate < 300
            else "高码率有损"
        )
        priority = play_count * 100 + max(0, 320 - (bitrate or 128))
        candidates.append({
            "title": row["title"],
            "artist": row["artist"],
            "album": row["album"],
            "duration": row["duration"],
            "path": row["path"],
            "size": row["size"],
            "format": _format_name(row["path"]),
            "bitrate": bitrate,
            "bitrate_estimated": estimated,
            "quality_tier": tier,
            "play_count": play_count,
            "last_played_at": last_played_at,
            "priority": priority,
        })

    candidates.sort(
        key=lambda item: (
            -item["play_count"],
            item["bitrate"] if item["bitrate"] > 0 else 9999,
            normalize(item["title"]),
        )
    )
    total = len(candidates)
    start = (page - 1) * size
    return {
        "items": candidates[start : start + size],
        "total": total,
        "page": page,
        "size": size,
        "summary": {
            "total_candidates": total,
            "played_candidates": played_lossy_count,
            "low_bitrate_candidates": low_bitrate_count,
        },
    }


async def probe_lossless(lx, title, artist, duration_ms=0):
    """Probe LX sources for lossless candidates matching a local track (read-only)."""
    title = str(title or "").strip()
    artist = str(artist or "").strip()
    if not title:
        raise ValueError("缺少歌曲名称")
    keyword = f"{title} {artist}".strip() if artist else title
    raws = await lx.search(keyword, 1, 20)

    norm_title = normalize(title)
    norm_artist = normalize(artist)
    qualities_cache = {}
    matches = []

    for raw in raws:
        try:
            item = track_from_raw(raw)
        except (ValueError, TypeError, OverflowError):
            continue
        if normalize(item["title"]) != norm_title:
            continue
        if norm_artist and norm_artist not in normalize(item["artist"]) and normalize(item["artist"]) not in norm_artist:
            continue
        if duration_ms and item.get("duration") and abs(item["duration"] - int(duration_ms)) > 8000:
            continue
        source = item["source"]
        if source not in qualities_cache:
            try:
                qualities_cache[source] = await lx.qualities(source)
            except (httpx.HTTPError, ValueError):
                qualities_cache[source] = []
        lossless = [q for q in quality_order(qualities_cache[source]) if q in LOSSLESS_QUALITIES]
        if not lossless:
            continue
        matches.append({
            "guid": item["guid"],
            "source": source,
            "source_name": PLATFORM_NAMES.get(source, source.upper()),
            "title": item["title"],
            "artist": item["artist"],
            "album": item["album"],
            "duration": item["duration"],
            "qualities": lossless,
            "highest_quality": lossless[0],
            "raw": item["raw"],
        })

    # Deduplicate by source, keeping the first best match per platform.
    deduped = []
    seen_sources = set()
    for match in matches:
        if match["source"] in seen_sources:
            continue
        seen_sources.add(match["source"])
        deduped.append(match)
    return {"matches": deduped, "total": len(deduped)}


async def download_lossless(config, lx, client, candidate, *, base_download_dir=None):
    """Download a verified lossless upgrade into a dedicated upgrade subfolder without touching original files."""
    if not isinstance(candidate, dict) or not isinstance(candidate.get("raw"), dict):
        raise ValueError("缺少有效的升舱候选曲目")
    track = track_from_raw(candidate["raw"])
    qualities = candidate.get("qualities")
    if not isinstance(qualities, list) or not qualities:
        qualities = [q for q in await lx.qualities(track["source"]) if q in LOSSLESS_QUALITIES]
    else:
        qualities = [q for q in quality_order(qualities) if q in LOSSLESS_QUALITIES]
    if not qualities:
        raise ValueError("该音源暂不支持无损音质")

    target_root = Path(base_download_dir or config.download_dir) / "upgrade"
    upgrade_config = replace(config, download_dir=target_root)
    audio = Audio(client, lx, upgrade_config)

    last_error = None
    for quality in qualities:
        try:
            saved = await audio.download(track, quality)
            return {
                "path": str(saved),
                "quality": quality,
                "title": track["title"],
                "artist": track["artist"],
                "source": track["source"],
            }
        except (httpx.HTTPError, ValueError, OSError) as exc:
            last_error = exc
            continue
    raise ValueError("无损资源下载或校验失败，请尝试其他平台") from last_error


def listening_profile(library, history, days=30, *, now=None):
    """Build a personal listening profile by combining playback.db with the local index."""
    if type(days) is not int or days not in {7, 30, 90, 365, 0}:
        raise ValueError("统计周期仅支持 7、30、90、365 天或全部")

    rows = _library_rows(library)
    local_keys = {song_key(r) for r in rows if song_key(r)[0]}
    local_lossless = {song_key(r) for r in rows if _is_lossless(r["path"])}
    local_genre_by_key = {}
    for row in rows:
        key = song_key(row)
        if key[0] and row.get("genre") and key not in local_genre_by_key:
            local_genre_by_key[key] = row["genre"]

    filtered, by_song = _aggregate_playback(history, days=days, now=now)
    _, all_time = _aggregate_playback(history, days=0, now=now)

    total_plays = sum(item["count"] for item in by_song.values())
    local_plays = 0
    online_plays = 0
    artist_counts = Counter()
    genre_counts = Counter()
    period_counts = Counter({"凌晨": 0, "上午": 0, "下午": 0, "夜晚": 0})

    for key, item in by_song.items():
        count = item["count"]
        if key in local_keys:
            local_plays += count
        else:
            online_plays += count
        if item["artist"]:
            artist_counts[item["artist"]] += count
        style_text = item["style"] or local_genre_by_key.get(key, "")
        for style in style_names(style_text):
            genre_counts[style] += count

    for row in filtered:
        ts = float(row.get("last_at") or 0)
        if ts <= 0:
            continue
        hour = datetime.fromtimestamp(ts, BEIJING).hour
        weight = max(1, int(row.get("count") or 1))
        if hour < 6:
            period_counts["凌晨"] += weight
        elif hour < 12:
            period_counts["上午"] += weight
        elif hour < 18:
            period_counts["下午"] += weight
        else:
            period_counts["夜晚"] += weight

    top_tracks = sorted(
        by_song.items(),
        key=lambda pair: (-pair[1]["count"], -pair[1]["last_at"], pair[1]["title"]),
    )[:10]
    top_artists = [
        {"artist": artist, "plays": count}
        for artist, count in artist_counts.most_common(10)
    ]
    top_genres = [
        {"genre": genre, "plays": count}
        for genre, count in genre_counts.most_common(8)
    ]

    heard_local = len(local_keys & set(all_time.keys()))
    unheard_local = max(0, len(local_keys) - heard_local)
    dust_rate = round(unheard_local * 100 / len(local_keys), 1) if local_keys else 0.0
    local_ratio = round(local_plays * 100 / total_plays, 1) if total_plays else 0.0

    return {
        "days": days,
        "overview": {
            "total_plays": total_plays,
            "unique_tracks": len(by_song),
            "unique_artists": len(artist_counts),
            "local_plays": local_plays,
            "online_plays": online_plays,
            "local_ratio": local_ratio,
            "library_total": len(local_keys),
            "library_heard": heard_local,
            "library_unheard": unheard_local,
            "dust_rate": dust_rate,
        },
        "top_artists": top_artists,
        "top_tracks": [
            {
                "title": item["title"],
                "artist": item["artist"],
                "plays": item["count"],
                "last_at": item["last_at"],
                "in_library": key in local_keys,
                "is_lossless": key in local_lossless,
            }
            for key, item in top_tracks
        ],
        "genres": top_genres,
        "time_periods": [
            {"label": label, "plays": period_counts[label]}
            for label in ("凌晨", "上午", "下午", "夜晚")
        ],
    }


def library_health(library):
    """Read-only audit of the local music index: lossless ratio, duplicates, and metadata gaps."""
    rows = _library_rows(library)
    total = len(rows)
    total_bytes = sum(int(r.get("size") or 0) for r in rows)
    lossless_count = 0
    lossy_count = 0
    format_counts = Counter()

    missing_artist = []
    missing_album = []
    missing_genre = []
    short_or_broken = []
    groups = {}

    for row in rows:
        fmt = _format_name(row["path"])
        format_counts[fmt] += 1
        is_ll = _is_lossless(row["path"])
        if is_ll:
            lossless_count += 1
        else:
            lossy_count += 1

        artist = str(row.get("artist") or "").strip()
        album = str(row.get("album") or "").strip()
        genre = str(row.get("genre") or "").strip()
        duration = int(row.get("duration") or 0)

        if not artist or normalize(artist) in {"未知歌手", "unknown"}:
            missing_artist.append(row)
        if not album or normalize(album) in {"未知专辑", "unknown"}:
            missing_album.append(row)
        if not genre:
            missing_genre.append(row)
        if duration <= 0 or duration < 15000:
            short_or_broken.append(row)

        base_title, label = version_title(row["title"])
        key = (normalize(base_title), normalize(artist), label)
        if key[0] and key[1] and key[1] not in {"未知歌手", "unknown"}:
            groups.setdefault(key, []).append(
                {
                    "title": row["title"],
                    "artist": row["artist"],
                    "album": row["album"],
                    "path": row["path"],
                    "size": int(row.get("size") or 0),
                    "format": fmt,
                    "is_lossless": is_ll,
                }
            )

    duplicate_groups = []
    reclaimable_bytes = 0
    duplicate_files = 0
    for (_t, _a, label), files in groups.items():
        if len(files) < 2:
            continue
        files_sorted = sorted(files, key=lambda f: (not f["is_lossless"], -f["size"], f["path"]))
        keeper = files_sorted[0]
        extras = files_sorted[1:]
        savings = sum(f["size"] for f in extras)
        reclaimable_bytes += savings
        duplicate_files += len(extras)
        has_mixed = any(f["is_lossless"] for f in files) and any(not f["is_lossless"] for f in files)
        duplicate_groups.append({
            "title": keeper["title"],
            "artist": keeper["artist"],
            "version": label,
            "kind": "无损与有损共存" if has_mixed else "同版本重复文件",
            "count": len(files),
            "reclaimable_bytes": savings,
            "files": files_sorted,
        })
    duplicate_groups.sort(key=lambda g: (-g["reclaimable_bytes"], -g["count"], g["title"]))

    lossless_ratio = round(lossless_count * 100 / total, 1) if total else 0.0
    if total == 0:
        score = 0
    else:
        meta_complete = (
            (total - len(missing_artist))
            + (total - len(missing_album))
            + (total - len(missing_genre))
        ) / (3 * total)
        dup_penalty = min(1.0, duplicate_files / total)
        broken_penalty = min(1.0, len(short_or_broken) / total)
        score = round(
            max(
                0,
                min(
                    100,
                    (lossless_count / total) * 40
                    + meta_complete * 40
                    + (1 - dup_penalty) * 15
                    + (1 - broken_penalty) * 5,
                ),
            )
        )

    def sample(items):
        return [
            {
                "title": r["title"],
                "artist": r["artist"],
                "album": r["album"],
                "duration": r["duration"],
                "path": r["path"],
            }
            for r in items[:8]
        ]

    return {
        "score": score,
        "overview": {
            "total_tracks": total,
            "total_bytes": total_bytes,
            "lossless_count": lossless_count,
            "lossy_count": lossy_count,
            "lossless_ratio": lossless_ratio,
            "duplicate_groups": len(duplicate_groups),
            "duplicate_files": duplicate_files,
            "reclaimable_bytes": reclaimable_bytes,
        },
        "formats": [
            {"format": fmt, "count": count}
            for fmt, count in format_counts.most_common(10)
        ],
        "duplicates": duplicate_groups[:20],
        "metadata_gaps": {
            "missing_artist": {"count": len(missing_artist), "samples": sample(missing_artist)},
            "missing_album": {"count": len(missing_album), "samples": sample(missing_album)},
            "missing_genre": {"count": len(missing_genre), "samples": sample(missing_genre)},
            "short_or_broken": {"count": len(short_or_broken), "samples": sample(short_or_broken)},
        },
    }
