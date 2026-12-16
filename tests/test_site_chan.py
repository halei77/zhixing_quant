"""缠论（笔级别）口径测试：包含/分型/笔/中枢/背驰/买卖点，逐条钉住模块 docstring。

准确性是这个指标的全部价值：每条口径选择（笔间隔、MACD 参数、背驰只比面积、
一买只给趋势背驰、未完成笔标未确认、无未来函数）在这里都有对应断言，
改口径先改这里并说明理由。
"""

from itertools import pairwise

from zhixing_quant.site.chan import (
    Bi,
    Candle,
    Zhongshu,
    analyze,
    build_bis,
    build_zhongshus,
    candles_of,
    find_fractals,
    find_signals,
    macd,
    merge_inclusions,
    to_payload,
)


def candle(high: float, low: float, date: str = "2026-01-01") -> Candle:
    mid = (high + low) / 2
    return Candle(date=date, open=mid, high=high, low=low, close=mid)


def path(points: list[float], bars_per_leg: int = 6) -> list[Candle]:
    """折线价格路径 → K线：每段线性插值，高低点为收盘价 ±0.4。

    转折点处自然形成顶/底分型；每段 6 根保证分型中心间隔 ≥ 4，笔能落下。
    """
    closes: list[float] = [points[0]]
    for start, end in pairwise(points):
        for step in range(1, bars_per_leg + 1):
            closes.append(start + (end - start) * step / bars_per_leg)
    return [
        Candle(date=f"d{i}", open=c, high=c + 0.4, low=c - 0.4, close=c)
        for i, c in enumerate(closes)
    ]


def bi(direction: str, start: int, end: int, start_price: float, end_price: float) -> Bi:
    return Bi(
        direction="up" if direction == "up" else "down",
        start_index=start,
        end_index=end,
        start_price=start_price,
        end_price=end_price,
        confirmed=True,
    )


def dummy_candles(n: int) -> list[Candle]:
    return [candle(10, 9, date=f"d{i}") for i in range(n)]


# ── 包含处理 ──────────────────────────────────────────────


def test_inclusion_up_takes_higher_high_and_higher_low() -> None:
    candles = [candle(10, 8), candle(12, 9), candle(11, 9.5), candle(13, 10)]
    merged = merge_inclusions(candles)
    # 第 3 根被第 2 根包含，方向向上（12 > 10）：取高高 (12, 9.5)
    assert [(m.high, m.low) for m in merged] == [(10, 8), (12, 9.5), (13, 10)]
    assert merged[1].start == 1 and merged[1].end == 2
    assert merged[1].high_at == 1 and merged[1].low_at == 2


def test_inclusion_down_takes_lower_high_and_lower_low() -> None:
    candles = [candle(12, 10), candle(11, 8), candle(10.5, 8.5), candle(9, 7)]
    merged = merge_inclusions(candles)
    # 第 3 根被第 2 根包含，方向向下（11 < 12）：取低低 (10.5, 8)
    assert [(m.high, m.low) for m in merged] == [(12, 10), (10.5, 8), (9, 7)]


def test_equal_high_or_low_counts_as_inclusion() -> None:
    candles = [candle(10, 8), candle(12, 9), candle(12, 10), candle(14, 11)]
    merged = merge_inclusions(candles)
    # 等高也算包含：向上合并取 (12, 10)
    assert [(m.high, m.low) for m in merged] == [(10, 8), (12, 10), (14, 11)]


def test_consecutive_inclusions_merge_one_by_one() -> None:
    candles = [candle(10, 8), candle(14, 9), candle(13, 10), candle(12, 10.5), candle(15, 11)]
    merged = merge_inclusions(candles)
    assert [(m.high, m.low) for m in merged] == [(10, 8), (14, 10.5), (15, 11)]
    assert merged[1].start == 1 and merged[1].end == 3


def test_opening_inclusion_direction_looks_ahead() -> None:
    # 开局就包含、后面往下走：方向向下，取低低
    candles = [candle(12, 9), candle(11, 10), candle(9, 7), candle(8, 6)]
    merged = merge_inclusions(candles)
    assert (merged[0].high, merged[0].low) == (11, 9)


# ── 分型与笔 ──────────────────────────────────────────────


def test_fractal_requires_strict_extreme() -> None:
    merged = merge_inclusions([candle(10, 8), candle(12, 10), candle(11, 9), candle(13, 11)])
    fractals = find_fractals(merged)
    assert [(f.kind, f.price) for f in fractals] == [("top", 12), ("bottom", 9)]


def test_bis_alternate_and_last_is_provisional() -> None:
    candles = path([16, 10, 20, 12, 22, 14, 24])
    result = analyze(candles)
    assert [b.direction for b in result.bis] == ["up", "down", "up", "down"]
    assert all(b.confirmed for b in result.bis[:-1])
    assert result.bis[-1].confirmed is False


def test_bi_gap_below_four_merged_bars_does_not_form() -> None:
    # 每段只有 2 根：分型中心间隔 2 < 4，成不了笔
    candles = path([10, 20, 12, 22, 14], bars_per_leg=2)
    assert analyze(candles).bis == ()


def test_same_type_fractal_extends_endpoint() -> None:
    # 顶分型后隔一根又出更高顶分型（中间底分型间隔不够成笔）：端点延伸到新高
    candles = path([10, 20, 18, 24, 12, 22], bars_per_leg=6)
    # 把第二段改短不方便构造，直接用分型序列验证 build_bis 的延伸逻辑
    from zhixing_quant.site.chan import Fractal

    fractals = [
        Fractal("bottom", 0, 0, 10),
        Fractal("top", 6, 6, 20),
        Fractal("bottom", 8, 8, 18),  # 间隔 2，忽略
        Fractal("top", 12, 12, 24),  # 同类更极端，延伸端点
        Fractal("bottom", 18, 18, 12),
    ]
    bis = build_bis(fractals)
    assert [(b.start_price, b.end_price) for b in bis] == [(10, 24), (24, 12)]
    assert candles  # 路径构造本身可用


# ── 中枢 ──────────────────────────────────────────────────


def test_zhongshu_forms_extends_and_renews() -> None:
    bis = [
        bi("down", 0, 5, 20, 10),
        bi("up", 5, 10, 10, 18),
        bi("down", 10, 15, 18, 12),  # 三笔重叠 [12, 18]
        bi("up", 15, 20, 12, 17),  # 与中枢有交集，延伸
        bi("down", 20, 25, 17, 13),  # 延伸
        bi("up", 25, 30, 13, 25),  # 与中枢有交集，仍是延伸（突破 ZG 的那一笔）
        bi("down", 30, 35, 25, 21),  # 整笔在 ZG 之上，中枢结束
        bi("up", 35, 40, 21, 27),
        bi("down", 40, 45, 27, 23),  # 新中枢 [23, 25]
    ]
    zhongshus = build_zhongshus(bis)
    assert len(zhongshus) == 2
    first, second = zhongshus
    assert (first.zd, first.zg) == (12, 18)
    assert (first.start_bi, first.end_bi) == (0, 5)
    assert (second.zd, second.zg) == (23, 25)
    assert second.start_bi == 6


def test_degenerate_overlap_is_not_a_zhongshu() -> None:
    bis = [bi("down", 0, 5, 20, 10), bi("up", 5, 10, 10, 15), bi("down", 10, 15, 15, 15)]
    assert build_zhongshus(bis) == []


# ── MACD 与背驰 ───────────────────────────────────────────


def test_macd_bar_is_twice_dif_minus_dea() -> None:
    dif, dea, bar = macd([float(i) for i in range(1, 40)])
    assert len(dif) == len(dea) == len(bar) == 39
    assert all(abs(b - 2 * (d - e)) < 1e-12 for b, d, e in zip(bar, dif, dea, strict=True))
    assert dif[-1] > 0  # 单调上涨 DIF 为正


def _divergence_setup(trend: bool) -> tuple[list[Candle], list[Bi], list[Zhongshu], list[float]]:
    """两段向下笔：第二段创新低、绿柱面积减半。trend 时附两个下移中枢。"""
    bis = [
        bi("down", 0, 9, 30, 20),
        bi("up", 9, 14, 20, 25),
        bi("down", 14, 23, 25, 18),  # 新低 18 < 20
        bi("up", 23, 28, 18, 24),
        bi("down", 28, 37, 24, 19),  # 回调不破 18
    ]
    macd_bar = [0.0] * 40
    for i in range(10):
        macd_bar[i] = -1.0  # 第一向下笔面积 10
    for i in range(14, 24):
        macd_bar[i] = -0.5  # 第二向下笔面积 5
    zhongshus = []
    if trend:
        zhongshus = [
            Zhongshu(0, 0, 0, 9, zg=28, zd=26, confirmed=True),
            Zhongshu(1, 1, 9, 14, zg=25, zd=23, confirmed=True),
        ]
    return dummy_candles(40), bis, zhongshus, macd_bar


def test_trend_divergence_is_buy1_then_buy2() -> None:
    candles, bis, zhongshus, macd_bar = _divergence_setup(trend=True)
    signals = find_signals(candles, bis, zhongshus, macd_bar)
    kinds = {s.kind: s for s in signals}
    assert kinds["buy1"].label == "一买"
    assert kinds["buy1"].price == 18
    assert kinds["buy2"].label == "二买"
    assert kinds["buy2"].price == 19


def test_range_divergence_is_not_buy1_and_followup_is_like_buy2() -> None:
    candles, bis, zhongshus, macd_bar = _divergence_setup(trend=False)
    signals = find_signals(candles, bis, zhongshus, macd_bar)
    kinds = {s.kind for s in signals}
    assert "buy1" not in kinds and "buy2" not in kinds
    assert "divergence_buy" in kinds
    assert "buy2_like" in kinds


def test_no_divergence_when_area_grows() -> None:
    candles, bis, zhongshus, macd_bar = _divergence_setup(trend=True)
    macd_bar = [-2.0 if 14 <= i < 24 else v for i, v in enumerate(macd_bar)]
    signals = find_signals(candles, bis, zhongshus, macd_bar)
    assert not {s.kind for s in signals} & {"buy1", "divergence_buy"}


def test_sell1_and_sell2_mirror() -> None:
    bis = [
        bi("up", 0, 9, 10, 20),
        bi("down", 9, 14, 20, 15),
        bi("up", 14, 23, 15, 22),  # 新高
        bi("down", 23, 28, 22, 16),
        bi("up", 28, 37, 16, 21),  # 反弹不破 22
    ]
    macd_bar = [0.0] * 40
    for i in range(10):
        macd_bar[i] = 1.0
    for i in range(14, 24):
        macd_bar[i] = 0.5
    zhongshus = [
        Zhongshu(0, 0, 0, 9, zg=14, zd=12, confirmed=True),
        Zhongshu(1, 1, 9, 14, zg=17, zd=15, confirmed=True),
    ]
    signals = find_signals(dummy_candles(40), bis, zhongshus, macd_bar)
    kinds = {s.kind for s in signals}
    assert "sell1" in kinds and "sell2" in kinds


def test_buy3_pullback_stays_above_zhongshu() -> None:
    bis = [
        bi("down", 0, 5, 20, 10),
        bi("up", 5, 10, 10, 18),
        bi("down", 10, 15, 18, 12),  # 中枢 [12, 18]
        bi("up", 15, 20, 12, 26),  # 离开中枢
        bi("down", 20, 25, 26, 20),  # 回调低点 20 > ZG 18
    ]
    zhongshus = build_zhongshus(bis)
    signals = find_signals(dummy_candles(30), bis, zhongshus, [0.0] * 30)
    kinds = {s.kind: s for s in signals}
    assert kinds["buy3"].label == "三买"
    assert kinds["buy3"].price == 20


def test_sell3_rebound_stays_below_zhongshu() -> None:
    bis = [
        bi("up", 0, 5, 10, 20),
        bi("down", 5, 10, 20, 12),
        bi("up", 10, 15, 12, 18),  # 中枢 [12, 18]
        bi("down", 15, 20, 18, 4),  # 离开中枢
        bi("up", 20, 25, 4, 10),  # 反弹高点 10 < ZD 12
    ]
    zhongshus = build_zhongshus(bis)
    signals = find_signals(dummy_candles(30), bis, zhongshus, [0.0] * 30)
    assert "sell3" in {s.kind for s in signals}


def test_like_buy2_inside_zhongshu() -> None:
    bis = [
        bi("down", 0, 5, 20, 10),
        bi("up", 5, 10, 10, 18),
        bi("down", 10, 15, 18, 12),  # 低点抬高 10 → 12，中枢内
        bi("up", 15, 20, 12, 17),
        bi("down", 20, 25, 17, 13),
    ]
    zhongshus = build_zhongshus(bis)
    signals = find_signals(dummy_candles(30), bis, zhongshus, [0.0] * 30)
    like = [s for s in signals if s.kind == "buy2_like"]
    assert like and like[0].label == "类二买"


# ── 无未来函数与 payload ──────────────────────────────────


def test_confirmed_signals_do_not_repaint_under_truncation() -> None:
    candles = path([30, 18, 24, 14, 20, 11, 17, 9, 16, 22, 15, 26, 19, 30, 24, 34])
    full = analyze(candles)
    full_confirmed = {(s.kind, s.index, s.price) for s in full.signals if s.confirmed}
    full_bis = {(b.start_index, b.end_index, b.end_price) for b in full.bis if b.confirmed}
    for cut in range(30, len(candles), 7):
        partial = analyze(candles[:cut])
        for signal in partial.signals:
            if signal.confirmed:
                assert (signal.kind, signal.index, signal.price) in full_confirmed, (
                    f"截断到 {cut} 时已确认信号 {signal.kind}@{signal.index} 在全量里不存在/移位"
                )
        for b in partial.bis:
            if b.confirmed:
                assert (b.start_index, b.end_index, b.end_price) in full_bis


def test_payload_shifts_indices_to_display_window() -> None:
    candles = path([10, 20, 12, 22, 14, 24, 16, 26])
    result = analyze(candles)
    offset = len(candles) - 20
    payload = to_payload(result, basis_bars=len(candles), display_offset=offset)
    assert payload["level"] == "笔级别"
    assert len(payload["macd"]) == 20  # type: ignore[arg-type]
    signals = payload["signals"]
    assert isinstance(signals, list)
    assert all(s["index"] >= 0 for s in signals)


def test_candles_of_rejects_non_numeric() -> None:
    import pytest

    with pytest.raises(ValueError, match="不是数字"):
        candles_of([{"date": "d", "open": "x", "high": 1, "low": 1, "close": 1}])


def test_too_few_candles_returns_empty_structure() -> None:
    result = analyze([candle(10, 9), candle(11, 10)])
    assert result.bis == () and result.signals == ()
    assert len(result.macd_bar) == 2
