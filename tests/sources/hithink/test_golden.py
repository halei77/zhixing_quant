"""同花顺 L2 黄金样本：2026-12-19 探针真实响应 → 期望解析（04 §五）。

样本在 `tests/golden/hithink_probe_20261219.json`（脱敏：无 key、无预签名 URL）。
期望值在本文件独立写死，不 import 适配器生成——映射改坏了这里红。
20 行 dump 样本同时是 04 §五 对账的离线一半：快照收盘 vs dump 收盘同源自洽；
akshare 锚点对账需联网，卡点写在 04 §五同花顺专项，不在这里假装做过。
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from zhixing_quant.sources.hithink.daily import dump_drafts, events_from_rows
from zhixing_quant.sources.hithink.fundamentals import valuations_from_data
from zhixing_quant.sources.hithink.snapshot import snapshots_from_data

GOLDEN = Path(__file__).resolve().parents[2] / "golden" / "hithink_probe_20261219.json"


@pytest.fixture(scope="module")
def golden() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(GOLDEN.read_text(encoding="utf-8"))
    return data


def test_snapshot_golden_and_dropped_codes(golden: dict[str, Any]) -> None:
    result = snapshots_from_data(
        golden["snapshot_data"], requested=golden["snapshot_requested"]
    )
    assert [item.thscode for item in result.items] == [
        "600519.SH",
        "000001.SZ",
        "300308.SZ",
    ]
    # 探针实测：北交所旧代码与 ETF 被静默丢弃，必须显式报出来
    assert result.missing == ("430047.BJ", "513050.SH")
    moutai = result.items[0]
    assert moutai.last_price == 1516.44
    assert moutai.prev_price == 1486.4  # 除息参考价：1512.00 − 25.6
    assert moutai.volume == 3347004


def test_index_and_bj_snapshot_golden(golden: dict[str, Any]) -> None:
    index = snapshots_from_data(
        golden["index_snapshot_data"],
        requested=["000001.SH", "399006.SZ", "000300.SH"],
    )
    assert index.missing == ()
    assert index.items[0].last_price == 3619.74
    bj = snapshots_from_data(
        golden["bj_snapshot_data"], requested=["920002.BJ", "920118.BJ"]
    )
    assert bj.missing == ()
    assert bj.items[0].last_price == 44.18


def test_dump_rows_golden_twenty_samples(golden: dict[str, Any]) -> None:
    rows = golden["dump_rows"]
    assert len(rows) == 20
    grouped = dump_drafts(rows)
    moutai = grouped["600519"]
    assert len(moutai) == 10
    assert moutai[-1].trade_date == date(2026, 12, 18)
    assert moutai[-1].close == 1516.44
    assert moutai[-1].volume == 3347004
    assert moutai[-1].source == "hithink_daily"
    # 同源自洽：dump 末根收盘 == 快照 last_price（akshare 锚点对账待联网补）
    snapshot = snapshots_from_data(
        golden["snapshot_data"], requested=golden["snapshot_requested"]
    )
    assert moutai[-1].close == snapshot.items[0].last_price
    ping_an = grouped["000001"]
    assert ping_an[-1].close == snapshot.items[1].last_price


def test_event_rows_golden(golden: dict[str, Any]) -> None:
    events = events_from_rows(golden["event_rows"])
    assert events[0].symbol == "600519"
    assert events[0].ex_date == date(2026, 12, 18)
    assert events[0].dividend_per_share == 25.6


def test_valuation_golden(golden: dict[str, Any]) -> None:
    result = valuations_from_data(
        golden["valuation_data"], requested=["600519.SH", "000001.SZ"]
    )
    assert result.missing == ()
    assert result.items[0].pe_ttm == pytest.approx(23.072742)
    assert result.items[1].pb_mrq == pytest.approx(0.476293)
