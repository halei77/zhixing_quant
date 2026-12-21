"""同花顺快照适配器：个股/指数快照 → 契约行（ADR-0027）。

探针实测两条坑，写进形状里而不是靠调用方记性：

- **静默丢代码**：越界/未知代码直接从 `item` 消失、不报错，`total` 只计返回数。
  所以解析入口必须拿到请求清单，返回 `SnapshotResult.missing` 显式报告丢了谁。
- **`timestamp` 是服务器时间不是数据时间**（周六探针显示周六）：这里根本不收
  它进契约，免得下游拿它判新鲜度。数据是哪天的，由价格与交易日历判。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import NamedTuple

from zhixing_quant.sources.rows import to_float


class Snapshot(NamedTuple):
    """一只证券的快照。`volume` 股、`turnover` 元；指数同口径（探针实测）。"""

    thscode: str
    last_price: float | None
    prev_price: float | None
    open_price: float | None
    high_price: float | None
    low_price: float | None
    price_change: float | None
    price_change_ratio_pct: float | None
    volume: float | None
    turnover: float | None


@dataclass(frozen=True)
class SnapshotResult:
    """快照一批：拿到的 + 被源静默丢掉的。丢代码不许无声（ADR-0027 决定 6）。"""

    items: tuple[Snapshot, ...]
    missing: tuple[str, ...]


def snapshots_from_data(
    data: Mapping[str, object], *, requested: Sequence[str]
) -> SnapshotResult:
    """信封 `data` → 快照批。`requested` 是请求时的 thscode 清单（比对基准）。"""
    raw_items = data.get("item")
    items: list[Snapshot] = []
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
                Snapshot(
                    thscode=thscode,
                    last_price=to_float(row.get("last_price")),
                    prev_price=to_float(row.get("prev_price")),
                    open_price=to_float(row.get("open_price")),
                    high_price=to_float(row.get("high_price")),
                    low_price=to_float(row.get("low_price")),
                    price_change=to_float(row.get("price_change")),
                    price_change_ratio_pct=to_float(row.get("price_change_ratio_pct")),
                    volume=to_float(row.get("volume")),
                    turnover=to_float(row.get("turnover")),
                )
            )
    missing = tuple(code for code in requested if code not in seen)
    return SnapshotResult(items=tuple(items), missing=missing)
