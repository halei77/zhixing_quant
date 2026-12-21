"""同花顺 dump 每日同步供给方（ADR-0027 修订：同花顺有的优先）。

一次运行只发个位数请求：下 `daily-k-10d` + `adjustment-factors` 两个文件，
本地解析成全市场待判定行，逐票供给 `jobs.daily.collect` 的 `draft_fetch`。
dump 里没有的票返回 None 落回 akshare 逐只兜底；已登记停牌且 dump 缺行的票
按日历+停牌登记补停牌行（`is_suspended` 推导，不猜——无登记不补）。

因子锚：干净区该票末行因子（`storage.query.factors_for` 阶梯末点）。锚的
日期取阶梯末点生效日——锚后发生的除权事件由推导补上；锚与窗口之间若有
事件而窗口内无前收，推导整票放弃因子（R005 报"没有因子"），不拼凑。
新股（干净区无行且上市日在窗口内）锚 1.0。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import date
from pathlib import Path

from zhixing_quant import config
from zhixing_quant.domain.bar import BarDraft
from zhixing_quant.domain.calendar import TradingCalendar
from zhixing_quant.domain.security import SecurityMaster
from zhixing_quant.sources.hithink import daily as hithink_daily
from zhixing_quant.sources.hithink import dumps as hithink_dumps
from zhixing_quant.sources.hithink.client import HithinkClient
from zhixing_quant.sources.jobs.daily import DraftFetcher
from zhixing_quant.storage import query as storage_query

#: 因子锚读取边界：symbol → (因子, 生效日) 或 None。测试注入假锚，不碰盘。
AnchorReader = Callable[[str], tuple[float, date] | None]


def clean_zone_anchor(symbol: str) -> tuple[float, date] | None:
    """干净区末行因子锚。无行/无因子给 None（推导留空交 R005，不冒充）。"""
    ladder = storage_query.factors_for(symbol)
    if not ladder:
        return None
    last = ladder[-1]
    return last.factor, last.effective_on


def build_draft_fetcher(
    *,
    client: HithinkClient,
    master: SecurityMaster,
    calendar: TradingCalendar,
    workdir: Path | None = None,
    anchor_reader: AnchorReader = clean_zone_anchor,
    symbols: Sequence[str] | None = None,
) -> DraftFetcher:
    """下载并解析 dump，返回逐票供给函数。下载失败抛 `HithinkUnavailable`——
    整批失败要在开跑前响，由 CLI 决定退回 akshare 全量还是中止，不逐票装没事。
    """
    directory = workdir if workdir is not None else config.data_root() / "hithink"
    daily_path = client.download_dump("daily-k-10d", directory / "daily-k-10d.parquet")
    events_path = client.download_dump(
        "adjustment-factors", directory / "adjustment-factors.parquet"
    )
    rows = hithink_dumps.daily_rows(daily_path)
    events = hithink_daily.events_from_rows(hithink_dumps.event_rows(events_path))
    pool = list(symbols) if symbols is not None else [item.code for item in master.listings]
    anchors: dict[str, tuple[float, date]] = {}
    for symbol in pool:
        anchor = anchor_reader(symbol)
        if anchor is not None:
            anchors[symbol] = anchor
    grouped = hithink_daily.dump_drafts(rows, events=events, anchors=anchors)

    def fetch(symbol: str, start: date, end: date) -> list[BarDraft] | None:
        drafts = [
            draft
            for draft in grouped.get(symbol, [])
            if draft.trade_date is not None and start <= draft.trade_date <= end
        ]
        if drafts:
            return drafts
        # dump 缺行：已登记停牌覆盖窗口内交易日才补停牌行，否则落回 akshare
        # （源漏票与停牌同形，无登记不猜）。
        trading = [day for day in calendar.days if start <= day <= end]
        if trading and all(master.suspended_on(symbol, day) for day in trading):
            anchor = anchors.get(symbol)
            prev_close = _prev_close(grouped.get(symbol, []), start)
            filled = hithink_daily.suspended_drafts(
                symbol,
                trading,
                prev_close=prev_close,
                adj_factor=anchor[0] if anchor else None,
            )
            return filled or None
        return None

    return fetch


def _prev_close(drafts: Sequence[BarDraft], start: date) -> float | None:
    """窗口之前最后一根 dump 行的收盘（停牌补行的钉价）。没有就 None，不编。"""
    before = [
        draft
        for draft in drafts
        if draft.trade_date is not None and draft.trade_date < start and draft.close
    ]
    if not before:
        return None
    return max(before, key=lambda draft: draft.trade_date or date.min).close
