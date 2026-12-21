"""分钟K活取源（ADR-0026）：站点生成之路对分钟段的实时抓取——sina 主、ngw 兜底。

日K活取源（2026-11-11 用户指令）：`make_daily_source` 是同一层的第二个入口，只服务
K线查询这个**查看面**（`prompt.read_kline`）——护栏（缓存/令牌桶/并发闸/单飞）
与分钟源同一套常量。模板生成的日线段不在此列：那条路仍读干净区（ADR-0026 的
可复现纪律不放宽），本层也不因此获得碰盘的资格。
指数日K活取源（`make_index_daily_source`）是第三个入口，同为查看面，护栏与
个股日K共用同一套实现，活取回空由调用方退回参考表 `index_daily` 兜底。

优先级（ADR-0027 + 2026-12-21 用户指令"同花顺有的优先、没有的用其他源"）：
个股日K 同花顺历史日K → sina → ngw；指数日K 同花顺 → sina → 参考表
（中证指数同花顺缺席，业务错误/空帧自动落回 sina）。同花顺 client 由组合根
注入（`default_hithink`，key 缺失时响一声并退回旧链路，不让站点 500）；
不注入 = 不启用，测试因此永不真联网。分钟线同花顺没有，维持 sina/ngw。

组合根装配（ADR-0012 决定 1）：`zx-site` 的 `main()` 里 `make_minute_source()` 造一个带
缓存与限速的闭包，作为 `minute_source` 注入 `prompt.build`——`build` 层依旧不自己起 HTTP，
联网的事实全部装在这里。测试注入假 provider；本层的抓取用可注入 transport 的离线件测
（03 §二 L2，`tests/sources/jobs/test_minute.py` 的 `_stub_ngw_client` 同一手法）。

三条实测规矩（2026-09-25 生产服务器探针，报告落数据根
reports/source-probe/2026-09-25-site-live-minute-sources.md）：

1. **akshare 内部 requests 不带 timeout**——挂住 = 站点工作线程漏光。进程级
   `socket.setdefaulttimeout` 兜底（本模块唯一一次全局副作用，只装在 zx-site 的装配路径；
   ngw 侧走自己显式超时的 transport，不受影响）。
2. **实时的降级阶梯裁短**：NgwClient 默认阶梯 (5,15,45) 最坏 ≈125s，生成请求等不起——
   这里给 client 传 (5,)：一发退避不成即弃；兜底也失败由调用方出交代（ADR-0020）。
3. **"抓不到"不只有异常和空帧**：指数/退市/北交所票 sina 会回一整帧陈旧数据（实测末根
   停在 2009/2020/上月）——不抛不空。分钟段这类行被窗口筛选自然清空（模板要的那几天
   一行都没有 → 交代），本层不造第二判据；对陈旧行再抓 ngw 只会多花一秒拿回同样的
   旧数据。指数日K的窗口有 500 根缠论前文那么宽，陈旧帧筛不空，所以那条路多一道
   末根日期判据（`INDEX_STALE_TOLERANCE_DAYS`）：末根明显早于窗口末端就当回空，
   退回参考表。2026-12-17 实测名册 7 只指数走 `stock_zh_index_daily` 末根均为
   2026-12-16（前一交易日），不是陈旧帧；判据防的是将来某天源又回旧帧。
"""

from __future__ import annotations

import socket
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime
from datetime import time as time_of
from typing import Any, Protocol

from zhixing_quant.domain.bar import Bar, BarDraft, not_finite, ohlc_violations
from zhixing_quant.site.prompt import (
    DailySource,
    IndexDailySource,
    IndexMinuteSource,
    MinuteSource,
)
from zhixing_quant.sources.akshare import fetch as akshare_fetch
from zhixing_quant.sources.akshare.daily import daily_drafts as akshare_daily_drafts
from zhixing_quant.sources.akshare.daily import index_daily_drafts as akshare_index_drafts
from zhixing_quant.sources.akshare.minute import minute_drafts as akshare_minute_drafts
from zhixing_quant.sources.hithink import daily as hithink_daily
from zhixing_quant.sources.hithink.client import HithinkClient, HithinkUnavailable
from zhixing_quant.sources.jobs.minute import NGW_PERIOD, VIA_NGW, Grabbed, drafts_for
from zhixing_quant.sources.ngw import client as ngw_client
from zhixing_quant.sources.ngw import daily as ngw_daily

#: sina 一次请求的墙钟上限（实测中位 0.75~1.4s，8s 是 4 倍余量）——经全局 socket 默认值生效。
SINA_SOCKET_TIMEOUT = 8.0
#: ngw kline 深页实测 ~1s，15s 上限；检索走默认 30s 的调用方不超预算（budget 见 fetch）。
NGW_KLINE_TIMEOUT = 15.0
#: 实时路的退避阶梯：一发 5s 即弃（完整阶梯是采集路的纪律，见 client.py）。
NGW_LIVE_BACKOFF: tuple[int, ...] = (5,)
#: ngw 起步限速：服务器实测连发 10 页无 429（探针 §2），0.3s 是 client 的通用起步值。
NGW_LIVE_INTERVAL = 0.3

CACHE_TTL_TRADING = 90.0
CACHE_TTL_QUIET = 3600.0
#: 帧数上限按实测体积定：sina 一帧归一后 ≈0.3MB，1500 帧 ≈450MB——服务器可用 ~960MB
#: （2026-09-25 探针 §4），留一半给进程与并发峰值。
CACHE_FRAMES = 1500
#: 全局限速：≤20 源请求/分钟（并发 4、单请求 ~1s 的吞吐上限远高于此，桶是闸不是节流）。
RATE_PER_MIN = 20.0
MAX_CONCURRENCY = 4
#: 排队预算（秒）：排不进/等不起 = 本次没取到（返回空，段出交代），不 500、不假数。
QUEUE_BUDGET = 20.0
#: 指数活取的陈旧帧容忍（日历天）：末根比窗口末端早超过这个数 = 源回了旧帧，当回空。
#: 下限由最长假期定（春节连周末约 11 天，末根停在节前是正常形状）；上限由实测陈旧帧
#: 定（"停在上月"约 30 天）。20 天在两者之间留足余量，又不让两周前的价冒充活取。
INDEX_STALE_TOLERANCE_DAYS = 20


class HithinkLike(Protocol):
    """日K活取要的同花顺能力：一个历史日K方法。真 client 与测试替身按形状满足。"""

    def historical(
        self,
        thscode: str,
        *,
        start_ms: int,
        end_ms: int,
        adjust: str = "none",
        index: bool = False,
    ) -> dict[str, Any]: ...


def default_hithink() -> HithinkClient | None:
    """组合根装配用：key 在就给真 client，缺失响一声退回旧链路（站点不 500）。

    响的那一声进 stderr（systemd 日志）：key 缺失静默降级会让"同花顺优先"
    悄悄变成"永远 sina"，与 ADR-0014"缺失要响"相悖；但查看面挂掉更坏，
    所以响完退回，不抛。
    """
    try:
        return HithinkClient()
    except HithinkUnavailable as exc:
        print(f"[hithink] {exc}；日K活取退回 sina/ngw 链路", file=sys.stderr)
        return None


def _hithink_rows(data: Mapping[str, object]) -> list[Mapping[str, object]]:
    items = data.get("item")
    if not isinstance(items, Sequence):
        return []
    return [row for row in items if isinstance(row, Mapping)]


class NgwLike(Protocol):
    """`make_minute_source` 要的全部能力：两个方法。真 `NgwClient` 与测试替身都按形状满足
    （参数名与真 `NgwClient.kline` 一致：mypy 的结构匹配认关键字名）。"""

    def innercode(self, symbol: str) -> str: ...

    def kline(self, innercode: str, **kw: object) -> ngw_client.KlinePage: ...


#: 交易时段（含开/收盘竞价尾）。判断拿不准时宁可判成交易时段——TTL 取小，缓存更保守。
_TRADING_WINDOW = (time_of(9, 20), time_of(15, 10))

#: dataset → 周期：`minute_5` → `5`。不 import layout（那是 storage 包——边界纪律
#: ADR-0012 决定 1：capability 层不碰盘）；`site/{a}_{b}` 的命名形状在 ADR-0009 定死，这里按形拆。
_MINUTE_PREFIX = "minute_"


class _Bucket:
    """令牌桶（锁内结算）：站点单进程，桶就是全局限速的唯一事实点。"""

    def __init__(
        self, rate_per_min: float, *, clock: Callable[[], float], sleeper: Callable[[float], None]
    ) -> None:
        self._rate = rate_per_min / 60.0
        self._clock = clock
        self._sleep = sleeper
        self._tokens = rate_per_min
        self._last = clock()
        self._lock = threading.Lock()

    def take(self, budget_s: float) -> bool:
        """取 1 枚令牌；不够就等到预算耗尽。True = 可以发源请求。"""
        deadline = self._clock() + budget_s
        while True:
            with self._lock:
                now = self._clock()
                self._tokens = min(
                    self._rate * 60.0, self._tokens + (now - self._last) * self._rate
                )
                self._last = now
                if self._tokens >= 1.0:
                    self._tokens -= 1.0
                    return True
                wait = (1.0 - self._tokens) / self._rate
            if now + wait > deadline:
                return False
            self._sleep(min(wait, 0.5))


def _trading_now(moment: datetime) -> bool:
    return _TRADING_WINDOW[0] <= moment.time() <= _TRADING_WINDOW[1]


def _period_of(dataset: str) -> str:
    return dataset.removeprefix(_MINUTE_PREFIX)


def make_minute_source(
    *,
    clock: Callable[[], float] = time.monotonic,
    now: Callable[[], datetime] = datetime.now,
    sleeper: Callable[[float], None] = time.sleep,
    ngw: NgwLike | None = None,
    rate_per_min: float = RATE_PER_MIN,
) -> MinuteSource:
    """造分钟活取源：缓存/令牌桶/并发闸/单飞都在闭包里，一次装配一份事实。

    **只联网、不碰盘**（ADR-0026 决定 1 的分工，用户拍板 2026-09-25）：这里交出的 Bar 是
    **原始价**，后复权由 `prompt.py`（组合根、干净区唯一的读者）现算——换算只许有一处，
    那处在读盘的那个文件里。`root` 参数因此不存在；`ngw`、`clock`、`now`、`sleeper`、
    `rate_per_min` 是装配与测试注入点。副作用只有一处：`socket.setdefaulttimeout`——
    akshare 不给内部请求传 timeout，全局兜底是唯一的挂死防线，本函数只应在 zx-site 的
    装配路径调用一次。
    """
    if socket.getdefaulttimeout() is None:
        socket.setdefaulttimeout(SINA_SOCKET_TIMEOUT)
    client = ngw or ngw_client.NgwClient(interval=NGW_LIVE_INTERVAL, backoff=NGW_LIVE_BACKOFF)
    bucket = _Bucket(rate_per_min, clock=clock, sleeper=sleeper)
    slots = threading.BoundedSemaphore(MAX_CONCURRENCY)
    guard = threading.Lock()
    cache: OrderedDict[tuple[str, str], tuple[float, tuple[Bar, ...]]] = OrderedDict()
    inflight: dict[tuple[str, str], threading.Event] = {}
    innercodes: dict[str, str] = {}

    def _ttl() -> float:
        return CACHE_TTL_TRADING if _trading_now(now()) else CACHE_TTL_QUIET

    def _grab(code: str, period: str) -> Grabbed:
        """一次源请求（闸内）：sina 主 → 异常/空帧降级 ngw（#64 的 via 语义原样）。"""
        if period != NGW_PERIOD:
            try:
                rows = akshare_fetch.minute_frame(code, period)
            except Exception:
                rows = []
            if rows:
                return Grabbed(rows, "akshare")
        try:
            inner = innercodes.get(code)
            if inner is None:
                inner = client.innercode(code)
                innercodes[code] = inner
            page = client.kline(
                inner,
                count=ngw_client.MAX_KLINE_COUNT,
                ktype=ngw_client.KLINE_TYPES[period],
                timeout=NGW_KLINE_TIMEOUT,
            )
        except Exception:
            return Grabbed((), VIA_NGW)
        return Grabbed(page.rows, VIA_NGW)

    def _raw_bars(code: str, period: str) -> tuple[Bar, ...]:
        with slots:
            grabbed = _grab(code, period)
        bars: list[Bar] = []
        for draft in drafts_for(grabbed, symbol=code, period=period):
            if draft.trade_date is None or draft.ts is None:
                continue  # 缺身份的行不进提示词（R010 的实时对应：这里不收，盘上也没有）
            try:
                bars.append(Bar.from_draft(draft))
            except Exception:
                continue
        return tuple(bars)

    def _window(bars: Sequence[Bar], start: date, end: date) -> list[Bar]:
        """只筛窗口、不换口径：复权是组合根的事（模块说明那条分工）。"""
        return [bar for bar in bars if start <= bar.trade_date <= end]

    def fetch_minute(code: str, dataset: str, start: date, end: date) -> list[Bar]:
        """`MinuteSource` 契约。一切失败收敛成空——生成之路不因一个组件挂掉而 500。"""
        period = _period_of(dataset)
        key = (code, period)
        if not bucket.take(QUEUE_BUDGET):
            return []
        fresh = _fresh(key)
        if fresh is not None:
            return _window(fresh, start, end)
        leader = False
        with guard:
            blocker = inflight.get(key)
            if blocker is None:
                inflight[key] = threading.Event()
                leader = True
        if not leader:
            assert blocker is not None  # 同一把锁下取的 blocker：不是leader就说明它当时在场
            if not blocker.wait(QUEUE_BUDGET):
                return []
            fresh = _fresh(key)
            return _window(fresh, start, end) if fresh is not None else []
        try:
            bars = _raw_bars(code, period)
        except Exception:
            return []  # 未预期错误同样收敛成空：生成之路不因组件挂掉而 500
        finally:
            with guard:
                done = inflight.pop(key, None)
            if done is not None:
                done.set()
        with guard:
            cache[key] = (clock(), bars)
            cache.move_to_end(key)
            while len(cache) > CACHE_FRAMES:
                cache.popitem(last=False)
        return _window(bars, start, end)

    def _fresh(key: tuple[str, str]) -> tuple[Bar, ...] | None:
        with guard:
            hit = cache.get(key)
            if hit is None:
                return None
            if clock() - hit[0] > _ttl():
                cache.pop(key, None)
                return None
            cache.move_to_end(key)
            return hit[1]

    return fetch_minute


def _arm_socket_timeout() -> None:
    """akshare 内部 requests 不带 timeout：全局 socket 默认值是唯一挂死防线（模块说明规矩 1）。"""
    if socket.getdefaulttimeout() is None:
        socket.setdefaulttimeout(SINA_SOCKET_TIMEOUT)


def _guarded_daily[T](
    grab: Callable[[str, date, date], tuple[T, ...]],
    *,
    clock: Callable[[], float],
    now: Callable[[], datetime],
    sleeper: Callable[[float], None],
    rate_per_min: float,
) -> Callable[[str, date, date], list[T]]:
    """日K查看面的护栏：缓存/令牌桶/并发闸/单飞，个股与指数共用同一份实现。

    两条路各自只有 `grab`（一次源请求）不同；护栏抄两遍迟早漂成两套限速口径，
    所以收在这里。各自装配一份桶与缓存——个股与指数的请求量互不挤占对方的额度。
    一切失败收敛成空：退回读盘兜底还是开天窗是调用方（`read_kline`）的决定。
    """
    bucket = _Bucket(rate_per_min, clock=clock, sleeper=sleeper)
    slots = threading.BoundedSemaphore(MAX_CONCURRENCY)
    guard = threading.Lock()
    cache: OrderedDict[tuple[str, date, date], tuple[float, tuple[T, ...]]] = OrderedDict()
    inflight: dict[tuple[str, date, date], threading.Event] = {}

    def _ttl() -> float:
        return CACHE_TTL_TRADING if _trading_now(now()) else CACHE_TTL_QUIET

    def _fresh(key: tuple[str, date, date]) -> tuple[T, ...] | None:
        with guard:
            hit = cache.get(key)
            if hit is None:
                return None
            if clock() - hit[0] > _ttl():
                cache.pop(key, None)
                return None
            cache.move_to_end(key)
            return hit[1]

    def fetch(code: str, start: date, end: date) -> list[T]:
        key = (code, start, end)
        if not bucket.take(QUEUE_BUDGET):
            return []
        fresh = _fresh(key)
        if fresh is not None:
            return list(fresh)
        leader = False
        with guard:
            blocker = inflight.get(key)
            if blocker is None:
                inflight[key] = threading.Event()
                leader = True
        if not leader:
            assert blocker is not None  # 同一把锁下取的 blocker：不是 leader 就说明它当时在场
            if not blocker.wait(QUEUE_BUDGET):
                return []
            fresh = _fresh(key)
            return list(fresh) if fresh is not None else []
        try:
            with slots:
                bars = grab(code, start, end)
        except Exception:
            return []  # 未预期错误同样收敛成空：查看面不因组件挂掉而 500
        finally:
            with guard:
                done = inflight.pop(key, None)
            if done is not None:
                done.set()
        with guard:
            cache[key] = (clock(), bars)
            cache.move_to_end(key)
            while len(cache) > CACHE_FRAMES:
                cache.popitem(last=False)
        return list(bars)

    return fetch


def make_daily_source(
    *,
    clock: Callable[[], float] = time.monotonic,
    now: Callable[[], datetime] = datetime.now,
    sleeper: Callable[[float], None] = time.sleep,
    ngw: NgwLike | None = None,
    hithink: HithinkLike | None = None,
    rate_per_min: float = RATE_PER_MIN,
) -> DailySource:
    """造日K活取源：给 K线查询（查看面）用，装配与护栏与分钟源同一套。

    优先级（ADR-0027 修订）：同花顺历史日K（注入了才启用）→ sina 日线
    （akshare `stock_zh_a_daily`，窗口直达）→ ngw 日线（`type=5` 单页
    ≤1400 根，窗口在这里筛）。同花顺两帧（none+backward）算因子，与
    akshare 两帧同一口径。交出的 Bar 是**原始价**——`read_kline` 本就是
    不复权口径，不需要组合根再换算。失败一律收敛成空：退回读盘兜底还是开
    天窗是调用方（`read_kline`）的决定，本层只负责「这次源给没给」。
    """
    _arm_socket_timeout()
    client = ngw or ngw_client.NgwClient(interval=NGW_LIVE_INTERVAL, backoff=NGW_LIVE_BACKOFF)
    innercodes: dict[str, str] = {}

    def _to_bars(drafts: Sequence[BarDraft]) -> tuple[Bar, ...]:
        bars: list[Bar] = []
        for draft in drafts:
            if draft.trade_date is None:
                continue  # 缺身份的行不进查看面（与分钟源同一条：这里不收）
            try:
                bars.append(Bar.from_draft(draft))
            except Exception:
                continue
        return tuple(sorted(bars, key=lambda bar: bar.trade_date))

    def _grab(code: str, start: date, end: date) -> tuple[Bar, ...]:
        """一次源请求（闸内）：同花顺 → sina → ngw，任一层给出行就停。"""
        if hithink is not None:
            try:
                thscode = hithink_daily.thscode_of(code)
                start_ms = hithink_daily.ms_of_date(start)
                end_ms = hithink_daily.ms_of_date(end)
                raw = _hithink_rows(
                    hithink.historical(thscode, start_ms=start_ms, end_ms=end_ms)
                )
                if raw:
                    backward = _hithink_rows(
                        hithink.historical(
                            thscode, start_ms=start_ms, end_ms=end_ms, adjust="backward"
                        )
                    )
                    bars = _to_bars(
                        hithink_daily.historical_drafts(raw, backward, symbol=code)
                    )
                    if bars:
                        return bars
            except Exception:
                pass  # 同花顺没给（限流/业务错/代码不认）：落回 sina，不开天窗
        try:
            rows = akshare_fetch.daily_frame(code, start, end)
        except Exception:
            rows = []
        if rows:
            bars = _to_bars(akshare_daily_drafts(rows, symbol=code))
            if bars:
                return bars
        try:
            inner = innercodes.get(code)
            if inner is None:
                inner = client.innercode(code)
                innercodes[code] = inner
            page = client.kline(
                inner,
                count=ngw_client.MAX_KLINE_COUNT,
                ktype=ngw_client.KLINE_TYPE_DAILY,
                timeout=NGW_KLINE_TIMEOUT,
            )
        except Exception:
            return ()
        return tuple(
            bar
            for bar in _to_bars(ngw_daily.daily_drafts(page.rows, symbol=code))
            if start <= bar.trade_date <= end
        )

    return _guarded_daily(_grab, clock=clock, now=now, sleeper=sleeper, rate_per_min=rate_per_min)


def make_index_daily_source(
    *,
    clock: Callable[[], float] = time.monotonic,
    now: Callable[[], datetime] = datetime.now,
    sleeper: Callable[[float], None] = time.sleep,
    hithink: HithinkLike | None = None,
    rate_per_min: float = RATE_PER_MIN,
) -> IndexDailySource:
    """造指数日K活取源：给 K线查询的指数页用，护栏与个股日K同一套（`_guarded_daily`）。

    优先级（ADR-0027 修订）：同花顺指数日线（注入了才启用；中证指数缺席时
    业务错误/空帧落回）→ sina 指数日线（akshare `stock_zh_index_daily`）→
    回空由 `read_kline` 退回参考表 `index_daily`。ngw 的 innercode 是个股
    代码空间，指数没有那条兜底。交出的是 BarDraft（sina 不给成交额，
    `amount=None`；同花顺给 turnover，照收——见 `prompt.IndexDailySource`），
    价格是原始点位、`volume` 已换成手。窗口由调用方给（缠论 500 根前文靠它）。
    同花顺指数历史滚动近 5 年：窗口更宽时源回业务错误，落回 sina 全史。
    """
    _arm_socket_timeout()

    def _sound(draft: BarDraft) -> bool:
        """查看面收行判据：字段齐、价格为正、OHLC 有序——与 Bar 契约同一组不变量，
        只少 amount 那一格（源不给）。脏行丢掉，不让一根坏K线拖垮整页缠论。"""
        prices = (draft.open, draft.high, draft.low, draft.close)
        if draft.trade_date is None or draft.volume is None:
            return False
        if any(price is None or price <= 0 for price in prices):
            return False
        open_, high, low, close = (float(price) for price in prices if price is not None)
        if not_finite(open_, high, low, close, draft.volume) or draft.volume < 0:
            return False
        return not ohlc_violations(open_, high, low, close)

    def _screen(
        drafts: Sequence[BarDraft], start: date, end: date
    ) -> tuple[BarDraft, ...]:
        """窗口/脏行筛 + 陈旧帧判据，两源共用同一套（判据不因源而异）。"""
        kept = tuple(
            sorted(
                (
                    draft
                    for draft in drafts
                    if _sound(draft)
                    and draft.trade_date is not None
                    and start <= draft.trade_date <= end
                ),
                key=lambda draft: draft.trade_date or date.min,
            )
        )
        if kept:
            last = kept[-1].trade_date
            # 陈旧帧（模块说明规矩 3）：窗口宽到筛不空，末根明显早于窗口末端就当
            # 这次源没给——退回参考表，至少那份旧得明明白白。
            if last is not None and (end - last).days > INDEX_STALE_TOLERANCE_DAYS:
                return ()
        return kept

    def _grab(code: str, start: date, end: date) -> tuple[BarDraft, ...]:
        """一次源请求（闸内）：同花顺指数日线 → sina → 回空退参考表。"""
        if hithink is not None:
            try:
                rows = _hithink_rows(
                    hithink.historical(
                        code,
                        start_ms=hithink_daily.ms_of_date(start),
                        end_ms=hithink_daily.ms_of_date(end),
                        index=True,
                    )
                )
                drafts = _screen(
                    hithink_daily.index_daily_drafts(rows, symbol=code), start, end
                )
                if drafts:
                    return drafts
            except Exception:
                pass  # 中证缺席/超 5 年窗口/限流：落回 sina
        try:
            sina_rows = akshare_fetch.index_daily_frame(code, start, end)
        except Exception:
            return ()
        return _screen(akshare_index_drafts(sina_rows, symbol=code), start, end)

    return _guarded_daily(_grab, clock=clock, now=now, sleeper=sleeper, rate_per_min=rate_per_min)


def make_index_minute_source(
    *,
    clock: Callable[[], float] = time.monotonic,
    now: Callable[[], datetime] = datetime.now,
    sleeper: Callable[[float], None] = time.sleep,
    rate_per_min: float = RATE_PER_MIN,
) -> IndexMinuteSource:
    """造指数分钟K活取源：详情页周期切换的指数侧，护栏与个股分钟源同一套常量。

    sina 指数分钟（`stock_zh_a_minute` 带 `sh000001` 形 symbol）单源——ngw 的
    innercode 是个股代码空间，指数没有第二源，失败回空、页面出交代。交 BarDraft：
    指数代码带后缀进不了干净区契约，查看面不落盘。`volume` 源给股、这里换成手，
    与指数日线同口径，免得同一页两个周期量纲差 100 倍。脏行（缺时刻/价格非正/
    OHLC 乱序）丢掉，不让一根坏K线拖垮整页缠论。
    """
    _arm_socket_timeout()
    bucket = _Bucket(rate_per_min, clock=clock, sleeper=sleeper)
    slots = threading.BoundedSemaphore(MAX_CONCURRENCY)
    guard = threading.Lock()
    cache: OrderedDict[tuple[str, str], tuple[float, tuple[BarDraft, ...]]] = OrderedDict()
    inflight: dict[tuple[str, str], threading.Event] = {}

    def _ttl() -> float:
        return CACHE_TTL_TRADING if _trading_now(now()) else CACHE_TTL_QUIET

    def _fresh(key: tuple[str, str]) -> tuple[BarDraft, ...] | None:
        with guard:
            hit = cache.get(key)
            if hit is None:
                return None
            if clock() - hit[0] > _ttl():
                cache.pop(key, None)
                return None
            cache.move_to_end(key)
            return hit[1]

    def _grab(code: str, period: str) -> tuple[BarDraft, ...]:
        try:
            rows = akshare_fetch.index_minute_frame(code, period)
        except Exception:
            return ()
        sound: list[BarDraft] = []
        for draft in akshare_minute_drafts(rows, symbol=code, period=period):
            prices = (draft.open, draft.high, draft.low, draft.close)
            if draft.ts is None or draft.volume is None or draft.amount is None:
                continue
            if any(price is None or price <= 0 for price in prices):
                continue
            open_, high, low, close = (float(price) for price in prices if price is not None)
            if not_finite(open_, high, low, close, draft.volume, draft.amount):
                continue
            if draft.volume < 0 or draft.amount < 0 or ohlc_violations(open_, high, low, close):
                continue
            sound.append(
                BarDraft(
                    source=draft.source,
                    symbol=draft.symbol,
                    trade_date=draft.trade_date,
                    ts=draft.ts,
                    open=open_,
                    high=high,
                    low=low,
                    close=close,
                    volume=draft.volume / 100.0,  # 股 → 手，与指数日线同口径
                    amount=draft.amount,
                )
            )
        return tuple(sorted(sound, key=lambda draft: draft.ts or datetime.min))

    def fetch_index_minute(code: str, dataset: str, start: date, end: date) -> list[BarDraft]:
        """`IndexMinuteSource` 契约。一切失败收敛成空，页面出交代、不 500。"""
        period = _period_of(dataset)
        key = (code, period)
        if not bucket.take(QUEUE_BUDGET):
            return []
        fresh = _fresh(key)
        if fresh is not None:
            return [d for d in fresh if d.trade_date is not None and start <= d.trade_date <= end]
        leader = False
        with guard:
            blocker = inflight.get(key)
            if blocker is None:
                inflight[key] = threading.Event()
                leader = True
        if not leader:
            assert blocker is not None  # 同一把锁下取的 blocker
            if not blocker.wait(QUEUE_BUDGET):
                return []
            fresh = _fresh(key)
            if fresh is None:
                return []
            return [d for d in fresh if d.trade_date is not None and start <= d.trade_date <= end]
        try:
            with slots:
                drafts = _grab(code, period)
        except Exception:
            return []
        finally:
            with guard:
                done = inflight.pop(key, None)
            if done is not None:
                done.set()
        with guard:
            cache[key] = (clock(), drafts)
            cache.move_to_end(key)
            while len(cache) > CACHE_FRAMES:
                cache.popitem(last=False)
        return [d for d in drafts if d.trade_date is not None and start <= d.trade_date <= end]

    return fetch_index_minute
