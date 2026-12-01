import httpx
import pytest

from fnmusic.health import SourceHealth
from fnmusic.lx import LX


def test_source_health_tracks_metrics_and_demotes_failing_platform(tmp_path):
    health = SourceHealth(tmp_path)
    now = 1_700_000_000.0
    health.record("kg", "search", True, 120, at=now - 30)
    health.record("kg", "resolve", True, 200, quality="flac", at=now - 20)
    health.record("tx", "search", False, 500, error="timeout", at=now - 15)
    health.record("tx", "search", False, 500, error="timeout", at=now - 10)
    health.record("tx", "search", False, 500, error="timeout", at=now - 5)

    report = health.summary(["kg", "tx", "wy"], now=now)
    assert report["total_requests"] == 5
    assert report["overall_success_rate"] == 40.0

    by_source = {p["source"]: p for p in report["platforms"]}
    assert by_source["kg"]["status"] == "healthy"
    assert by_source["kg"]["lossless_hits"] == 1
    assert by_source["kg"]["avg_latency_ms"] == 160
    assert by_source["tx"]["status"] == "degraded"
    assert by_source["tx"]["demoted"] is True
    assert by_source["tx"]["consecutive_failures"] == 3
    assert by_source["wy"]["status"] == "idle"

    primary, demoted = health.route(["tx", "kg", "wy"], now=now)
    assert primary == ["kg", "wy"]
    assert demoted == ["tx"]

    # A single success immediately recovers the platform.
    health.record("tx", "search", True, 80, at=now + 1)
    primary_after, demoted_after = health.route(["tx", "kg"], now=now + 2)
    assert "tx" in primary_after and demoted_after == []

    # Disabling auto_demote preserves original order.
    health.save_settings(False)
    for offset in range(3):
        health.record("kg", "search", False, 300, error="err", at=now + 10 + offset)
    p2, d2 = health.route(["kg", "tx"], now=now + 15)
    assert p2 == ["kg", "tx"] and d2 == []

    # Reset clears records.
    health.reset("kg")
    after_reset = {p["source"]: p for p in health.summary(["kg", "tx"], now=now + 20)["platforms"]}
    assert after_reset["kg"]["total"] == 0


@pytest.mark.asyncio
async def test_lx_search_skips_demoted_platform_and_falls_back_when_needed(tmp_path):
    health = SourceHealth(tmp_path)
    for _ in range(3):
        health.record("tx", "search", False, 400, error="rate_limit")

    called = []

    def handler(request: httpx.Request):
        source = request.url.params.get("source")
        called.append(source)
        if source == "kg":
            return httpx.Response(200, json=[{"name": "Song", "singer": "A", "songmid": "1"}])
        if source == "tx":
            return httpx.Response(200, json=[{"name": "Fallback", "singer": "B", "songmid": "2"}])
        return httpx.Response(200, json=[])

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://lx")
    lx = LX(client, "pw", ["tx", "kg"], health=health)

    rows = await lx.search("Song")
    assert len(rows) == 1 and rows[0]["source"] == "kg"
    assert called == ["kg"]

    # Now make kg return empty so lx falls back to demoted tx.
    called.clear()

    def empty_primary(request: httpx.Request):
        source = request.url.params.get("source")
        called.append(source)
        if source == "tx":
            return httpx.Response(200, json=[{"name": "Recovered", "singer": "B", "songmid": "2"}])
        return httpx.Response(200, json=[])

    client2 = httpx.AsyncClient(transport=httpx.MockTransport(empty_primary), base_url="http://lx")
    lx2 = LX(client2, "pw", ["tx", "kg"], health=health)
    rows2 = await lx2.search("Recovered")
    assert len(rows2) == 1 and rows2[0]["name"] == "Recovered"
    assert called == ["kg", "tx"]
    await client.aclose()
    await client2.aclose()
