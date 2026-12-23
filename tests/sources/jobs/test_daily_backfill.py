"""日线回填（2026-12-23 缺口）：只补缺失与因子空行，门禁照常，幂等重跑。"""

from datetime import date
from pathlib import Path

import duckdb

from zhixing_quant.domain.bar import Bar
from zhixing_quant.domain.calendar import TradingCalendar
from zhixing_quant.domain.security import Listing, SecurityMaster
from zhixing_quant.sources.hithink.daily import AdjustmentEvent, ms_of_date
from zhixing_quant.sources.jobs.daily_backfill import run_backfill
from zhixing_quant.storage import query
from zhixing_quant.storage.write import store_bars

DAYS = [date(2026, 9, 25), date(2026, 9, 28), date(2026, 9, 29), date(2026, 9, 30)]
CALENDAR = TradingCalendar(DAYS)
MASTER = SecurityMaster(
    [
        Listing(code="600519", name="贵州茅台", listed_on=date(2001, 8, 27)),
        Listing(code="301718", name="新股", listed_on=date(2026, 9, 29)),
    ]
)


def _dump(path: Path, rows: list[tuple[str, date, float]]) -> Path:
    values = ", ".join(
        f"('{code}', {ms_of_date(day)}, {close}, {close}, {close}, {close}, "
        f"1000.0, {close * 1000})"
        for code, day, close in rows
    )
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE t (thscode VARCHAR, date_ms BIGINT, open_price DOUBLE, "
        "high_price DOUBLE, low_price DOUBLE, close_price DOUBLE, "
        "volume DOUBLE, turnover DOUBLE)"
    )
    con.execute(f"INSERT INTO t VALUES {values}")
    con.execute(f"COPY t TO '{path}' (FORMAT PARQUET)")
    con.close()
    return path


def _seed(root: Path) -> None:
    store_bars(
        [
            Bar(source="akshare", symbol="600519", trade_date=DAYS[0], open=100,
                high=100, low=100, close=100, volume=1000, amount=100000,
                adj_factor=2.0),
            # 已有行因子为空（缺口期除权断链的形状），等回填修复
            Bar(source="hithink_daily", symbol="600519", trade_date=DAYS[3], open=99,
                high=99, low=99, close=99, volume=1000, amount=99000,
                adj_factor=None),
        ],
        root=root,
    )


def test_backfill_fills_missing_and_repairs_factor(tmp_path: Path) -> None:
    root = tmp_path / "data"
    _seed(root)
    dump = _dump(
        tmp_path / "dump.parquet",
        [
            ("600519.SH", DAYS[0], 100.0),
            ("600519.SH", DAYS[1], 101.0),
            ("600519.SH", DAYS[2], 99.0),  # 除息 2 元后参考价 99
            ("600519.SH", DAYS[3], 99.0),
            ("301718.SZ", DAYS[2], 50.0),
            ("301718.SZ", DAYS[3], 55.0),
            ("999999.SH", DAYS[2], 10.0),  # 主数据无登记
        ],
    )
    events = [
        AdjustmentEvent(
            symbol="600519", ex_date=DAYS[2], dividend_per_share=2.0,
            per_share_bonus=0.0, allotment_ratio=0.0, allotment_price=0.0,
        )
    ]
    stats = run_backfill(
        start=DAYS[1], end=DAYS[3], dump_files=[dump], events=events,
        master=MASTER, calendar=CALENDAR, root=root,
    )
    assert stats.no_master == ["999999"]
    assert stats.candidates == 5  # 600519 三天 + 301718 两天
    assert stats.landed.added == 4
    assert stats.factor_fixed == 1
    bars = query.read_bars("600519", DAYS[0], DAYS[3], root=root)
    assert [b.trade_date for b in bars] == DAYS
    # 锚 2.0，除息乘数 101/99，9-29 起因子 = 2*101/99
    assert bars[1].adj_factor == 2.0
    assert bars[2].adj_factor is not None
    assert abs(bars[2].adj_factor - 2.0 * 101 / 99) < 1e-9
    assert bars[3].adj_factor == bars[2].adj_factor
    new = query.read_bars("301718", DAYS[1], DAYS[3], root=root)
    assert [b.adj_factor for b in new] == [1.0, 1.0]

    # 幂等重跑：候选为零，一行不动
    again = run_backfill(
        start=DAYS[1], end=DAYS[3], dump_files=[dump], events=events,
        master=MASTER, calendar=CALENDAR, root=root,
    )
    assert again.candidates == 0
    assert again.landed.added == 0 and again.landed.rewritten == 0


def test_backfill_quarantines_limit_breach(tmp_path: Path) -> None:
    root = tmp_path / "data"
    _seed(root)
    dump = _dump(
        tmp_path / "dump.parquet",
        [("600519.SH", DAYS[0], 100.0), ("600519.SH", DAYS[1], 120.0)],
    )
    stats = run_backfill(
        start=DAYS[1], end=DAYS[1], dump_files=[dump], events=[],
        master=MASTER, calendar=CALENDAR, root=root,
        symbols=["600519"],
    )
    assert stats.quarantined == 1
    assert stats.landed.added == 0
    assert stats.rule_counts["R004"] == 1
