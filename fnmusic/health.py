"""Persistent multi-platform LX source health metrics and automatic demotion routing."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import time

from .control import atomic_text

PLATFORM_NAMES = {
    "kg": "酷狗音乐",
    "tx": "QQ 音乐",
    "kw": "酷我音乐",
    "wy": "网易云音乐",
    "mg": "咪咕音乐",
}
LOSSLESS_QUALITIES = {"flac", "flac24bit", "hires", "master", "atmos", "atmos_plus"}
FAILURE_STREAK_LIMIT = 3
COOLDOWN_SECONDS = 600
WINDOW_SECONDS = 24 * 3600
MAX_EVENTS = 4000


class SourceHealth:
    def __init__(self, data_dir):
        self.data_dir = Path(data_dir)
        self.path = self.data_dir / "source-health.db"
        self.settings_path = self.data_dir / "source-routing.json"

    def settings(self):
        if not self.settings_path.exists():
            return {"auto_demote": True}
        data = json.loads(self.settings_path.read_text())
        if not isinstance(data, dict) or type(data.get("auto_demote", True)) is not bool:
            raise ValueError("音源路由设置无效，请重新保存")
        return {"auto_demote": data.get("auto_demote", True)}

    def save_settings(self, auto_demote):
        if type(auto_demote) is not bool:
            raise ValueError("自动降权开关必须为布尔值")
        atomic_text(self.settings_path, json.dumps({"auto_demote": auto_demote}) + "\n")
        return self.settings()

    @contextmanager
    def connect(self):
        self.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        db = sqlite3.connect(self.path, timeout=2)
        db.row_factory = sqlite3.Row
        try:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS source_event(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source TEXT NOT NULL,
                    op TEXT NOT NULL,
                    ok INTEGER NOT NULL,
                    latency_ms INTEGER NOT NULL,
                    quality TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_source_event_at ON source_event(at);
                CREATE INDEX IF NOT EXISTS idx_source_event_source ON source_event(source, at);
                CREATE TABLE IF NOT EXISTS source_state(
                    source TEXT PRIMARY KEY,
                    consecutive_failures INTEGER NOT NULL DEFAULT 0,
                    cooldown_until REAL NOT NULL DEFAULT 0,
                    last_error TEXT NOT NULL DEFAULT '',
                    last_at REAL NOT NULL DEFAULT 0
                );
            """)
            yield db
        finally:
            db.close()

    def record(self, source, op, ok, latency_ms=0, quality="", error="", at=None):
        source = str(source or "").strip().lower()
        if not source:
            return
        now = time.time() if at is None else float(at)
        latency = max(0, int(round(latency_ms)))
        err = str(error or "")[:200]
        qual = str(quality or "")[:32]
        with self.connect() as db, db:
            db.execute(
                "INSERT INTO source_event(source,op,ok,latency_ms,quality,error,at) VALUES(?,?,?,?,?,?,?)",
                (source, str(op or "")[:32], 1 if ok else 0, latency, qual, err, now),
            )
            row = db.execute(
                "SELECT consecutive_failures, cooldown_until FROM source_state WHERE source=?",
                (source,),
            ).fetchone()
            if ok:
                streak = 0
                cooldown = 0.0
                last_error = ""
            else:
                streak = (row["consecutive_failures"] if row else 0) + 1
                cooldown = float(row["cooldown_until"]) if row else 0.0
                if streak >= FAILURE_STREAK_LIMIT:
                    cooldown = max(cooldown, now + COOLDOWN_SECONDS)
                last_error = err or "请求失败"
            db.execute(
                """
                INSERT INTO source_state(source,consecutive_failures,cooldown_until,last_error,last_at)
                VALUES(?,?,?,?,?)
                ON CONFLICT(source) DO UPDATE SET
                    consecutive_failures=excluded.consecutive_failures,
                    cooldown_until=excluded.cooldown_until,
                    last_error=CASE WHEN excluded.consecutive_failures=0 THEN '' ELSE excluded.last_error END,
                    last_at=excluded.last_at
                """,
                (source, streak, cooldown, last_error, now),
            )
            # Prune expired rows periodically to keep the database bounded.
            cutoff = now - WINDOW_SECONDS * 2
            db.execute("DELETE FROM source_event WHERE at < ?", (cutoff,))
            db.execute(
                "DELETE FROM source_event WHERE id <= (SELECT id FROM source_event ORDER BY id DESC LIMIT 1 OFFSET ?)",
                (MAX_EVENTS,),
            )

    def reset(self, source=None):
        with self.connect() as db, db:
            if source:
                source = str(source).strip().lower()
                db.execute("DELETE FROM source_event WHERE source=?", (source,))
                db.execute("DELETE FROM source_state WHERE source=?", (source,))
            else:
                db.execute("DELETE FROM source_event")
                db.execute("DELETE FROM source_state")

    def summary(self, platforms, *, window_hours=24, now=None):
        now = time.time() if now is None else float(now)
        cutoff = now - window_hours * 3600
        recent_cutoff = now - 900
        auto_demote = self.settings()["auto_demote"]
        ordered = list(dict.fromkeys(platforms))
        items = []
        total_requests = 0
        total_success = 0
        with self.connect() as db:
            for source in ordered:
                rows = db.execute(
                    "SELECT op, ok, latency_ms, quality, at FROM source_event WHERE source=? AND at>=?",
                    (source, cutoff),
                ).fetchall()
                state = db.execute(
                    "SELECT consecutive_failures, cooldown_until, last_error, last_at FROM source_state WHERE source=?",
                    (source,),
                ).fetchone()
                total = len(rows)
                success = sum(1 for r in rows if r["ok"])
                failed = total - success
                total_requests += total
                total_success += success
                avg_latency = round(sum(r["latency_ms"] for r in rows) / total) if total else 0
                lossless_hits = sum(
                    1 for r in rows if r["ok"] and r["op"] == "resolve" and r["quality"] in LOSSLESS_QUALITIES
                )
                streak = int(state["consecutive_failures"]) if state else 0
                cooldown_until = float(state["cooldown_until"]) if state else 0.0
                recent = [r for r in rows if r["at"] >= recent_cutoff]
                recent_low = len(recent) >= 4 and (sum(r["ok"] for r in recent) / len(recent)) < 0.25
                in_cooldown = cooldown_until > now
                demoted = bool(auto_demote and (in_cooldown or recent_low))
                if total == 0 and streak == 0:
                    status = "idle"
                elif demoted:
                    status = "degraded"
                elif failed > 0 and success / max(total, 1) < 0.7:
                    status = "warning"
                else:
                    status = "healthy"
                items.append({
                    "source": source,
                    "name": PLATFORM_NAMES.get(source, source.upper()),
                    "status": status,
                    "demoted": demoted,
                    "total": total,
                    "success": success,
                    "failed": failed,
                    "success_rate": round(success * 100 / total, 1) if total else None,
                    "avg_latency_ms": avg_latency,
                    "lossless_hits": lossless_hits,
                    "consecutive_failures": streak,
                    "cooldown_until": cooldown_until if in_cooldown else 0,
                    "last_error": (state["last_error"] if state else "") or "",
                    "last_at": float(state["last_at"]) if state else 0,
                })
        return {
            "auto_demote": auto_demote,
            "window_hours": window_hours,
            "total_requests": total_requests,
            "overall_success_rate": round(total_success * 100 / total_requests, 1) if total_requests else None,
            "platforms": items,
        }

    def route(self, platforms, *, now=None):
        """Return (primary_platforms, demoted_platforms) ordered by health and latency."""
        report = self.summary(platforms, now=now)
        if not report["auto_demote"]:
            return list(platforms), []
        stats = {row["source"]: row for row in report["platforms"]}

        def score(source):
            row = stats.get(source) or {}
            rate = row.get("success_rate")
            rate_val = 80.0 if rate is None else float(rate)
            latency = row.get("avg_latency_ms") or 300
            return (1 if row.get("demoted") else 0, -rate_val, latency, platforms.index(source))

        ranked = sorted(platforms, key=score)
        primary = [p for p in ranked if not (stats.get(p) or {}).get("demoted")]
        demoted = [p for p in ranked if (stats.get(p) or {}).get("demoted")]
        if not primary:
            return ranked, []
        return primary, demoted
