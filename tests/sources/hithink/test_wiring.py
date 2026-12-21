"""优先级接线：live 日K/指数日K 同花顺优先，dump 同步供给，collect 优先源。"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Any

import pytest

from zhixing_quant.domain.calendar import TradingCalendar
from zhixing_quant.domain.security import Interval, Listing, SecurityMaster
from zhixing_quant.site import live
from zhixing_quant.sources.akshare import fetch as akshare_fetch
from zhixing_quant.sources.hithink.daily import ms_of_date
from zhixing_quant.sources.jobs.hithink_sync import build_draft_fetcher

DAY = date(2026, 12, 18)


class _FakeHithink:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[tuple[str, str, bool]] = []

    def historical(
        self,
        thscode: str,
        *,
        start_ms: int,
        end_ms: int,
        adjust: str = "none",
        index: bool = False,
    ) -> dict[str, Any]:
        assert start_ms <= end_ms
        self.calls.append((thscode, adjust, index))
        if self.fail:
            raise RuntimeError("中证指数缺席（模拟业务错误）")
        close = 200.0 if adjust == "backward" else 100.0
        return {
            "item": [
                {
                    "thscode": thscode,
                    "date_ms": ms_of_date(DAY),
                    "open_price": close,
                    "high_price": close,
                    "low_price": close,
                    "close_price": close,
                    "volume": 100000.0,
                    "turnover": 10000000.0,
                }
            ]
        }


def _daily_source(hithink: _FakeHithink | None) -> Any:
    return live.make_daily_source(
        clock=lambda: 0.0,
        now=lambda: datetime(2026, 12, 19, 12, 0),
        sleeper=lambda _: None,
        hithink=hithink,
    )


def test_live_daily_prefers_hithink(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: object, **_k: object) -> list[dict[str, object]]:
        raise AssertionError("同花顺给了行就不该再打 sina")

    monkeypatch.setattr(akshare_fetch, "daily_frame", boom)
    fake = _FakeHithink()
    bars = _daily_source(fake)("600519", DAY, DAY)
    assert len(bars) == 1
    assert bars[0].source == "hithink_daily"
    assert bars[0].adj_factor == 2.0
    assert fake.calls == [("600519.SH", "none", False), ("600519.SH", "backward", False)]


def test_live_daily_falls_back_to_sina(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        akshare_fetch,
        "daily_frame",
        lambda *_a, **_k: [
            {
                "date": DAY,
                "open": 10.0,
                "high": 10.0,
                "low": 10.0,
                "close": 10.0,
                "volume": 100.0,
                "amount": 1000.0,
            }
        ],
    )
    bars = _daily_source(_FakeHithink(fail=True))("600519", DAY, DAY)
    assert len(bars) == 1
    assert bars[0].source == "akshare_daily"


def test_live_index_prefers_hithink_and_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    source = live.make_index_daily_source(
        clock=lambda: 0.0,
        now=lambda: datetime(2026, 12, 19, 12, 0),
        sleeper=lambda _: None,
        hithink=_FakeHithink(),
    )
    drafts = source("000001.SH", DAY, DAY)
    assert drafts[0].source == "hithink_index_daily"
    assert drafts[0].volume == 1000.0  # 股 → 手
    assert drafts[0].amount == 10000000.0

    monkeypatch.setattr(
        akshare_fetch,
        "index_daily_frame",
        lambda *_a, **_k: [
            {"date": DAY, "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 500.0}
        ],
    )
    fallback = live.make_index_daily_source(
        clock=lambda: 0.0,
        now=lambda: datetime(2026, 12, 19, 12, 0),
        sleeper=lambda _: None,
        hithink=_FakeHithink(fail=True),
    )
    drafts = fallback("932000.SH", DAY, DAY)
    assert drafts[0].source == "akshare_index_daily"


class _FakeDumpClient:
    """假 dump 下载：把预置 Parquet 拷到目标路径（不联网）。"""

    def __init__(self, daily: Path, events: Path) -> None:
        self.daily = daily
        self.events = events

    def download_dump(self, dump_type: str, outfile: Path) -> Path:
        source = self.daily if dump_type == "daily-k-10d" else self.events
        outfile.parent.mkdir(parents=True, exist_ok=True)
        outfile.write_bytes(source.read_bytes())
        return outfile


def _write_parquet(path: Path, rows: list[tuple[object, ...]], columns: str) -> Path:
    import duckdb

    connection = duckdb.connect()
    placeholders = ", ".join("?" * len(rows[0]))
    connection.execute(f"CREATE TABLE t ({columns})")
    connection.executemany(f"INSERT INTO t VALUES ({placeholders})", rows)
    connection.execute(f"COPY t TO '{path}' (FORMAT PARQUET)")
    connection.close()
    return path


def test_dump_sync_supplies_drafts_and_suspension(tmp_path: Path) -> None:
    daily = _write_parquet(
        tmp_path / "daily.parquet",
        [
            (
                "600519.SH",
                ms_of_date(date(2026, 12, 17)),
                1512.0,
                1512.0,
                1512.0,
                1512.0,
                1000.0,
                1512000.0,
            ),
            (
                "600519.SH",
                ms_of_date(DAY),
                1516.44,
                1516.44,
                1516.44,
                1516.44,
                1000.0,
                1516440.0,
            ),
        ],
        "thscode VARCHAR, date_ms BIGINT, open_price DOUBLE, high_price DOUBLE, "
        "low_price DOUBLE, close_price DOUBLE, volume DOUBLE, turnover DOUBLE",
    )
    events = _write_parquet(
        tmp_path / "events.parquet",
        [("600519.SH", ms_of_date(DAY), 25.6, 0.0, 0.0, 0.0)],
        "thscode VARCHAR, ex_date_ms BIGINT, dividend_per_share DOUBLE, "
        "per_share_bonus DOUBLE, allotment_ratio DOUBLE, allotment_price DOUBLE",
    )
    master = SecurityMaster(
        listings=[
            Listing(code="600519", name="贵州茅台", listed_on=date(2001, 8, 27)),
            Listing(code="000001", name="平安银行", listed_on=date(1991, 4, 3)),
        ],
        suspensions=[Interval("000001", DAY, DAY)],
    )
    calendar = TradingCalendar([date(2026, 12, 17), DAY])
    fetch = build_draft_fetcher(
        client=_FakeDumpClient(daily, events),  # type: ignore[arg-type]
        master=master,
        calendar=calendar,
        workdir=tmp_path / "work",
        anchor_reader=lambda symbol: (6.8, date(2026, 12, 16)) if symbol == "600519" else None,
    )
    drafts = fetch("600519", date(2026, 12, 17), DAY)
    assert drafts is not None and len(drafts) == 2
    assert drafts[1].adj_factor == pytest.approx(6.8 * 1512.0 / 1486.4)
    # dump 缺行 + 已登记停牌：补停牌行；无登记的票返回 None 落回 akshare
    suspended = fetch("000001", DAY, DAY)
    assert suspended is None  # 无昨收可钉，不编价
    assert fetch("300308", DAY, DAY) is None
