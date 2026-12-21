"""同花顺估值快照与财务三表适配器（ADR-0027 决定 4：只当骨架）。

两条实测边界决定形状：

- 估值只有最新快照 5 字段（pe_ttm/pe_mrq/pb_mrq/ps_ttm/pcf_ttm），无历史——
  替代不了转接源 `daily_basic` 历史序列，只能作当日参考；名称会被截断
  （探针实测 `XD贵州茅`），不进契约当证券名用。
- 财务三表 `report_date_ms` **不是点时披露日**：旧报告期被最新一期比较
  报表日期覆盖（2025Q3 显示 2026-10-31，与 2026Q3 同日）。字段在契约里
  直接命名 `report_date_untrusted`，谁想拿它做点时判断先过这道命名关；
  Forward PE 正源仍是转接源（ADR-0014），本层不假装有发布日。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import NamedTuple

from zhixing_quant.sources.hithink.daily import date_of_ms
from zhixing_quant.sources.rows import to_float


class Valuation(NamedTuple):
    """估值快照一行。无日期字段：源给的 timestamp 是服务器时间，不收。"""

    thscode: str
    pe_ttm: float | None
    pe_mrq: float | None
    pb_mrq: float | None
    ps_ttm: float | None
    pcf_ttm: float | None


@dataclass(frozen=True)
class ValuationResult:
    items: tuple[Valuation, ...]
    #: 被源静默丢掉的请求代码（与快照同一纪律：丢代码显式报告）。
    missing: tuple[str, ...]


def valuations_from_data(
    data: Mapping[str, object], *, requested: Sequence[str]
) -> ValuationResult:
    raw_items = data.get("item")
    items: list[Valuation] = []
    seen: set[str] = set()
    if isinstance(raw_items, Sequence):
        for row in raw_items:
            if not isinstance(row, Mapping):
                continue
            thscode = str(row.get("thscode") or "")
            if not thscode:
                continue
            seen.add(thscode)
            items.append(
                Valuation(
                    thscode=thscode,
                    pe_ttm=to_float(row.get("pe_ttm")),
                    pe_mrq=to_float(row.get("pe_mrq")),
                    pb_mrq=to_float(row.get("pb_mrq")),
                    ps_ttm=to_float(row.get("ps_ttm")),
                    pcf_ttm=to_float(row.get("pcf_ttm")),
                )
            )
    return ValuationResult(
        items=tuple(items),
        missing=tuple(code for code in requested if code not in seen),
    )


class FinancialPeriod(NamedTuple):
    """财务三表一个报告期。数值字段原样保留在 `fields`（源字段名 → float/None），
    骨架层不逐字段建模——逐表验收（ADR-0015）时再钉契约。

    `report_date_untrusted` 见模块说明：不是披露日，禁作点时可见性依据。
    """

    fiscal_year: int | None
    fiscal_period: str
    period_end: date | None
    report_date_untrusted: date | None
    fields: Mapping[str, float | None]


_SKIP_FIELDS = {"fiscal_year", "fiscal_period", "period_end_ms", "report_date_ms", "thscode"}


def financial_periods_from_data(data: Mapping[str, object]) -> tuple[FinancialPeriod, ...]:
    """三表信封 `data` → 报告期序列（保源序，通常倒序）。"""
    raw_items = data.get("item")
    out: list[FinancialPeriod] = []
    if not isinstance(raw_items, Sequence):
        return ()
    for row in raw_items:
        if not isinstance(row, Mapping):
            continue
        year = to_float(row.get("fiscal_year"))
        out.append(
            FinancialPeriod(
                fiscal_year=int(year) if year is not None else None,
                fiscal_period=str(row.get("fiscal_period") or ""),
                period_end=date_of_ms(row.get("period_end_ms")),
                report_date_untrusted=date_of_ms(row.get("report_date_ms")),
                fields={
                    key: to_float(value)
                    for key, value in row.items()
                    if key not in _SKIP_FIELDS
                },
            )
        )
    return tuple(out)
