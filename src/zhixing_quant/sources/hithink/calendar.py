"""同花顺交易日历适配器：calendar/trading-days → `TradingCalendar`（ADR-0027）。

探针实测：滚动近 1 年、含未来日期（20251219–20261218，242 日）。
这决定了它的位次：**未来段优先用它**（sina 日历只到今天，未来交易日
要靠它或人工），**历史段替代不了** sina 全史档案——R006 判历史缺失
靠的是长日历，拿滚动 1 年去判三年前的数据等于判据被截断。
合并口径在抓取边界（capture 工具 union 两源），本层只解析。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from zhixing_quant.domain.calendar import TradingCalendar
from zhixing_quant.sources.rows import SourceSchemaError, to_date


def calendar_from_data(data: Mapping[str, object]) -> TradingCalendar:
    """信封 `data` → 日历。任一行解析不出整批拒收（与 akshare 日历同一纪律：
    日历少一天改的是 R006 判据本身，不静默丢行）。"""
    raw_items = data.get("item")
    if not isinstance(raw_items, Sequence) or not raw_items:
        raise SourceSchemaError("同花顺日历回了 0 行：空日历会让每个交易日判定都变成 False")
    days = []
    for position, row in enumerate(raw_items):
        raw = row.get("date") if isinstance(row, Mapping) else None
        day = to_date(raw)
        if day is None:
            raise SourceSchemaError(
                f"同花顺日历第 {position} 行的日期 {raw!r} 解析不出来：不静默丢行"
            )
        days.append(day)
    return TradingCalendar(days)
