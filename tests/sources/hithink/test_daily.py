"""同花顺日线适配器：日期口径、因子推导、停牌补行纪律。"""

from __future__ import annotations

from datetime import date

import pytest

from zhixing_quant.sources.hithink.daily import (
    AdjustmentEvent,
    code_of_thscode,
    date_of_ms,
    dump_drafts,
    event_multiplier,
    historical_drafts,
    index_daily_drafts,
    ms_of_date,
    suspended_drafts,
    thscode_of,
)

# 探针锚点：1797523200000 = 2026-12-18 00:00 CST（茅台除息日）。
EX_MS = 1797523200000


def _row(day_ms: int, close: float) -> dict[str, object]:
    return {
        "thscode": "600519.SH",
        "date_ms": day_ms,
        "open_price": close,
        "high_price": close,
        "low_price": close,
        "close_price": close,
        "volume": 1000.0,
        "turnover": close * 1000,
    }


def test_date_ms_is_shanghai_midnight() -> None:
    assert date_of_ms(EX_MS) == date(2026, 12, 18)
    assert ms_of_date(date(2026, 12, 18)) == EX_MS
    assert date_of_ms(None) is None
    assert date_of_ms("garbage") is None


def test_thscode_round_trip_and_rejects() -> None:
    assert thscode_of("600519") == "600519.SH"
    assert thscode_of("000001") == "000001.SZ"
    assert thscode_of("920002") == "920002.BJ"
    assert code_of_thscode("300308.SZ") == "300308"
    with pytest.raises(ValueError, match="thscode"):
        code_of_thscode("932000.CSI")


def test_historical_factor_from_backward_frame() -> None:
    raw = [_row(EX_MS, 1516.44)]
    backward = [_row(EX_MS, 10481.968237968169)]
    drafts = historical_drafts(raw, backward, symbol="600519")
    assert drafts[0].trade_date == date(2026, 12, 18)
    assert drafts[0].adj_factor == pytest.approx(10481.968237968169 / 1516.44)
    # 无后复权帧：因子留 None，不拿 1.0 冒充
    assert historical_drafts(raw, symbol="600519")[0].adj_factor is None


def test_index_volume_converted_to_hands() -> None:
    rows = [_row(EX_MS, 3619.74)]
    rows[0]["volume"] = 42300935000.0
    drafts = index_daily_drafts(rows, symbol="000001.SH")
    assert drafts[0].volume == 423009350.0
    assert drafts[0].source == "hithink_index_daily"


def test_event_multiplier_matches_probe_anchor() -> None:
    event = AdjustmentEvent("600519", date(2026, 12, 18), 25.6, 0.0, 0.0, 0.0)
    # 昨收 1512.00，除权参考价 1486.40（快照 prev_price 逐分相等）
    assert event_multiplier(event, 1512.0) == pytest.approx(1512.0 / 1486.4)
    bonus = AdjustmentEvent("000001", date(2026, 6, 1), 0.3, 0.4, 0.0, 0.0)
    assert event_multiplier(bonus, 10.0) == pytest.approx(10.0 / ((10.0 - 0.3) / 1.4))
    assert event_multiplier(event, 0.0) is None


def test_derive_factors_anchors_and_steps() -> None:
    day = 86400000
    rows = [_row(EX_MS - day, 1512.0), _row(EX_MS, 1516.44)]
    grouped = dump_drafts(
        rows,
        events=[AdjustmentEvent("600519", date(2026, 12, 18), 25.6, 0.0, 0.0, 0.0)],
        anchors={"600519": (6.8, date(2026, 12, 16))},
    )
    drafts = grouped["600519"]
    assert drafts[0].adj_factor == pytest.approx(6.8)
    assert drafts[1].adj_factor == pytest.approx(6.8 * 1512.0 / 1486.4)


def test_derive_factors_without_anchor_stays_none() -> None:
    grouped = dump_drafts([_row(EX_MS, 1516.44)])
    assert grouped["600519"][0].adj_factor is None


def test_derive_factors_event_before_window_abandons() -> None:
    # 事件在窗口首日之前且锚没含它：前收无从得知，整票因子留 None
    rows = [_row(EX_MS, 1516.44)]
    grouped = dump_drafts(
        rows,
        events=[AdjustmentEvent("600519", date(2026, 12, 18), 25.6, 0.0, 0.0, 0.0)],
        anchors={"600519": (6.8, date(2026, 12, 16))},
    )
    assert grouped["600519"][0].adj_factor is None


def test_suspended_drafts_require_prev_close() -> None:
    drafts = suspended_drafts(
        "600519", [date(2026, 12, 18)], prev_close=1512.0, adj_factor=6.8
    )
    assert drafts[0].is_suspended
    assert drafts[0].close == 1512.0
    assert drafts[0].volume == 0.0
    assert suspended_drafts("600519", [date(2026, 12, 18)], prev_close=None, adj_factor=None) == []
