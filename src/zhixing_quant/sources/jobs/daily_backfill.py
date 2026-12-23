"""`zx-daily-backfill`：同花顺 dump 历史窗口回填干净区日线（2026-12-23 缺口事故）。

背景：2026-09-28 起每日同步断续，干净区 10-08~12-18 只零星落了 9 个交易日，
缺口期内除权的票 12-21/22 因子还断了链。dump 的 10 日窗口补不回历史，
全量 dump（daily-k，当前上市股 10 年）能补现存股——幸存者偏差只影响历史
股票池口径，回填最近两个月、且票池以主数据在册名单为准，不引入新偏差；
窗口内退市的票 dump 里没有、主数据也不在册，报告里按 no_dump/no_master
如实计数，不假装补齐。

与每日任务同纪律：逐票、两日一批过门禁（R004/R007 要昨收）、拒收进隔离区、
落盘走 `store_bars` 幂等。只落两类行：干净区**缺失**的日期、已有行但
`adj_factor` 为空且本次推导出因子的日期（修因子链）。已有且因子齐全的行
不覆盖——存量经三方对账无误，覆盖只会把 akshare 行换成同花顺行、抹掉出处。

因子锚取窗口之前干净区末行（因子, 日期）；窗口内上市的新股锚 1.0。
锚不到的票因子留空照落 OHLC 并计数，不拿 1.0 冒充（同 dump 同步口径）。

负载形状（生产机 2 核/1.6GiB）：dump 文件由调用方先按窗口过滤好再喂进来，
本模块用 DuckDB 按 thscode 排序流式逐票读，内存里同时只有一票的行；
干净区只读每票窗口年份的单分区。严禁把全量 dump 原文件直接喂进来——
`_read_groups` 的日期过滤在 SQL 里，但排序 1046 万行仍是重活，过滤是调用方的事。
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from zhixing_quant import config
from zhixing_quant.domain.bar import Bar
from zhixing_quant.domain.calendar import TradingCalendar
from zhixing_quant.domain.security import SecurityMaster
from zhixing_quant.quality import gate_config
from zhixing_quant.quality.engine import GateEngine, QuarantinedRow
from zhixing_quant.sources.akshare.calendar import load_calendar
from zhixing_quant.sources.akshare.master import read_master
from zhixing_quant.sources.hithink import daily as hithink_daily
from zhixing_quant.sources.hithink import dumps as hithink_dumps
from zhixing_quant.sources.hithink.daily import AdjustmentEvent
from zhixing_quant.sources.jobs.cli import day_arg, symbols_arg
from zhixing_quant.sources.rows import SourceSchemaError
from zhixing_quant.storage import layout
from zhixing_quant.storage.quarantine import store_quarantined
from zhixing_quant.storage.write import WriteReport, store_bars

#: 上下文回带自然日：窗口首日的昨收要从 dump 里窗口前最后一根取，
#: 跨长假最长约 11 天，21 天与 relay 回填的 REF_PAD_DAYS 同口径。
CONTEXT_PAD_DAYS = 21


@dataclass
class BackfillStats:
    pool: int = 0
    processed: int = 0
    candidates: int = 0
    landed: WriteReport = field(default_factory=lambda: WriteReport(0, 0, 0, 0))
    quarantined: int = 0
    fatal: int = 0
    warned: int = 0
    factor_null_landed: int = 0
    factor_fixed: int = 0
    no_anchor: int = 0
    no_dump: list[str] = field(default_factory=list)
    no_master: list[str] = field(default_factory=list)
    missing_after: int = 0  # 窗口交易日中 dump 与干净区都没有的行数（停牌/漏票）
    rule_counts: Counter[str] = field(default_factory=Counter)

    def markdown(self, start: date, end: date) -> str:
        lines = [
            f"# 日线回填 · {start} .. {end}",
            "",
            f"- 票池 {self.pool} 只，处理 {self.processed} 只，"
            f"dump 无行 {len(self.no_dump)} 只，主数据无登记 {len(self.no_master)} 只",
            f"- 候选行 {self.candidates}（缺失日期 + 因子空行修复），"
            f"落盘新增 {self.landed.added}、修复 {self.landed.repaired}、"
            f"重写分区 {self.landed.rewritten}",
            f"- 隔离拒收 {self.quarantined} 行（其中整批 FATAL {self.fatal}），"
            f"WARN {self.warned} 行；规则计数 {dict(sorted(self.rule_counts.items()))}",
            f"- 因子修复 {self.factor_fixed} 行，因子仍为空落盘 {self.factor_null_landed} 行，"
            f"无锚票 {self.no_anchor} 只",
            f"- 窗口内 dump 与干净区都无行的交易日格 {self.missing_after}"
            "（停牌或源漏票，不补行）",
        ]
        if self.no_master:
            lines.append(f"- 主数据无登记（未回填）：{','.join(self.no_master[:20])}")
        return "\n".join(lines) + "\n"


def _existing(symbol: str, start: date, end: date, *, root: Path) -> dict[date, float | None]:
    """干净区该票窗口年份分区里的 {日期: 因子}，逐年读单分区文件。"""
    import duckdb

    out: dict[date, float | None] = {}
    con: Any = duckdb.connect()
    try:
        for year in range(start.year, end.year + 1):
            path = layout.partition_path(symbol, year, root=root)
            if not path.is_file():
                continue
            rows = con.execute(
                "SELECT trade_date, adj_factor FROM read_parquet(?) ORDER BY trade_date",
                [str(path)],
            ).fetchall()
            out.update({row[0]: row[1] for row in rows})
    finally:
        con.close()
    return out


def _anchor(
    existing: dict[date, float | None], *, start: date, listed_on: date
) -> tuple[float, date] | None:
    """窗口前末行因子锚；窗口内上市的新股锚 1.0（上市前一日）。"""
    before = [(day, factor) for day, factor in existing.items() if day < start and factor]
    if before:
        day, factor = max(before)
        return factor, day
    if listed_on >= start:
        return 1.0, listed_on - timedelta(days=1)
    return None


def _read_groups(
    dump_files: Sequence[Path], start: date, end: date
) -> Iterator[tuple[str, list[dict[str, object]]]]:
    """dump 文件（可多个，后者覆盖前者同键行）→ 逐票源行流。

    日期过滤与排序在 DuckDB 里做，Python 侧同时只持有一票的行。
    """
    import duckdb

    lo = hithink_daily.ms_of_date(start - timedelta(days=CONTEXT_PAD_DAYS))
    hi = hithink_daily.ms_of_date(end)
    con: Any = duckdb.connect()
    con.execute("PRAGMA threads=1")
    con.execute("PRAGMA memory_limit='512MB'")
    try:
        # 多文件同键去重：给每行标文件序，取序最大者（新文件优先）。
        unions = []
        params: list[object] = []
        for index, path in enumerate(dump_files):
            if not path.is_file():
                raise SourceSchemaError(f"dump 文件不在 {path}")
            unions.append(
                "SELECT thscode, date_ms, open_price, high_price, low_price, "
                f"close_price, volume, turnover, {index} AS src_order "
                "FROM read_parquet(?) WHERE date_ms BETWEEN ? AND ?"
            )
            params += [str(path), lo, hi]
        sql = (
            "SELECT thscode, date_ms, open_price, high_price, low_price, "
            "close_price, volume, turnover FROM ("
            + " UNION ALL ".join(unions)
            + ") QUALIFY row_number() OVER "
            "(PARTITION BY thscode, date_ms ORDER BY src_order DESC) = 1 "
            "ORDER BY thscode, date_ms"
        )
        cursor = con.execute(sql, params)
        current: str | None = None
        group: list[dict[str, object]] = []
        columns = (
            "thscode", "date_ms", "open_price", "high_price",
            "low_price", "close_price", "volume", "turnover",
        )
        while True:
            batch = cursor.fetchmany(4096)
            if not batch:
                break
            for row in batch:
                record = dict(zip(columns, row, strict=True))
                thscode = str(record["thscode"])
                if thscode != current:
                    if current is not None:
                        yield current, group
                    current, group = thscode, []
                group.append(record)
        if current is not None:
            yield current, group
    finally:
        con.close()


def run_backfill(
    *,
    start: date,
    end: date,
    dump_files: Sequence[Path],
    events: Sequence[AdjustmentEvent],
    master: SecurityMaster,
    calendar: TradingCalendar,
    root: Path,
    symbols: Sequence[str] | None = None,
    progress: Any = None,
) -> BackfillStats:
    """跑一遍回填。落盘/隔离都走既有存储层，门禁逐票两日一批。"""
    if end < start:
        raise ValueError(f"区间颠倒了：{start} 晚于 {end}")
    pool = list(symbols) if symbols is not None else list(master.universe_on(end))
    pool_set = set(pool)
    stats = BackfillStats(pool=len(pool))
    engine = GateEngine(gate_config.load(config.gate_config_file()), master, calendar)
    events_by_symbol: dict[str, list[AdjustmentEvent]] = {}
    for event in events:
        events_by_symbol.setdefault(event.symbol, []).append(event)
    trading = [day for day in calendar.days if start <= day <= end]
    seen: set[str] = set()

    for thscode, rows in _read_groups(dump_files, start, end):
        try:
            symbol = hithink_daily.code_of_thscode(thscode)
        except ValueError:
            continue
        if symbol not in pool_set:
            if symbols is None:
                stats.no_master.append(symbol)
            continue
        seen.add(symbol)
        stats.processed += 1
        listing = master.listing(symbol)
        existing = _existing(symbol, start, end, root=root)
        anchor = _anchor(existing, start=start, listed_on=listing.listed_on)
        if anchor is None:
            stats.no_anchor += 1
        grouped = hithink_daily.dump_drafts(
            rows,
            events=events_by_symbol.get(symbol, []),
            anchors={symbol: anchor} if anchor else {},
        )
        drafts = sorted(
            grouped.get(symbol, []),
            key=lambda d: d.trade_date or date.min,
        )
        by_day = {d.trade_date: d for d in drafts if d.trade_date is not None}
        candidates = [
            day
            for day in trading
            if day in by_day
            and (day not in existing or (existing[day] is None and by_day[day].adj_factor))
        ]
        stats.candidates += len(candidates)
        stats.missing_after += sum(
            1 for day in trading if day not in by_day and day not in existing
            and day >= listing.listed_on
        )
        accepted: list[Bar] = []
        rejected: list[QuarantinedRow] = []
        for day in candidates:
            draft = by_day[day]
            previous = [d for d in drafts if d.trade_date is not None and d.trade_date < day]
            batch = ([previous[-1]] if previous else []) + [draft]
            outcome = engine.run(batch)
            if outcome.has_fatal:
                stats.fatal += 1
                stats.rule_counts.update(v.rule_id for v in outcome.fatal)
                rejected.append(QuarantinedRow(draft, outcome.fatal))
                continue
            stats.warned += sum(
                1 for row in outcome.warned if row.draft.trade_date == day
            )
            for row in outcome.quarantined:
                if row.draft.trade_date == day:
                    stats.rule_counts.update(row.rule_ids)
                    rejected.append(row)
            for bar in outcome.clean_zone:
                if bar.trade_date == day:
                    accepted.append(bar)
                    if day in existing:
                        stats.factor_fixed += 1
                    if bar.adj_factor is None:
                        stats.factor_null_landed += 1
        if accepted:
            landed = store_bars(accepted, root=root)
            stats.landed = WriteReport(
                partitions=stats.landed.partitions + landed.partitions,
                added=stats.landed.added + landed.added,
                repaired=stats.landed.repaired + landed.repaired,
                rewritten=stats.landed.rewritten + landed.rewritten,
            )
        if rejected:
            stats.quarantined += len(rejected)
            store_quarantined(rejected, end, root=root)
        if progress is not None and stats.processed % 500 == 0:
            progress(f"[{stats.processed}/{stats.pool}] {symbol} "
                     f"候选累计 {stats.candidates} 新增 {stats.landed.added}")

    stats.no_dump = [symbol for symbol in pool if symbol not in seen]
    return stats


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="zx-daily-backfill",
        description="同花顺 dump 历史窗口回填干净区日线（只补缺失与因子空行）",
    )
    parser.add_argument("--start", type=day_arg, required=True, help="回填窗口首日")
    parser.add_argument("--end", type=day_arg, required=True, help="回填窗口末日")
    parser.add_argument(
        "--dump-file", action="append", required=True, dest="dump_files",
        help="已按窗口过滤的 dump parquet，可多次给（后者覆盖前者同键行）",
    )
    parser.add_argument("--events-file", required=True, help="adjustment-factors parquet")
    parser.add_argument("--symbols", type=symbols_arg, default=None,
                        help="只跑这几只票（小批量试跑）")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        calendar = load_calendar(until=args.end)
        master = read_master().to_master()
        events = hithink_daily.events_from_rows(
            hithink_dumps.event_rows(Path(args.events_file))
        )
        stats = run_backfill(
            start=args.start,
            end=args.end,
            dump_files=[Path(p) for p in args.dump_files],
            events=events,
            master=master,
            calendar=calendar,
            root=config.parquet_dir(),
            symbols=args.symbols,
            progress=lambda line: print(line, flush=True),
        )
    except SourceSchemaError as exc:
        print(f"回填中止：{exc}", file=sys.stderr)
        return 2
    print(stats.markdown(args.start, args.end))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
