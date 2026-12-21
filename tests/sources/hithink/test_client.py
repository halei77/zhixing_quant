"""同花顺 client：信封判定、限流退避、key 缺失响、dump 续传（mock transport）。"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

import pytest

from zhixing_quant.sources.hithink.client import (
    HithinkApiError,
    HithinkClient,
    HithinkDailyLimited,
    HithinkUnavailable,
    TransportResponse,
    load_key,
)


def _envelope(code: int, data: object = None, message: str = "ok", **extra: object) -> bytes:
    return json.dumps({"code": code, "message": message, "data": data, **extra}).encode()


class _Transport:
    def __init__(self, responses: list[TransportResponse]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, Mapping[str, str]]] = []

    def __call__(self, url: str, headers: Mapping[str, str]) -> TransportResponse:
        self.calls.append((url, headers))
        return self.responses.pop(0)


def _client(transport: _Transport, sleeps: list[float]) -> HithinkClient:
    return HithinkClient(
        key="test-key", transport=transport, sleep=sleeps.append, backoff=(60, 300, 1800)
    )


def test_success_requires_http_200_and_code_zero() -> None:
    transport = _Transport([TransportResponse(200, {}, _envelope(0, {"item": [1]}))])
    client = _client(transport, [])
    assert client.get_json("/api/meta/tickers/list") == {"item": [1]}
    assert transport.calls[0][1]["X-api-key"] == "test-key"


def test_business_error_raises_with_code() -> None:
    transport = _Transport([TransportResponse(200, {}, _envelope(1003, None, "out of range"))])
    with pytest.raises(HithinkApiError) as caught:
        _client(transport, []).get_json("/api/a-share/prices/historical")
    assert caught.value.code == 1003


def test_rate_limit_backs_off_then_succeeds() -> None:
    sleeps: list[float] = []
    transport = _Transport(
        [
            TransportResponse(429, {"Retry-After": "90"}, _envelope(4001)),
            TransportResponse(200, {}, _envelope(0, {"ok": True})),
        ]
    )
    assert _client(transport, sleeps).get_json("/x") == {"ok": True}
    assert sleeps == [90]  # Retry-After 大于阶梯值 60，取大者


def test_daily_limited_stops_immediately() -> None:
    sleeps: list[float] = []
    transport = _Transport(
        [TransportResponse(429, {}, _envelope(4001, {"daily_limited": True}))]
    )
    with pytest.raises(HithinkDailyLimited):
        _client(transport, sleeps).get_json("/x")
    assert sleeps == []
    assert len(transport.calls) == 1


def test_backoff_exhaustion_is_unavailable() -> None:
    sleeps: list[float] = []
    transport = _Transport([TransportResponse(429, {}, _envelope(4001))] * 4)
    with pytest.raises(HithinkUnavailable):
        _client(transport, sleeps).get_json("/x")
    assert sleeps == [60, 300, 1800]


def test_missing_key_file_is_loud(tmp_path: Path) -> None:
    with pytest.raises(HithinkUnavailable, match="没有同花顺 key"):
        load_key(tmp_path / "hithink.key")
    empty = tmp_path / "empty.key"
    empty.write_text("  \n", encoding="utf-8")
    with pytest.raises(HithinkUnavailable, match="是空的"):
        load_key(empty)


class _Stream:
    def __init__(self, status: int, chunks: list[bytes], total: int) -> None:
        self.status = status
        self.headers = {"Content-Length": str(total)}
        self._chunks = chunks

    def read(self, _size: int) -> bytes:
        return self._chunks.pop(0) if self._chunks else b""

    def __enter__(self) -> _Stream:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


def test_download_dump_resumes_with_range(tmp_path: Path) -> None:
    payload = b"x" * 100
    sign = TransportResponse(
        200, {}, _envelope(0, {"presigned_url": "https://storage.example/dump?sig=secret"})
    )
    transport = _Transport([sign, sign])
    seen_headers: list[Mapping[str, str]] = []
    streams = [
        _Stream(200, [payload[:40]], 100),  # 第一发断在 40 字节
        _Stream(206, [payload[40:]], 60),
    ]

    def opener(url: str, headers: Mapping[str, str]) -> _Stream:
        assert "secret" in url  # URL 只在进程内传递
        seen_headers.append(headers)
        return streams.pop(0)

    client = HithinkClient(
        key="k", transport=transport, opener=opener, sleep=lambda _: None  # type: ignore[arg-type]  # 假流形状与 DownloadStream 协议一致，mypy 认不出结构匹配
    )
    out = client.download_dump("daily-k-10d", tmp_path / "dump.parquet")
    assert out.read_bytes() == payload
    assert seen_headers[1]["Range"] == "bytes=40-"
    assert not (tmp_path / "dump.parquet.part").exists()


def test_download_dump_rejects_unknown_type(tmp_path: Path) -> None:
    client = HithinkClient(key="k", transport=_Transport([]), sleep=lambda _: None)
    with pytest.raises(ValueError, match="dump 类型"):
        client.download_dump("minute-k", tmp_path / "x.parquet")


def test_endpoint_shapes() -> None:
    transport = _Transport([TransportResponse(200, {}, _envelope(0, {}))] * 7)
    client = _client(transport, [])
    client.snapshot(["600519.SH"])
    client.snapshot(["000001.SH"], index=True)
    client.tickers("fund-etf")
    client.trading_days()
    client.historical("600519.SH", start_ms=1, end_ms=2, adjust="backward")
    client.valuations(["600519.SH"])
    client.financials("600519.SH")
    urls = [url for url, _ in transport.calls]
    assert urls[0].endswith("/api/a-share/prices/snapshot?thscodes=600519.SH")
    assert urls[1].endswith("/api/a-share-index/prices/snapshot?thscodes=000001.SH")
    assert "asset_type=fund-etf" in urls[2]
    assert urls[3].endswith("/api/a-share/calendar/trading-days")
    assert "adjust=backward" in urls[4]
    assert urls[5].endswith("/api/a-share/valuations/snapshot?thscodes=600519.SH")
    assert "/api/a-share/financials/income-statements?" in urls[6]
