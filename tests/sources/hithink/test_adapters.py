"""同花顺快照/代码表/日历/估值/财务适配器：丢代码显式、披露日不可信命名。"""

from __future__ import annotations

from datetime import date

import pytest

from zhixing_quant.sources.hithink.calendar import calendar_from_data
from zhixing_quant.sources.hithink.fundamentals import (
    financial_periods_from_data,
    valuations_from_data,
)
from zhixing_quant.sources.hithink.master import listings_from_data
from zhixing_quant.sources.hithink.snapshot import snapshots_from_data
from zhixing_quant.sources.rows import SourceSchemaError


def test_snapshot_reports_silently_dropped_codes() -> None:
    data = {
        "total": 1,
        "item": [
            {
                "thscode": "600519.SH",
                "last_price": 1516.44,
                "prev_price": 1486.4,
                "volume": 3347004,
                "turnover": 5044426000,
            }
        ],
    }
    result = snapshots_from_data(data, requested=["600519.SH", "513050.SH"])
    assert result.items[0].last_price == 1516.44
    assert result.missing == ("513050.SH",)


def test_listings_map_to_master_contract() -> None:
    data = {
        "item": [
            {
                "thscode": "600519.SH",
                "name": "贵州茅台",
                "list_date": "2001-08-27",
                "exchange": "SH",
            },
            {
                "thscode": "920002.BJ",
                "name": "万达轴承",
                "list_date": "2024-05-30",
                "exchange": "BJ",
            },
            {
                "thscode": "900901.SH",
                "name": "B股样本",
                "list_date": "2000-01-01",
                "exchange": "SH",
            },
        ]
    }
    load = listings_from_data(data)
    assert [item.code for item in load.listings] == ["600519", "920002"]
    assert len(load.skipped) == 1  # B 股跳过带原因，不静默


def test_calendar_rejects_bad_rows_and_empty() -> None:
    calendar = calendar_from_data({"item": [{"date": "20261218"}, {"date": "20261221"}]})
    assert calendar.is_trading_day(date(2026, 12, 18))
    with pytest.raises(SourceSchemaError):
        calendar_from_data({"item": [{"date": "not-a-date"}]})
    with pytest.raises(SourceSchemaError):
        calendar_from_data({"item": []})


def test_valuation_missing_codes_reported() -> None:
    data = {"item": [{"thscode": "600519.SH", "pe_ttm": 23.07, "pb_mrq": 6.99}]}
    result = valuations_from_data(data, requested=["600519.SH", "000001.SZ"])
    assert result.items[0].pe_ttm == 23.07
    assert result.missing == ("000001.SZ",)


def test_financial_report_date_is_named_untrusted() -> None:
    data = {
        "item": [
            {
                "thscode": "600519.SH",
                "fiscal_year": 2025,
                "fiscal_period": "Q3",
                "period_end_ms": 1759248000000,  # 2025-10-01 CST 前后，见断言
                "report_date_ms": 1793376000000,
                "net_profit": 123.0,
            }
        ]
    }
    periods = financial_periods_from_data(data)
    assert periods[0].fiscal_period == "Q3"
    assert periods[0].fields["net_profit"] == 123.0
    # 字段名即警告：不是披露日
    assert periods[0].report_date_untrusted is not None
    assert periods[0].period_end is not None
    assert periods[0].report_date_untrusted > periods[0].period_end
