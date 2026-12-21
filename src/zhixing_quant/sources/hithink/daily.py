"""同花顺日线适配器：历史日K / Market Dump 行 → `BarDraft`（ADR-0027）。

不碰网络（抓取在 `client.py`），黄金样本离线重放（03 §二 L2）。口径：

- `volume` 单位**股**、`turnover` 单位**元**（探针实测与快照同口径），映射到
  `volume`/`amount` 不换算；指数日线量纲在 `index_daily_drafts` 单独交代。
- 价格存**不复权**；`adj_factor` 两条来路：历史接口的后复权帧 ÷ 不复权帧
  （与 akshare 同口径），或 dump 路径由复权事件推导（`derive_factors`）。
- `date_ms`/`ex_date_ms` 是 Asia/Shanghai 午夜毫秒（探针实测：1797523200000
  = 2026-12-18 00:00 CST）。按 UTC 解读会整体早一天，所以这里按 +08:00 固定
  偏移换算，不猜时区库的夏令时（A 股无夏令时）。
- 停牌股在 dump 里直接缺行（探针实测无零成交行）：`is_suspended` 不由本源猜，
  缺行走主数据停牌登记的 R006 豁免通道；显式补停牌行时由调用方按
  日历+登记推导（`suspended_drafts`）。
"""

from __future__ import annotations

import bisect
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from zhixing_quant.domain.bar import BarDraft, not_finite
from zhixing_quant.domain.symbol import normalize_code
from zhixing_quant.sources.akshare.fetch import market_of
from zhixing_quant.sources.rows import to_float

#: 源标识（04 §三 按源打分、日报按源分行）。改名等于给历史分数换主语，不许随手改。
SOURCE = "hithink_daily"
INDEX_SOURCE = "hithink_index_daily"

_CST = timedelta(hours=8)


def thscode_of(code: str) -> str:
    """6 位代码 → 同花顺 `600519.SH` 形。交易所由板块表判（与 sina 前缀同一事实源）。"""
    normalized = normalize_code(code)
    return f"{normalized}.{market_of(normalized).upper()}"


def code_of_thscode(thscode: str) -> str:
    """`600519.SH` → `600519`。形状不对抛 ValueError，不猜。"""
    digits, dot, suffix = thscode.strip().partition(".")
    if not dot or len(digits) != 6 or not digits.isdigit() or suffix.upper() not in (
        "SH",
        "SZ",
        "BJ",
    ):
        raise ValueError(f"thscode 须是 600519.SH 形，收到 {thscode!r}")
    return digits


def date_of_ms(value: object) -> date | None:
    """Asia/Shanghai 午夜毫秒 → 日期。认不出给 None（交 R010），不猜。"""
    number = to_float(value)
    if number is None or number <= 0:
        return None
    moment = datetime.fromtimestamp(number / 1000, tz=UTC) + _CST
    return moment.date()


def ms_of_date(day: date) -> int:
    """日期 → Asia/Shanghai 午夜毫秒（历史接口的 start/end 参数）。"""
    moment = datetime(day.year, day.month, day.day, tzinfo=UTC) - _CST
    return int(moment.timestamp() * 1000)


def _factor(raw_close: float | None, backward_close: float | None) -> float | None:
    """后复权 ÷ 不复权 = 当日累计因子。与 akshare `_factor` 同一条：不拿 1.0 兜底。"""
    if raw_close is None or backward_close is None:
        return None
    if not_finite(raw_close, backward_close) or raw_close <= 0:
        return None
    factor = backward_close / raw_close
    return factor if factor > 0 else None


def _draft(row: Mapping[str, object], *, symbol: str, source: str) -> BarDraft:
    return BarDraft(
        source=source,
        symbol=symbol,
        trade_date=date_of_ms(row.get("date_ms")),
        open=to_float(row.get("open_price")),
        high=to_float(row.get("high_price")),
        low=to_float(row.get("low_price")),
        close=to_float(row.get("close_price")),
        volume=to_float(row.get("volume")),
        amount=to_float(row.get("turnover")),
        adj_factor=None,
        is_suspended=False,
    )


def historical_drafts(
    raw_rows: Sequence[Mapping[str, object]],
    backward_rows: Sequence[Mapping[str, object]] = (),
    *,
    symbol: str,
) -> list[BarDraft]:
    """个股历史日K（adjust=none 帧 + 可选 backward 帧）→ 待判定行。

    两帧按日期对齐算因子，与 akshare 适配器同一纪律：按行号配对会把 A 日收盘
    与 B 日因子拼成一行。窗口 ≤10 年是源的硬限（超限 code=1003，client 层响）。
    """
    backward_by_day = {
        day: to_float(row.get("close_price"))
        for row in backward_rows
        if (day := date_of_ms(row.get("date_ms"))) is not None
    }
    out: list[BarDraft] = []
    for row in raw_rows:
        draft = _draft(row, symbol=symbol, source=SOURCE)
        backward = backward_by_day.get(draft.trade_date) if draft.trade_date else None
        out.append(
            draft.model_copy(update={"adj_factor": _factor(draft.close, backward)})
        )
    return out


def index_daily_drafts(
    rows: Sequence[Mapping[str, object]], *, symbol: str
) -> list[BarDraft]:
    """指数历史日K → 待判定行。`symbol` 带后缀（`000001.SH`），查看面不落盘。

    量纲：快照实测指数 `volume` 是股，这里 ÷100 换手，与 akshare 指数适配器、
    参考表 `index_daily` 同口径——活取与兜底两条路的量不能差 100 倍。
    `turnover` 是元，进 `amount`（sina 指数帧不给成交额，同花顺给，照收）。
    指数历史滚动近 5 年（超限 code=1003）；中证指数缺席时源回业务错误，
    调用方落回 sina（ADR-0027 修订的优先级：有的优先、没有的用其他源）。
    """
    out: list[BarDraft] = []
    for row in rows:
        draft = _draft(row, symbol=symbol, source=INDEX_SOURCE)
        out.append(
            draft.model_copy(
                update={"volume": None if draft.volume is None else draft.volume / 100}
            )
        )
    return out


@dataclass(frozen=True)
class AdjustmentEvent:
    """一条复权事件（adjustment-factors dump 的一行）。金额/比例均为每股口径。"""

    symbol: str
    ex_date: date
    dividend_per_share: float
    per_share_bonus: float
    allotment_ratio: float
    allotment_price: float


def events_from_rows(rows: Sequence[Mapping[str, object]]) -> list[AdjustmentEvent]:
    """复权事件源行 → 事件。解析不出的行跳过并计数由调用方看长度差——
    事件少一条的后果是因子阶梯少一阶，R005 会在除权日把突变报出来，不静默吞。"""
    out: list[AdjustmentEvent] = []
    for row in rows:
        ex_date = date_of_ms(row.get("ex_date_ms"))
        thscode = str(row.get("thscode") or "")
        if ex_date is None or not thscode:
            continue
        try:
            symbol = code_of_thscode(thscode)
        except ValueError:
            continue
        out.append(
            AdjustmentEvent(
                symbol=symbol,
                ex_date=ex_date,
                dividend_per_share=to_float(row.get("dividend_per_share")) or 0.0,
                per_share_bonus=to_float(row.get("per_share_bonus")) or 0.0,
                allotment_ratio=to_float(row.get("allotment_ratio")) or 0.0,
                allotment_price=to_float(row.get("allotment_price")) or 0.0,
            )
        )
    return out


def event_multiplier(event: AdjustmentEvent, prev_close: float) -> float | None:
    """一次除权除息的因子乘数：昨收 ÷ 除权参考价。

    除权参考价 = (昨收 − 每股分红 + 配股价×配股比) ÷ (1 + 送转比 + 配股比)，
    交易所标准公式。探针锚点：茅台 2026-12-18 除息 25.6 元，昨收 1512.00，
    参考价 1486.40 与快照 `prev_price` 逐分相等。
    """
    if not_finite(prev_close) or prev_close <= 0:
        return None
    denominator = 1.0 + event.per_share_bonus + event.allotment_ratio
    if denominator <= 0:
        return None
    ex_price = (
        prev_close - event.dividend_per_share + event.allotment_price * event.allotment_ratio
    ) / denominator
    if ex_price <= 0:
        return None
    return prev_close / ex_price


def derive_factors(
    drafts: Sequence[BarDraft],
    events: Sequence[AdjustmentEvent],
    *,
    anchor_factor: float | None,
    anchor_before: date | None = None,
) -> list[BarDraft]:
    """给一票的 dump 行推导累计 `adj_factor`，锚定干净区既有因子。

    事件推导只定**相对**阶梯（乘数链），绝对水平必须锚：`anchor_factor` 是
    窗口之前最后一个已知因子（干净区该票末行，或新股上市前的 1.0）。
    锚不到（None）时因子留 None 交 R005 报"没有因子"——拿 1.0 冒充等于把
    "不知道"洗成"从没除权过"，与 akshare `_factor` 同一条禁令。

    `anchor_before` 是锚因子生效的截止日（锚行日期）：只应用其后、且不晚于
    当日的事件。事件的乘数要用除权日前一根K线的收盘算，窗口内找不到前收
    （事件在窗口首日之前）时该阶无法定价——整票因子留 None，不拼凑。
    """
    ordered = sorted(
        (d for d in drafts if d.trade_date is not None), key=lambda d: d.trade_date or date.min
    )
    if anchor_factor is None or not ordered:
        return list(drafts)
    closes = {d.trade_date: d.close for d in ordered if d.trade_date is not None}
    days = sorted(closes)
    applicable = sorted(
        (
            event
            for event in events
            if anchor_before is None or event.ex_date > anchor_before
        ),
        key=lambda event: event.ex_date,
    )
    multipliers: list[tuple[date, float]] = []
    for event in applicable:
        index = bisect.bisect_left(days, event.ex_date)
        if index == 0:
            # 除权日之前窗口里没有K线：前收无从得知，这一阶定不了价。
            # 事件若在窗口开始之前且锚已含它（anchor_before 之后才进来），
            # 走到这里说明锚与窗口对不上——整票放弃，不给半截阶梯。
            if ordered[0].trade_date is not None and event.ex_date <= ordered[0].trade_date:
                return list(drafts)
            continue
        prev_close = closes[days[index - 1]]
        if prev_close is None:
            return list(drafts)
        multiplier = event_multiplier(event, prev_close)
        if multiplier is None:
            return list(drafts)
        multipliers.append((event.ex_date, multiplier))
    out: list[BarDraft] = []
    for draft in drafts:
        if draft.trade_date is None:
            out.append(draft)
            continue
        factor = anchor_factor
        for ex_date, multiplier in multipliers:
            if ex_date <= draft.trade_date:
                factor *= multiplier
        out.append(draft.model_copy(update={"adj_factor": factor}))
    return out


def dump_drafts(
    rows: Sequence[Mapping[str, object]],
    *,
    events: Sequence[AdjustmentEvent] = (),
    anchors: Mapping[str, tuple[float, date]] | None = None,
) -> dict[str, list[BarDraft]]:
    """Market Dump 行（全市场混排）→ 按票分组的待判定行，含因子推导。

    `anchors`：symbol → (干净区末行因子, 末行日期)。没锚的票因子留 None
    （新股由调用方给 1.0 锚）。停牌票在 dump 里缺行，这里不补——补行是
    `suspended_drafts` 的事，且必须有主数据停牌登记作依据。
    """
    grouped: dict[str, list[BarDraft]] = {}
    for row in rows:
        thscode = str(row.get("thscode") or "")
        try:
            symbol = code_of_thscode(thscode)
        except ValueError:
            continue
        grouped.setdefault(symbol, []).append(_draft(row, symbol=symbol, source=SOURCE))
    events_by_symbol: dict[str, list[AdjustmentEvent]] = {}
    for event in events:
        events_by_symbol.setdefault(event.symbol, []).append(event)
    anchor_map = anchors or {}
    return {
        symbol: derive_factors(
            drafts,
            events_by_symbol.get(symbol, []),
            anchor_factor=anchor_map[symbol][0] if symbol in anchor_map else None,
            anchor_before=anchor_map[symbol][1] if symbol in anchor_map else None,
        )
        for symbol, drafts in grouped.items()
    }


def suspended_drafts(
    symbol: str,
    days: Sequence[date],
    *,
    prev_close: float | None,
    adj_factor: float | None,
) -> list[BarDraft]:
    """已登记停牌日的补行：OHLC 钉昨收、量额为 0、`is_suspended=True`。

    只许调用方在主数据停牌登记覆盖这些日子时用——"dump 里没这只票"本身
    不是停牌证据（也可能是源漏票），无登记就补行等于替源编数据。
    昨收未知时不补（返回空）：编一个价格比缺行更坏，R006 会把缺失报出来。
    """
    if prev_close is None or not_finite(prev_close) or prev_close <= 0:
        return []
    return [
        BarDraft(
            source=SOURCE,
            symbol=symbol,
            trade_date=day,
            open=prev_close,
            high=prev_close,
            low=prev_close,
            close=prev_close,
            volume=0.0,
            amount=0.0,
            adj_factor=adj_factor,
            is_suspended=True,
        )
        for day in days
    ]
