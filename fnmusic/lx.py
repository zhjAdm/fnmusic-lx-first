"""Small client for the pinned lxserver v2.1.2 HTTP contracts."""

import asyncio
import anyio
from pathlib import Path
from itertools import zip_longest
import time

import httpx

from .models import quality_order
from .preferences import style_names
from .ranking import quality_rank


class LX:
    def __init__(self, client, password, platforms, *, health=None):
        self.client, self.platforms = client, platforms
        self.health = health
        self.client.headers["x-frontend-auth"] = password

    def _record(self, source, op, started, ok, quality="", error=None):
        if not self.health or not source:
            return
        try:
            latency_ms = (time.monotonic() - started) * 1000
            err = "" if error is None else f"{type(error).__name__}: {error}"
            self.health.record(source, op, ok, latency_ms, quality=quality, error=err)
        except Exception:
            pass

    def _route(self, platforms):
        if not self.health:
            return list(platforms), []
        try:
            return self.health.route(list(platforms))
        except Exception:
            return list(platforms), []

    async def call(self, method, path, **kwargs):
        response = await self.client.request(
            method, path, extensions={"fnmusic_upstream": "lx"}, **kwargs
        )
        response.raise_for_status()
        return response.json()

    async def search(self, keyword, page=1, limit=20, *, exclude_sources=None):
        excluded = set(exclude_sources or ())
        async def one(source):
            started = time.monotonic()
            try:
                data = await self.call(
                    "GET",
                    "/api/music/search",
                    params={
                        "name": keyword,
                        "source": source,
                        "page": page,
                        "pages": 1,
                        "limit": limit,
                    },
                )
                if not isinstance(data, list):
                    raise ValueError("LX search protocol mismatch")
                rows = [
                    dict(row, source=row.get("source") or source)
                    for row in data
                    if isinstance(row, dict)
                ]
                self._record(source, "search", started, True)
                return rows
            except Exception as exc:
                self._record(source, "search", started, False, error=exc)
                raise

        platforms = [p for p in self.platforms if p not in excluded]
        if not platforms:
            return []
        primary, demoted = self._route(platforms)
        groups = await asyncio.gather(
            *(one(p) for p in primary), return_exceptions=True
        )
        successes = [g for g in groups if isinstance(g, list)]
        rows = [
            row
            for batch in zip_longest(*successes)
            for row in batch
            if row is not None
        ]
        if demoted and not rows:
            fallback_groups = await asyncio.gather(
                *(one(p) for p in demoted), return_exceptions=True
            )
            groups = list(groups) + list(fallback_groups)
            successes = [g for g in groups if isinstance(g, list)]
            rows = [
                row
                for batch in zip_longest(*successes)
                for row in batch
                if row is not None
            ]
        if not successes:
            cause = next((item for item in groups if isinstance(item, Exception)), None)
            raise RuntimeError("LX search unavailable") from cause
        return rows[:limit]

    async def styles(self, styles, sources):
        """Discover other artists through platform genre playlists, ranked locally."""
        async def one(source):
            data = await self.call("GET", "/api/music/songList/tags", params={"source": source})
            if not isinstance(data, dict):
                raise ValueError("LX style tags protocol mismatch")
            tags = {}
            for group in data.get("tags", []):
                if not isinstance(group, dict):
                    continue
                for tag in group.get("list", []):
                    if isinstance(tag, dict) and tag.get("id") is not None:
                        for name in style_names(tag.get("name")):
                            tags.setdefault(name, tag["id"])
            sorts = data.get("sortList") or []
            sort = next((row.get("id") for row in sorts
                         if isinstance(row, dict) and row.get("name") == "最热"), None)
            if sort is None:
                sort = sorts[0].get("id") if sorts and isinstance(sorts[0], dict) else "hot"
            batches = []
            # Keep calls within a source sequential: the SDK cancels overlapping list requests.
            for style in styles:
                if style not in tags:
                    continue
                try:
                    data = await self.call("GET", "/api/music/songList/list", params={
                        "source": source, "tagId": tags[style], "sortId": sort, "page": 1,
                    })
                    lists = data if isinstance(data, list) else data.get("list", [])
                    lists = sorted((r for r in lists if isinstance(r, dict) and r.get("id")),
                                   key=quality_rank, reverse=True)[:2]
                    rows = []
                    for playlist in lists:
                        try:
                            detail = await self.playlist(source, str(playlist["id"]))
                            rows.extend(dict(row, source=row.get("source") or source,
                                             recommendation_style=style)
                                        for row in detail["list"] if isinstance(row, dict))
                        except (httpx.HTTPError, ValueError):
                            continue
                    batches.append(sorted(rows, key=quality_rank, reverse=True))
                except (httpx.HTTPError, ValueError):
                    continue
            return [r for batch in zip_longest(*batches) for r in batch if r is not None]

        groups = await asyncio.gather(*(one(source) for source in sources), return_exceptions=True)
        groups = [group for group in groups if isinstance(group, list)]
        return [r for batch in zip_longest(*groups) for r in batch if r is not None]

    async def resolve(self, raw, quality):
        source = raw.get("source", "") if isinstance(raw, dict) else ""
        started = time.monotonic()
        try:
            data = await self.call(
                "POST",
                "/api/music/url",
                json={
                    "songInfo": raw,
                    "quality": quality,
                    "enableAutoSwitchApiSource": False,
                },
            )
            if (
                not isinstance(data, dict)
                or not isinstance(data.get("url"), str)
                or not data["url"]
            ):
                raise ValueError("LX did not return an audio URL")
            self._record(source, "resolve", started, True, quality=quality)
            return data
        except Exception as exc:
            self._record(source, "resolve", started, False, quality=quality, error=exc)
            raise

    async def qualities(self, source):
        data = await self.call("GET", "/api/custom-source/list")
        scripts = data if isinstance(data, list) else data.get("sources", [])
        supported = set()
        for script in scripts:
            if not script.get("enabled"):
                continue
            platform = (script.get("sources") or {}).get(source, {})
            supported.update(platform.get("qualitys", []))
        return quality_order(supported)

    async def import_script(self, path):
        path = Path(path)
        result = await self.call(
            "POST",
            "/api/custom-source/upload",
            json={
                "filename": "private-source.js",
                "content": path.read_text(),
                "allowUnsafeVM": False,
            },
        )
        if not result.get("success") or not result.get("id"):
            raise ValueError("Script import rejected; inspect lxserver locally")
        identifier = result["id"]
        try:
            toggled = await self.call(
                "POST",
                "/api/custom-source/toggle",
                json={"id": identifier, "enabled": True},
            )
            if toggled.get("success") is not True or toggled.get("enabled") is not True:
                raise ValueError("Source activation rejected")
            for _ in range(40):
                catalog = await self.call("GET", "/api/custom-source/list")
                rows = (
                    catalog if isinstance(catalog, list) else catalog.get("sources", [])
                )
                loaded = next((row for row in rows if row.get("id") == identifier), {})
                if (
                    loaded.get("enabled")
                    and loaded.get("status") == "success"
                    and any(
                        (loaded.get("sources") or {}).get(p, {}).get("qualitys")
                        for p in self.platforms
                    )
                ):
                    return identifier
                if loaded.get("status") == "failed":
                    break
                await asyncio.sleep(0.1)
            raise ValueError("Source did not register usable platforms")
        except BaseException:
            with anyio.CancelScope(shield=True):
                try:
                    await self.call(
                        "POST", "/api/custom-source/delete", json={"id": identifier}
                    )
                except Exception:
                    pass
            raise

    async def lyric(self, raw):
        source = raw.get("source", "") if isinstance(raw, dict) else ""
        started = time.monotonic()
        try:
            data = await self.call("POST", "/api/music/lyric", json={"songInfo": raw})
            self._record(source, "lyric", started, True)
            return data
        except Exception as exc:
            self._record(source, "lyric", started, False, error=exc)
            raise

    async def playlist(self, source, identifier, page=1):
        started = time.monotonic()
        try:
            data = await self.call(
                "GET",
                "/api/music/songList/detail",
                params={"source": source, "id": identifier, "page": page},
            )
            if not isinstance(data, dict) or not isinstance(data.get("list"), list):
                raise ValueError("LX playlist protocol mismatch")
            self._record(source, "playlist", started, True)
            return data
        except Exception as exc:
            self._record(source, "playlist", started, False, error=exc)
            raise

    async def hot(self, source, board):
        started = time.monotonic()
        try:
            if not board:
                data = await self.call(
                    "GET", "/api/music/leaderboard/boards", params={"source": source}
                )
                boards = data if isinstance(data, list) else data.get("list", [])
                if not boards:
                    self._record(source, "hot", started, True)
                    return []
                board = boards[0].get("bangid") or boards[0].get("id")
            data = await self.call(
                "GET",
                "/api/music/leaderboard/list",
                params={"source": source, "bangid": board, "page": 1},
            )
            rows = data if isinstance(data, list) else data.get("list", [])
            self._record(source, "hot", started, True)
            return [dict(row, source=row.get("source") or source) for row in rows]
        except Exception as exc:
            self._record(source, "hot", started, False, error=exc)
            raise
