"""Transparent online lyrics completion for local tracks and bilingual LRC formatting."""

import json
from pathlib import Path
import re
import time

import httpx

from .control import atomic_text
from .models import normalize, track_from_raw

BILINGUAL_MODES = {"merge", "separate", "original"}
TIMESTAMP = re.compile(r"\[(\d{1,3}):(\d{2})(?:\.(\d{1,3}))?\]")
LRC_META = re.compile(r"^\[[a-zA-Z]{2,8}:[^\]]*\]$")
ARTIST_SPLIT = re.compile(r"(?:\s*(?:feat\.?|ft\.?|vs\.?)\s*|[、,，/&+·×;；]+)", re.IGNORECASE)
GENERIC_ARTISTS = {"未知歌手", "群星", "unknown", "unknown artist", "various artists", "va"}
CACHE_TTL = 1800
CACHE_MAX = 512


def _parse_lrc_lines(text):
    headers = []
    timed = []
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        matches = list(TIMESTAMP.finditer(line))
        if not matches:
            if line.startswith("[") and line.endswith("]"):
                headers.append(line)
            continue
        lyric_text = line[matches[-1].end():].strip()
        for match in matches:
            minutes = int(match.group(1))
            seconds = int(match.group(2))
            frac = match.group(3) or "0"
            ms = int(frac.ljust(3, "0")[:3])
            total_ms = (minutes * 60 + seconds) * 1000 + ms
            tag = f"[{minutes:02d}:{seconds:02d}.{ms // 10:02d}]"
            timed.append((total_ms, tag, lyric_text))
    timed.sort(key=lambda item: item[0])
    return headers, timed


def _match_secondary(primary_ms, secondary, tolerance_ms=80):
    best = None
    best_diff = tolerance_ms + 1
    for ms, _tag, text in secondary:
        if not text:
            continue
        diff = abs(ms - primary_ms)
        if diff < best_diff:
            best_diff = diff
            best = text
    return best


def format_lyrics(data, *, bilingual_mode="merge", include_romaji=False):
    """Apply bilingual formatting to an LX or official lyrics payload without mutating files."""
    if isinstance(data, dict) and isinstance(data.get("promise"), dict):
        data = data["promise"]
    if not isinstance(data, dict):
        data = {}
    lyric = str(data.get("lyric") or "")
    tlyric = str(data.get("tlyric") or "")
    rlyric = str(data.get("rlyric") or "")

    if bilingual_mode == "original":
        return {"lyric": lyric, "tlyric": "", "rlyric": ""}
    if bilingual_mode == "separate":
        return {
            "lyric": lyric,
            "tlyric": tlyric,
            "rlyric": rlyric if include_romaji else "",
        }
    # Default: merge translation (and optional romaji) onto matching LRC timestamps.
    if not lyric or (not tlyric and not (include_romaji and rlyric)):
        return {
            "lyric": lyric,
            "tlyric": tlyric,
            "rlyric": rlyric if include_romaji else "",
        }
    headers, primary = _parse_lrc_lines(lyric)
    if not primary:
        return {
            "lyric": lyric,
            "tlyric": tlyric,
            "rlyric": rlyric if include_romaji else "",
        }
    _, translations = _parse_lrc_lines(tlyric) if tlyric else ([], [])
    _, romaji = _parse_lrc_lines(rlyric) if (include_romaji and rlyric) else ([], [])
    merged = list(headers)
    for ms, tag, text in primary:
        merged.append(f"{tag}{text}")
        if not text:
            continue
        if translations:
            trans = _match_secondary(ms, translations)
            if trans and trans != text:
                merged.append(f"{tag}{trans}")
        if romaji:
            roma = _match_secondary(ms, romaji)
            if roma and roma != text:
                merged.append(f"{tag}{roma}")
    return {
        "lyric": "\n".join(merged),
        "tlyric": tlyric,
        "rlyric": rlyric if include_romaji else "",
    }


def _extract_lyric_text(payload):
    if isinstance(payload, str):
        return payload.strip()
    if not isinstance(payload, dict):
        return ""
    data = payload.get("data") if "data" in payload else payload
    if isinstance(data, str):
        return data.strip()
    if isinstance(data, dict):
        return str(
            data.get("lyric")
            or data.get("lyrics")
            or data.get("lrc")
            or data.get("content")
            or ""
        ).strip()
    return ""


def _has_lyrics(payload):
    return bool(_extract_lyric_text(payload))


def _is_scrolling_lrc(text):
    text = str(text or "").strip()
    if not text:
        return False
    timed_lines = 0
    untimed_lines = 0
    distinct_ms = set()
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or LRC_META.fullmatch(line):
            continue
        matches = list(TIMESTAMP.finditer(line))
        if matches:
            timed_lines += 1
            for match in matches:
                minutes = int(match.group(1))
                seconds = int(match.group(2))
                frac = match.group(3) or "0"
                ms = int(frac.ljust(3, "0")[:3])
                distinct_ms.add((minutes * 60 + seconds) * 1000 + ms)
        else:
            untimed_lines += 1
    total = timed_lines + untimed_lines
    if timed_lines == 0 or not any(ms > 0 for ms in distinct_ms):
        return False
    if timed_lines * 2 < total:
        return False
    if total >= 3 and len(distinct_ms) < 2:
        return False
    return True


def _has_timed_lyrics(payload):
    return _is_scrolling_lrc(_extract_lyric_text(payload))


def _artist_tokens(artist):
    tokens = []
    for part in ARTIST_SPLIT.split(str(artist or "")):
        norm = normalize(part)
        if norm and norm not in GENERIC_ARTISTS and norm not in tokens:
            tokens.append(norm)
    return tokens


def _match_candidate(raw, title, artist, duration_ms=0):
    try:
        item = track_from_raw(raw)
    except (ValueError, TypeError, OverflowError):
        return None
    norm_title = normalize(title)
    item_title = normalize(item["title"])
    if not norm_title or not item_title:
        return None
    if item_title != norm_title and norm_title not in item_title and item_title not in norm_title:
        return None
    score = 100 if item_title == norm_title else 60
    norm_artist = normalize(artist)
    item_artist = normalize(item["artist"])
    local_tokens = _artist_tokens(artist)
    item_tokens = _artist_tokens(item["artist"])
    if local_tokens and item_tokens:
        if item_artist == norm_artist:
            score += 60
        elif set(local_tokens) == set(item_tokens):
            score += 55
        elif any(
            lt == it or lt in it or it in lt
            for lt in local_tokens
            for it in item_tokens
        ):
            score += 35
        else:
            return None
    if duration_ms and item.get("duration"):
        diff = abs(int(item["duration"]) - int(duration_ms))
        if diff <= 3000:
            score += 25
        elif diff <= 8000:
            score += 10
        elif diff > 25000:
            score -= 40
    return score, item


class LyricsService:
    def __init__(self, data_dir):
        self.data_dir = Path(data_dir)
        self.path = self.data_dir / "lyrics.json"
        self.cache = {}

    def settings(self):
        if not self.path.exists():
            return {
                "complete_local": True,
                "bilingual_mode": "merge",
                "include_romaji": False,
            }
        data = json.loads(self.path.read_text())
        if not isinstance(data, dict):
            raise ValueError("歌词设置无效，请重新保存")
        complete_local = data.get("complete_local", True)
        bilingual_mode = data.get("bilingual_mode", "merge")
        include_romaji = data.get("include_romaji", False)
        if (
            type(complete_local) is not bool
            or bilingual_mode not in BILINGUAL_MODES
            or type(include_romaji) is not bool
        ):
            raise ValueError("歌词设置无效，请重新保存")
        return {
            "complete_local": complete_local,
            "bilingual_mode": bilingual_mode,
            "include_romaji": include_romaji,
        }

    def save_settings(self, complete_local, bilingual_mode, include_romaji=False):
        if type(complete_local) is not bool:
            raise ValueError("本地歌词补全开关必须为布尔值")
        if bilingual_mode not in BILINGUAL_MODES:
            raise ValueError("双语歌词模式无效")
        if type(include_romaji) is not bool:
            raise ValueError("罗马音开关必须为布尔值")
        atomic_text(
            self.path,
            json.dumps(
                {
                    "complete_local": complete_local,
                    "bilingual_mode": bilingual_mode,
                    "include_romaji": include_romaji,
                },
                ensure_ascii=False,
            )
            + "\n",
        )
        self.cache.clear()
        return self.settings()

    def format_online(self, guid, raw_lyrics):
        prefs = self.settings()
        formatted = format_lyrics(
            raw_lyrics,
            bilingual_mode=prefs["bilingual_mode"],
            include_romaji=prefs["include_romaji"],
        )
        return {"guid": guid, **formatted}

    async def lookup_local(self, guid, info, lx, official=None, headers=None, *, require_timed=False):
        """Find online lyrics for a local track that has no lyrics or lacks LRC timestamps."""
        prefs = self.settings()
        if not prefs["complete_local"]:
            return None
        now = time.monotonic()
        cached = self.cache.get(guid)
        if cached and cached[0] > now:
            if not require_timed or _is_scrolling_lrc(cached[1]["lyric"]):
                return cached[1]
            return None
        title = str((info or {}).get("title") or "").strip()
        artist = str((info or {}).get("artist") or "").strip()
        duration = int((info or {}).get("duration") or 0)
        if (not title or title.startswith("官方曲库歌曲")) and official and headers and guid:
            try:
                meta = await official.api(
                    "GET", "/music/api/v1/track/metadata", headers, params={"guid": guid}
                )
                if isinstance(meta, dict):
                    track_meta = meta.get("track") if isinstance(meta.get("track"), dict) else meta
                    title = str(track_meta.get("title") or track_meta.get("name") or title).strip()
                    artists = track_meta.get("artists") or []
                    if artists and isinstance(artists, list):
                        artist = "、".join(
                            str(a.get("name") or "") for a in artists if isinstance(a, dict)
                        ).strip() or artist
                    elif isinstance(track_meta.get("artist"), str):
                        artist = track_meta["artist"].strip() or artist
                    elif isinstance(track_meta.get("singer"), str):
                        artist = track_meta["singer"].strip() or artist
                    duration = int(track_meta.get("duration") or duration or 0)
            except (httpx.HTTPError, ValueError, Exception):
                pass
        if not title or title.startswith("官方曲库歌曲"):
            return None
        keyword = f"{title} {artist}".strip() if artist else title
        try:
            raws = await lx.search(keyword, 1, 12)
        except (httpx.HTTPError, ValueError, RuntimeError):
            return None
        scored = []
        for raw in raws:
            matched = _match_candidate(raw, title, artist, duration)
            if matched is not None:
                scored.append(matched)
        scored.sort(key=lambda pair: pair[0], reverse=True)
        ordered = []
        seen_sources = set()
        deferred = []
        for pair in scored:
            src = pair[1].get("source", "")
            if src and src not in seen_sources:
                seen_sources.add(src)
                ordered.append(pair)
            else:
                deferred.append(pair)
        ordered.extend(deferred)
        for _score, candidate in ordered[:6]:
            try:
                data = await lx.lyric(candidate["raw"])
            except (httpx.HTTPError, ValueError):
                continue
            formatted = self.format_online(guid, data)
            lyric_text = formatted["lyric"].strip()
            if not lyric_text:
                continue
            if require_timed and not _is_scrolling_lrc(lyric_text):
                continue
            if len(self.cache) >= CACHE_MAX:
                self.cache.pop(next(iter(self.cache)))
            self.cache[guid] = (now + CACHE_TTL, formatted)
            return formatted
        return None
