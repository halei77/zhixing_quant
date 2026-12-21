"""同花顺代码表适配器：tickers/list → `Listing` 行（ADR-0027）。

探针实测：A股 5587 只（SH/SZ/BJ 全覆盖，含北交所——akshare 没有 BSE 名单、
现役靠 relay 补），ETF 1777 只；但 `end_date`/`last_trade_date` 全空，
**没有退市股**。所以这份名单只能当"当前在册"用：股票池 PIT 还原与退市
区间仍靠既有主数据档案，本源不替代那一半（与全量 dump 同一条幸存者边界）。

行形状映射到 akshare 主数据适配器的别名口径（code/name/list_date），
`listings_from_rows` 的跳过/拒收纪律原样复用，不另立一份判定。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from zhixing_quant.sources.akshare.master import MasterLoad, listings_from_rows
from zhixing_quant.sources.hithink.daily import code_of_thscode


def listing_rows(data: Mapping[str, object]) -> list[dict[str, object]]:
    """信封 `data`（asset_type=a-share）→ 主数据源行（code/name/list_date）。

    thscode 形状不对的行原样留着（code 给原文）：跳过与计数是
    `listings_from_rows` 的事，这里先丢等于把"源给了怪行"洗没。
    """
    raw_items = data.get("item")
    rows: list[dict[str, object]] = []
    if not isinstance(raw_items, Sequence):
        return rows
    for row in raw_items:
        if not isinstance(row, Mapping):
            continue
        thscode = str(row.get("thscode") or "")
        try:
            code: object = code_of_thscode(thscode)
        except ValueError:
            code = thscode
        rows.append(
            {
                "code": code,
                "name": row.get("name"),
                "list_date": row.get("list_date"),
                "exchange": row.get("exchange"),
            }
        )
    return rows


def listings_from_data(data: Mapping[str, object]) -> MasterLoad:
    """代码表 → `MasterLoad`（跳过行带原因，与 akshare 名单同一契约）。"""
    return listings_from_rows(listing_rows(data))
