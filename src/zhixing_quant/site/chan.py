"""缠论指标（笔级别）：包含处理 → 分型 → 笔 → 中枢 → 背驰 → 买卖点，纯计算，不碰盘不联网。

口径（改任何一条都要同步改测试与页面文案，准确性优先于功能堆叠）：

- **级别**：只做到**笔级别**——中枢由笔构成，不做线段划分。页面与 API 字段都标注
  「笔级别」，不得冒充完整线段级别缠论。
- **包含处理**：按缠中说禅原著，方向由包含发生前最后两根非包含K线的高点决定，
  向上取「高高」、向下取「低低」；等高/等低也算包含（一根的高低点同时不低于/
  不高于另一根即包含）。开局前两根就包含、方向无从判定时，看后面第一根不被
  合并区间包含的K线定方向，再没有就按向上——这是全模块唯一一处「猜」，且只
  影响序列最开头。
- **分型**：包含处理后的三根K线，顶分型中间高点严格最高、底分型中间低点严格
  最低；相邻同类分型只留更极端的一个。
- **笔**：顶底分型交替，分型中心在包含处理后K线序列中的下标间隔 ≥ 4（等价于
  两个分型之间至少有一根不属于任一分型的独立K线，原著口径）。最后一笔没有
  被下一笔确认，标 `confirmed=False`（未完成笔），其端点仍可延伸——未完成笔
  上的信号同样标未确认，不得与已确认信号混同。
- **中枢**：连续三笔重叠区间 [ZD, ZG] = [max(三笔低点), min(三笔高点)]，
  要求 ZG > ZD（等值是退化区间，不算中枢）；后续笔与 [ZD, ZG] 有交集即延伸，
  整笔落在区间外即中枢结束，该笔参与下一个中枢的寻找（中枢新生）。
- **背驰**：MACD(12, 26, 9)，柱 = 2×(DIF−DEA)（国内行情软件口径）；一笔的力度
  取该笔区间内同向柱面积（向上笔取正柱和、向下笔取负柱绝对值和）。同向笔
  创新极值而面积严格小于前一同向笔，即背驰。不另设面积阈值——原著只说力度
  减弱，拍一个 0.8 之类的数出来就是编口径。
- **一买/一卖只给趋势背驰**：背驰发生前至少已有两个中枢且中枢区间同向移动
  （下跌中后一中枢 ZG 低于前一中枢 ZG）；不满足的只标「盘整背驰买/卖点」，
  不冒充一买。二买须在一买之后回调不破一买低点；盘整背驰后的更高低点、
  以及同一中枢内低点抬高，只标「类二买」。三买是离开中枢的向上笔之后，
  回调笔低点仍在 ZG 之上。卖点镜像。
- **无未来函数**：已确认信号只依赖其所在笔及之前的K线；截断数据重算，
  已确认信号不消失、不移位（tests/test_site_chan.py 有专门测试钉住）。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

Direction = Literal["up", "down"]
FractalKind = Literal["top", "bottom"]


@dataclass(frozen=True)
class Candle:
    """一根原始K线。`date` 只作信号标注用，计算只看 OHLC。"""

    date: str
    open: float
    high: float
    low: float
    close: float


@dataclass(frozen=True)
class Merged:
    """包含处理后的一根K线，记住它吞了哪几根原始K线、极值出在哪一根。

    分型/笔的端点要落回原始K线下标画图，极值下标就是落点——用合并区间的
    起止下标代替，笔的端点会画到错误的那根K线上。
    """

    start: int
    end: int
    high: float
    low: float
    high_at: int
    low_at: int


@dataclass(frozen=True)
class Fractal:
    kind: FractalKind
    merged_index: int  # 中心在包含处理后序列中的下标，笔间隔按这个数
    index: int  # 极值所在的原始K线下标
    price: float


@dataclass(frozen=True)
class Bi:
    direction: Direction
    start_index: int
    end_index: int
    start_price: float
    end_price: float
    confirmed: bool

    @property
    def high(self) -> float:
        return max(self.start_price, self.end_price)

    @property
    def low(self) -> float:
        return min(self.start_price, self.end_price)


@dataclass(frozen=True)
class Zhongshu:
    start_bi: int
    end_bi: int
    start_index: int
    end_index: int
    zg: float
    zd: float
    confirmed: bool


@dataclass(frozen=True)
class Signal:
    kind: str  # buy1/buy2/buy3/buy2_like/sell1/.../divergence_buy/divergence_sell
    label: str
    index: int
    date: str
    price: float
    confirmed: bool
    reason: str
    bi_start_index: int  # 信号所在笔的起止原始下标，副图高亮背驰段用
    bi_end_index: int


@dataclass(frozen=True)
class ChanResult:
    bis: tuple[Bi, ...]
    zhongshus: tuple[Zhongshu, ...]
    signals: tuple[Signal, ...]
    dif: tuple[float, ...]
    dea: tuple[float, ...]
    macd_bar: tuple[float, ...]


def candles_of(bars: Sequence[Mapping[str, object]]) -> list[Candle]:
    """把 /api/kline 的 payload 形状转成 Candle。形状不对就响，不猜。"""
    out: list[Candle] = []
    for bar in bars:
        values = [bar.get(key) for key in ("open", "high", "low", "close")]
        if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in values):
            raise ValueError(f"K线 OHLC 不是数字：{bar!r}")
        open_, high, low, close = (float(v) for v in values if isinstance(v, (int, float)))
        out.append(
            Candle(date=str(bar.get("date", "")), open=open_, high=high, low=low, close=close)
        )
    return out


def _contains(a_high: float, a_low: float, b_high: float, b_low: float) -> bool:
    return (a_high >= b_high and a_low <= b_low) or (b_high >= a_high and b_low <= a_low)


def merge_inclusions(candles: Sequence[Candle]) -> list[Merged]:
    """包含处理。方向判定与等值边界见模块 docstring。"""
    merged: list[Merged] = []
    for i, candle in enumerate(candles):
        current = Merged(i, i, candle.high, candle.low, i, i)
        while merged and _contains(merged[-1].high, merged[-1].low, current.high, current.low):
            last = merged.pop()
            up = _direction(merged, last, candles, i)
            if up:
                high, high_at = (
                    (last.high, last.high_at)
                    if last.high >= current.high
                    else (
                        current.high,
                        current.high_at,
                    )
                )
                low, low_at = (
                    (last.low, last.low_at)
                    if last.low >= current.low
                    else (
                        current.low,
                        current.low_at,
                    )
                )
            else:
                high, high_at = (
                    (last.high, last.high_at)
                    if last.high <= current.high
                    else (
                        current.high,
                        current.high_at,
                    )
                )
                low, low_at = (
                    (last.low, last.low_at)
                    if last.low <= current.low
                    else (
                        current.low,
                        current.low_at,
                    )
                )
            current = Merged(last.start, current.end, high, low, high_at, low_at)
        merged.append(current)
    return merged


def _direction(merged: list[Merged], last: Merged, candles: Sequence[Candle], at: int) -> bool:
    """包含合并的方向：True 向上。优先看合并前最后两根非包含K线的高点。"""
    if merged:
        return last.high > merged[-1].high
    # 序列开头就包含：看后面第一根不被当前合并区间包含的K线，它在区间上方
    # 还是下方，方向就是哪边；后面全被包含（极端情况）按向上。
    for later in candles[at + 1 :]:
        if later.high > last.high and later.low > last.low:
            return True
        if later.high < last.high and later.low < last.low:
            return False
    return True


def find_fractals(merged: Sequence[Merged]) -> list[Fractal]:
    """分型：严格不等式；相邻同类只留更极端者。"""
    out: list[Fractal] = []
    for i in range(1, len(merged) - 1):
        left, mid, right = merged[i - 1], merged[i], merged[i + 1]
        fractal: Fractal | None = None
        if mid.high > left.high and mid.high > right.high:
            fractal = Fractal("top", i, mid.high_at, mid.high)
        elif mid.low < left.low and mid.low < right.low:
            fractal = Fractal("bottom", i, mid.low_at, mid.low)
        if fractal is None:
            continue
        if out and out[-1].kind == fractal.kind:
            prev = out[-1]
            more_extreme = (
                fractal.price > prev.price
                if fractal.kind == "top"
                else (fractal.price < prev.price)
            )
            if more_extreme:
                out[-1] = fractal
        else:
            out.append(fractal)
    return out


#: 笔的最小间隔：分型中心在包含处理后序列中的下标差。4 等价于两分型之间
#: 至少有一根独立K线（原著口径，见模块 docstring）。
MIN_BI_GAP = 4


def build_bis(fractals: Sequence[Fractal]) -> list[Bi]:
    """笔：顶底交替、间隔达标才落笔；同类更极端分型延伸当前端点。

    最后一笔标未确认——它的终点分型还可能被同类更极端分型替换，
    只有下一笔落笔，上一笔才算定死。这也是无未来函数的关键。
    """
    endpoints: list[Fractal] = []
    for fractal in fractals:
        if not endpoints:
            endpoints.append(fractal)
            continue
        last = endpoints[-1]
        if fractal.kind == last.kind:
            more_extreme = (
                fractal.price > last.price
                if fractal.kind == "top"
                else (fractal.price < last.price)
            )
            if more_extreme:
                endpoints[-1] = fractal
            continue
        if fractal.merged_index - last.merged_index >= MIN_BI_GAP:
            endpoints.append(fractal)
        # 间隔不够的反向分型直接忽略：它成不了笔的端点，后面若有同类
        # （与当前端点同类）更极端分型，端点照常延伸。
    bis: list[Bi] = []
    for i in range(len(endpoints) - 1):
        start, end = endpoints[i], endpoints[i + 1]
        bis.append(
            Bi(
                direction="up" if end.kind == "top" else "down",
                start_index=start.index,
                end_index=end.index,
                start_price=start.price,
                end_price=end.price,
                confirmed=i < len(endpoints) - 2,
            )
        )
    return bis


def build_zhongshus(bis: Sequence[Bi]) -> list[Zhongshu]:
    """中枢（笔级别）：三笔重叠成枢，交集延伸，整笔离开即结束并寻找新生。"""
    out: list[Zhongshu] = []
    i = 0
    while i + 2 < len(bis) + 1 and i + 2 <= len(bis) - 1:
        trio = bis[i : i + 3]
        zg = min(bi.high for bi in trio)
        zd = max(bi.low for bi in trio)
        if zg <= zd:
            i += 1
            continue
        end = i + 2
        while end + 1 < len(bis):
            nxt = bis[end + 1]
            if nxt.low > zg or nxt.high < zd:
                break
            end += 1
        out.append(
            Zhongshu(
                start_bi=i,
                end_bi=end,
                start_index=bis[i].start_index,
                end_index=bis[end].end_index,
                zg=zg,
                zd=zd,
                confirmed=bis[end].confirmed,
            )
        )
        # 离开中枢的那一笔参与下一个中枢的寻找；若中枢延伸到最后一笔，
        # end+1 越界，循环自然结束。
        i = end + 1
    return out


def macd(closes: Sequence[float]) -> tuple[list[float], list[float], list[float]]:
    """MACD(12, 26, 9)：EMA 以首根收盘价播种，柱 = 2×(DIF−DEA)。"""
    dif: list[float] = []
    dea: list[float] = []
    bar: list[float] = []
    ema_fast = ema_slow = closes[0] if closes else 0.0
    dea_value = 0.0
    for close in closes:
        ema_fast += (close - ema_fast) * 2 / 13
        ema_slow += (close - ema_slow) * 2 / 27
        dif_value = ema_fast - ema_slow
        dea_value += (dif_value - dea_value) * 2 / 10
        dif.append(dif_value)
        dea.append(dea_value)
        bar.append(2 * (dif_value - dea_value))
    return dif, dea, bar


def _bi_area(bi: Bi, macd_bar: Sequence[float]) -> float:
    """一笔的 MACD 力度：区间内同向柱面积（向下笔取负柱绝对值和）。"""
    segment = macd_bar[bi.start_index : bi.end_index + 1]
    if bi.direction == "up":
        return sum(v for v in segment if v > 0)
    return sum(-v for v in segment if v < 0)


def _trend_zhongshus(zhongshus: Sequence[Zhongshu], before_bi: int, down: bool) -> bool:
    """背驰笔之前是否已有两个同向移动的中枢（趋势背驰的门槛）。"""
    prior = [z for z in zhongshus if z.end_bi < before_bi]
    if len(prior) < 2:
        return False
    prev, last = prior[-2], prior[-1]
    return last.zg < prev.zg if down else last.zd > prev.zd


def find_signals(
    candles: Sequence[Candle],
    bis: Sequence[Bi],
    zhongshus: Sequence[Zhongshu],
    macd_bar: Sequence[float],
) -> list[Signal]:
    """六类买卖点 + 盘整背驰点。口径见模块 docstring；同一笔终点只留优先级最高者。"""
    found: dict[int, Signal] = {}

    def add(priority: int, signal: Signal, bi_index: int) -> None:
        key = bi_index
        existing = found.get(key)
        if existing is None or priority < _PRIORITY[existing.kind]:
            found[key] = signal

    def make(kind: str, label: str, bi_index: int, reason: str) -> Signal:
        bi = bis[bi_index]
        return Signal(
            kind=kind,
            label=label,
            index=bi.end_index,
            date=candles[bi.end_index].date,
            price=bi.end_price,
            confirmed=bi.confirmed,
            reason=reason,
            bi_start_index=bi.start_index,
            bi_end_index=bi.end_index,
        )

    # 背驰类：一买/一卖（趋势背驰）与盘整背驰点。比较对象是前一同向笔。
    divergence_at: dict[int, bool] = {}  # 笔序号 → 是否趋势背驰
    for i in range(2, len(bis)):
        bi, prev = bis[i], bis[i - 2]
        area, prev_area = _bi_area(bi, macd_bar), _bi_area(prev, macd_bar)
        if bi.direction == "down" and bi.end_price < prev.end_price and area < prev_area:
            trend = _trend_zhongshus(zhongshus, i, down=True)
            divergence_at[i] = trend
            if trend:
                add(0, make("buy1", "一买", i, "下跌趋势背驰：新低而MACD绿柱面积小于前一向下笔"), i)
            else:
                add(
                    3,
                    make(
                        "divergence_buy",
                        "盘整背驰买点",
                        i,
                        "盘整背驰：新低而MACD绿柱面积减弱，未成趋势",
                    ),
                    i,
                )
        elif bi.direction == "up" and bi.end_price > prev.end_price and area < prev_area:
            trend = _trend_zhongshus(zhongshus, i, down=False)
            divergence_at[i] = trend
            if trend:
                add(
                    0, make("sell1", "一卖", i, "上涨趋势背驰：新高而MACD红柱面积小于前一向上笔"), i
                )
            else:
                add(
                    3,
                    make(
                        "divergence_sell",
                        "盘整背驰卖点",
                        i,
                        "盘整背驰：新高而MACD红柱面积减弱，未成趋势",
                    ),
                    i,
                )

    # 二买/二卖与类二买/类二卖：背驰笔之后隔一笔的同向笔不破极值。
    for i, trend in divergence_at.items():
        j = i + 2
        if j >= len(bis):
            continue
        first, second = bis[i], bis[j]
        if first.direction == "down" and second.end_price > first.end_price:
            if trend:
                add(1, make("buy2", "二买", j, "一买后回调低点高于一买低点"), j)
            else:
                add(3, make("buy2_like", "类二买", j, "盘整背驰后回调低点抬高"), j)
        elif first.direction == "up" and second.end_price < first.end_price:
            if trend:
                add(1, make("sell2", "二卖", j, "一卖后反弹高点低于一卖高点"), j)
            else:
                add(3, make("sell2_like", "类二卖", j, "盘整背驰后反弹高点降低"), j)

    # 类二买/类二卖（中枢内低点抬高/高点降低）：两笔同属一个中枢区间。
    for z in zhongshus:
        for i in range(z.start_bi + 2, z.end_bi + 1):
            bi, prev = bis[i], bis[i - 2]
            if bi.direction == "down" and bi.end_price > prev.end_price:
                add(3, make("buy2_like", "类二买", i, "中枢内回调低点抬高"), i)
            elif bi.direction == "up" and bi.end_price < prev.end_price:
                add(3, make("sell2_like", "类二卖", i, "中枢内反弹高点降低"), i)

    # 三买/三卖：中枢结束的标志是整笔落在区间外。向上离开时，那一笔通常是
    # 回调笔（整笔在 ZG 之上），它前面的向上笔已突破 ZG——三买就在回调笔
    # 终点。若离开笔本身是整笔在 ZG 之上的向上笔（跳空式离开），则看它
    # 后面的回调笔。卖点镜像。
    for z in zhongshus:
        leave = z.end_bi + 1
        if leave >= len(bis):
            continue
        first_out = bis[leave]
        if first_out.direction == "down" and first_out.low > z.zg and bis[leave - 1].high > z.zg:
            add(2, make("buy3", "三买", leave, "向上离开中枢后回调不回中枢（低点在ZG之上）"), leave)
        elif (
            first_out.direction == "up"
            and first_out.low > z.zg
            and leave + 1 < len(bis)
            and bis[leave + 1].low > z.zg
        ):
            add(
                2,
                make("buy3", "三买", leave + 1, "向上离开中枢后回调不回中枢（低点在ZG之上）"),
                leave + 1,
            )
        elif first_out.direction == "up" and first_out.high < z.zd and bis[leave - 1].low < z.zd:
            add(
                2, make("sell3", "三卖", leave, "向下离开中枢后反弹不回中枢（高点在ZD之下）"), leave
            )
        elif (
            first_out.direction == "down"
            and first_out.high < z.zd
            and leave + 1 < len(bis)
            and bis[leave + 1].high < z.zd
        ):
            add(
                2,
                make("sell3", "三卖", leave + 1, "向下离开中枢后反弹不回中枢（高点在ZD之下）"),
                leave + 1,
            )

    return [found[key] for key in sorted(found)]


_PRIORITY = {
    "buy1": 0,
    "sell1": 0,
    "buy2": 1,
    "sell2": 1,
    "buy3": 2,
    "sell3": 2,
    "buy2_like": 3,
    "sell2_like": 3,
    "divergence_buy": 3,
    "divergence_sell": 3,
}


def analyze(candles: Sequence[Candle]) -> ChanResult:
    """全流程。K线太少时返回空结构而不是报错——新股上市几天没有缠论结构是事实。"""
    dif, dea, macd_bar = macd([c.close for c in candles])
    merged = merge_inclusions(candles)
    bis = build_bis(find_fractals(merged))
    zhongshus = build_zhongshus(bis)
    signals = find_signals(candles, bis, zhongshus, macd_bar) if bis else []
    return ChanResult(
        bis=tuple(bis),
        zhongshus=tuple(zhongshus),
        signals=tuple(signals),
        dif=tuple(dif),
        dea=tuple(dea),
        macd_bar=tuple(macd_bar),
    )


def to_payload(result: ChanResult, *, basis_bars: int, display_offset: int) -> dict[str, object]:
    """转成 /api/kline 的 chan 字段：下标换算到展示坐标，展示区外的结构不回传。

    `display_offset` 是计算窗口比展示窗口多出的根数（计算取 500、展示 120 时
    为 380）。与展示区有交叠的笔/中枢保留，起点下标可以为负，前端画线时裁剪；
    信号只回传落在展示区内的。MACD 与展示 bars 一一对齐。
    """

    def shift(index: int) -> int:
        return index - display_offset

    bis = [
        {
            "start_index": shift(bi.start_index),
            "end_index": shift(bi.end_index),
            "start_price": bi.start_price,
            "end_price": bi.end_price,
            "direction": bi.direction,
            "confirmed": bi.confirmed,
        }
        for bi in result.bis
        if shift(bi.end_index) >= 0
    ]
    zhongshus = [
        {
            "start_index": shift(z.start_index),
            "end_index": shift(z.end_index),
            "zg": z.zg,
            "zd": z.zd,
            "confirmed": z.confirmed,
        }
        for z in result.zhongshus
        if shift(z.end_index) >= 0
    ]
    signals = [
        {
            "kind": s.kind,
            "label": s.label,
            "index": shift(s.index),
            "date": s.date,
            "price": s.price,
            "confirmed": s.confirmed,
            "reason": s.reason,
            "bi_start_index": shift(s.bi_start_index),
            "bi_end_index": shift(s.bi_end_index),
        }
        for s in result.signals
        if shift(s.index) >= 0
    ]
    macd_rows = [
        {"dif": dif, "dea": dea, "bar": bar}
        for dif, dea, bar in zip(
            result.dif[display_offset:],
            result.dea[display_offset:],
            result.macd_bar[display_offset:],
            strict=True,
        )
    ]
    return {
        "level": "笔级别",
        "basis_bars": basis_bars,
        "bis": bis,
        "zhongshus": zhongshus,
        "signals": signals,
        "macd": macd_rows,
        "latest_signal": signals[-1] if signals else None,
    }
