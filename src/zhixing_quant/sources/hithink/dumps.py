"""Market Dump Parquet 解析：文件 → 源行（ADR-0027）。

下载在 `client.download_dump`（预签名 URL 不落盘），这里只读已落盘的 Parquet。
用 DuckDB 读（项目既有依赖）而不是引入 pyarrow：列形状由 SELECT 钉死，
源改列名时这里先响，不把半截行喂给门禁。

行形状（2026-12-19 探针实测）：
- daily-k / daily-k-10d：thscode/currency/interval/adjusted/date_ms/
  open_price/high_price/low_price/close_price/volume(股)/turnover(元)，
  未复权、无因子列、停牌缺行、无零成交行。
- adjustment-factors：thscode/ticker/ex_date_ms/dividend_per_share/
  per_share_bonus/allotment_ratio/allotment_price/currency，回溯 1991 年。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from zhixing_quant.sources.rows import Rows, SourceSchemaError

_DAILY_COLUMNS = (
    "thscode",
    "date_ms",
    "open_price",
    "high_price",
    "low_price",
    "close_price",
    "volume",
    "turnover",
)
_EVENT_COLUMNS = (
    "thscode",
    "ex_date_ms",
    "dividend_per_share",
    "per_share_bonus",
    "allotment_ratio",
    "allotment_price",
)


def _read(path: Path, columns: tuple[str, ...]) -> Rows:
    if not path.is_file():
        raise SourceSchemaError(f"dump 文件不在 {path}：先下载（client.download_dump）再解析")
    import duckdb

    connection: Any = duckdb.connect()
    try:
        cursor = connection.execute(
            f"SELECT {', '.join(columns)} FROM read_parquet(?)", [str(path)]
        )
        fetched = cursor.fetchall()
    except Exception as exc:
        raise SourceSchemaError(f"dump {path.name} 解析失败（列形状变了？）：{exc}") from exc
    finally:
        connection.close()
    return [dict(zip(columns, row, strict=True)) for row in fetched]


def daily_rows(path: Path) -> Rows:
    """daily-k / daily-k-10d Parquet → 源行（全市场混排，分组在 `daily.dump_drafts`）。"""
    return _read(path, _DAILY_COLUMNS)


def event_rows(path: Path) -> Rows:
    """adjustment-factors Parquet → 复权事件源行（解析在 `daily.events_from_rows`）。"""
    return _read(path, _EVENT_COLUMNS)
