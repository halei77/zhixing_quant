"""黄金样本抓取：把源的真实响应落成可重放的 CSV（03 §二 L2；Step 2a）。

优先级（ADR-0027 修订，2026-12-21 用户指令"同花顺有的优先"）：名单、日历未来段、
日线样本先走同花顺（注入 client 时），失败/没有的落回 akshare/relay 原路；分钟线与
停牌两份同花顺没有，保持现役。样本 key 不变——换的是供数源，不是样本身份，
manifest 的 detail 会记下实际供数源，样本漂移时分得清是源变了还是换了源。
四份名单（主板/创业板/科创板/北交所）+ 两份停牌
（东财区间 / 百度按日，任务 #57）合起来正是 `master.SNAPSHOT_NAMES`，**一份都不能少**——
本文件重抓会覆盖 manifest，少抓一份就是把那份的 captured_at 抹掉，`master.captured_on`
随即拒收，zx-daily 与 zx-site 一起起不来（2026-09-23 实测过）。这条不变量由
`tests/test_capture_golden.py` 的覆盖检查机器判定。

为什么样本先落在数据根（`$ZX_DATA_ROOT/golden/`）而不是直接进仓：真实快照进仓等于把
"外部服务器那天给了什么"变成仓库历史的一部分——它是数据不是代码，而且一次落错就会永久
重放一个错答案。所以这里只负责**抓下来给人看**；纳入 `tests/golden/` 是 05 Q1-③ 的确认
节点，要用户批准（样本进仓之后就是断言的一部分，改它等于改测试口径，05 Q3）。

抓取边界可注入：本模块自己不发请求，抓取函数由 `build_fetchers` 给。测试用假 fetcher 往
tmp 目录里落，于是 CSV 读写与清单格式是被测代码；真联网的那几个函数只在手动跑
`uv run tools/capture_golden.py` 时才被调用，CI 无网络也过得了这一层。

失败时不假装成功：某个源挂了就把它的名字与原因写进清单，其余照落，退出码 1。静默少一个
文件比多一个错误更糟——那正是"样本还在、内容已过期"的由来。
"""

from __future__ import annotations

import csv
import sys
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import date, datetime
from functools import partial
from pathlib import Path
from typing import Any

from zhixing_quant.config import golden_dir
from zhixing_quant.sources.akshare import fetch
from zhixing_quant.sources.akshare.master import SUSPENSION_SNAPSHOT_NAMES
from zhixing_quant.sources.hithink import daily as hithink_daily
from zhixing_quant.sources.hithink import master as hithink_master
from zhixing_quant.sources.hithink.client import HithinkClient, HithinkUnavailable
from zhixing_quant.sources.rows import SourceSchemaError, to_date

#: 一行源数据。适配器收到的就是这个形状，样本落盘再读回来也必须是它。
Row = Mapping[str, Any]
Fetcher = Callable[[], Sequence[Row]]
Record = dict[str, object]
#: relay 客户端 `fetch` 的形状（供数源名 + 响应体）。与 akshare 的 `call` 分开两个注入点：
#: 两边的假件形状不同，混成一个 seam 只会让两边都测不清。
RelayCall = Callable[[str, Mapping[str, object]], tuple[str, dict[str, Any]]]

#: 清单列。captured_at 记到秒：同一天重抓两次也要分得出先后。
MANIFEST_COLUMNS = (
    "key",
    "file",
    "rows",
    "columns",
    "captured_at",
    "status",
    "detail",
)


#: 清单文件名。每次抓取覆盖它：清单说的是"这批样本为什么长这样"，过期清单比没有更误导人。
MANIFEST_NAME = "manifest.csv"


def capture(
    fetchers: Mapping[str, Fetcher], out_dir: Path, *, captured_at: datetime
) -> list[Record]:
    """逐个抓取并落盘，返回清单行（也留一份在内存里，供调用方判成败）。

    快照文件名 = `<key>.csv`，key 里带源与参数（见 `build_fetchers`）：换窗口就是换 key。
    覆盖同名文件等于把一份已批准的样本悄悄换掉，所以 key 不允许复用。
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    records: list[Record] = []
    for key in sorted(fetchers):
        name = f"{key}.csv"
        record: Record = {
            "key": key,
            "file": name,
            "rows": "",
            "columns": "",
            "captured_at": captured_at.isoformat(timespec="seconds"),
            "status": "failed",
            "detail": "",
        }
        try:
            data = fetchers[key]()
        except Exception as exc:  # 任何一个源都可能挂：挂的进清单，其余照落
            record["detail"] = f"{type(exc).__name__}: {exc}"
        else:
            record["rows"] = write_csv(data, out_dir / name)
            record["columns"] = "|".join(column_names(data))
            # 空样本重放不出任何断言。当成成功会让"源今天什么都没给"看起来像"一切正常"。
            record["status"] = "ok" if data else "empty"
            if not data:
                record["detail"] = "源返回 0 行"
        records.append(record)
    write_manifest(records, out_dir / MANIFEST_NAME)
    return records


def column_names(rows: Sequence[Row]) -> tuple[str, ...]:
    """列名按首次出现的顺序取并集。

    不排序是故意的：列序是源的一部分，排过序的样本重放回来的行和适配器当初收到的行不是
    一回事，"漂移了哪一列"也就看不出来了。
    """
    seen: dict[str, None] = {}
    for row in rows:
        for name in row:
            seen.setdefault(name, None)
    return tuple(seen)


def write_csv(rows: Sequence[Row], path: Path) -> int:
    """行 → CSV，返回写出的行数。

    只用文本协议，不落 pickle/parquet：样本要能 diff、要在评审时被人指着说"这列变了"。
    二进制格式做得到同样的事，做不到"先看数据再看代码"。
    """
    columns = column_names(rows)
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(columns)
        for row in rows:
            writer.writerow([_cell(row.get(name)) for name in columns])
    return len(rows)


def read_csv(path: Path) -> list[dict[str, object]]:
    """样本读回来。空串还原成 None，其余保持字符串——归一是适配器的活，不在这里做。"""
    with path.open(encoding="utf-8", newline="") as fh:
        return [
            {name: (None if value == "" else value) for name, value in row.items()}
            for row in csv.DictReader(fh)
        ]


def _cell(value: object) -> str:
    """一格的文本形。

    NaN/inf 落成 `nan`/`inf` 而不是空串，为的是保真：空串读回来是 None，门禁会报"字段
    没给"，而源当时给的是一个不成立的数——这两种诊断在日报上不是同一件事（`sources/rows`
    的整条取向就在这里）。`nan` 同时是 pandas `read_csv` 默认的缺失值之一，两边都不误读。
    """
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def write_manifest(records: Iterable[Record], path: Path) -> None:
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(MANIFEST_COLUMNS))
        writer.writeheader()
        writer.writerows(records)


# --- 真实抓取（只有手动运行时才走到）------------------------------------------------

#: 日线一栏的两帧：`adjust` 参数与它在 key 里的名字。两帧都要落：`adj_factor` 是两者
#: 相除得来的，只落一帧的样本重放不出因子，R005 就没有判据来源。
FRAMES = (("", "raw"), ("hfq", "hfq"))

#: 北交所上市名单：akshare 没有 BSE 名单接口，走 relay 的 `stock_basic`（ADR-0013 补充
#: 决定三）。key 与 `master.SNAPSHOT_NAMES` 里那一条一字不差——read_master 按名字找文件。
BSE_LISTING_KEY = "relay_stock_basic__BJ"
BSE_LISTING_PARAMS: Mapping[str, object] = {"exchange": "BSE"}

#: 停牌两份的 key（任务 #57）：与 `master.SUSPENSION_SNAPSHOT_NAMES` 一字不差，
#: 覆盖检查由 `tests/test_capture_golden.py` 机器判定（2026-09-23 名单组漂过一次）。
EM_SUSPEND_KEY = SUSPENSION_SNAPSHOT_NAMES[0]
BAIDU_SUSPEND_KEY = SUSPENSION_SNAPSHOT_NAMES[1]
#: 百度回填时相邻两日请求的间隔（秒）。04 §五 / 纪律：探接口限速 0.2-0.3s，别把源打挂。
#: 只在**真联网**（`call is None`）时睡——假 fetcher 没有源可打，睡了只是拖慢测试。
BAIDU_PAUSE_SECONDS = 0.25


def em_suspend_frame(*, call: fetch.AkCall | None = None) -> list[dict[str, Any]]:
    """东财停牌区间快照：单次调用、`date=fetch.SUSPEND_FLOOR` 地板写死在 `fetch` 里。

    地板**无需前移**：EM 语义是「停牌截止 ≥ date 或未复牌」，新停市的 end 一定 ≥ 今天 ≥
    地板，同一地板重抓永远包含新增（任务 #57 实测）。
    """
    return [dict(row) for row in fetch.em_suspend_frame(call=call)]


def baidu_suspend_frame(
    *,
    call: fetch.AkCall | None = None,
    calendar_path: Path | None = None,
    today: date | None = None,
) -> list[dict[str, Any]]:
    """百度停牌按日事件快照：按交易日循环回填 `floor..today`，行拼成一份。

    **日历读盘上已有的** `golden/tool_trade_date_hist_sina.csv`，不依赖「本次刚抓的日历」：
    `capture()` 按 `sorted(fetchers)` 跑，`news_…` 排在 `tool_…` **前面**，本次那份还没落盘。
    文件缺失就拒——编不出来一个交易日序列，而"回填了 0 天"在清单上与"那天真的没停牌"同形。
    """
    path = (
        calendar_path
        if calendar_path is not None
        else golden_dir() / "tool_trade_date_hist_sina.csv"
    )
    if not path.is_file():
        raise SourceSchemaError(
            f"百度停牌回填读不到日历 {path}：先让 tool_trade_date_hist_sina 落过一次盘"
        )
    floor = datetime.strptime(fetch.SUSPEND_FLOOR, "%Y%m%d").date()
    end = today if today is not None else date.today()
    rows: list[dict[str, Any]] = []
    with path.open(encoding="utf-8", newline="") as fh:
        days = [d for row in csv.DictReader(fh) if (d := to_date(row.get("trade_date")))]
    for index, day in enumerate(d for d in days if floor <= d <= end):
        if index and call is None:
            time.sleep(BAIDU_PAUSE_SECONDS)  # 真源才限速；假件睡了只是拖慢 CI
        rows += [dict(row) for row in fetch.baidu_suspend_frame(day, call=call)]
    return rows


def relay_listing_frame(*, relay_call: RelayCall | None = None) -> list[dict[str, Any]]:
    """北交所上市名单（relay `stock_basic`，exchange=BSE）→ 源给的整行。

    返回源那天的**原样**（实测十个列），不剪成主数据要的 ts_code/name/list_date 三列：样本
    记的是"源给了什么形状"，剪过的样本看不出源多给或少给了一列，而列漂移正是样本要发现的事。

    截断必须硬响（ADR-0015 决定 3）：这张表今天只有几百行、碰不到 relay 的 5000 行上限，
    但"碰不到"是源说了算，静默截断等于股票池悄悄少一截。与 `relay_cli.fetch_all_pages`
    同一条纪律，只是这里没有 trade_date 可分页，只能拒绝整份样本。
    """
    fetch = _real_relay_fetch() if relay_call is None else relay_call
    _source, body = fetch("stock_basic", dict(BSE_LISTING_PARAMS))
    data = body.get("data") or {}
    fields = [str(name) for name in (data.get("fields") or [])]
    items = data.get("items") or []
    total = data.get("count")
    if data.get("has_more") or (isinstance(total, int) and total > len(items)):
        raise RuntimeError(
            f"北交所名单被截断：拿到 {len(items)} 行、源声称 {total} 行"
            f"（has_more={data.get('has_more')}）——落半份样本比不落更危险"
        )
    rows: list[dict[str, Any]] = [dict(zip(fields, item, strict=False)) for item in items]
    return rows


def _hithink_listing_rows(client: HithinkClient) -> list[dict[str, Any]]:
    """同花顺代码表全量行（code/name/list_date/exchange），四份名单共用一次请求。"""
    return [dict(row) for row in hithink_master.listing_rows(client.tickers("a-share"))]


def _listing_group(rows: Sequence[Mapping[str, Any]], group: str) -> list[dict[str, Any]]:
    """按交易所/板块切名单组，与 akshare 三份 + relay 北交所同一划分。"""
    def keep(row: Mapping[str, Any]) -> bool:
        code = str(row.get("code") or "")
        exchange = str(row.get("exchange") or "")
        if group == "科创板":
            return exchange == "SH" and code.startswith("688")
        if group == "主板A股":
            return exchange == "SH" and not code.startswith("688")
        if group == "A股列表":
            return exchange == "SZ"
        return exchange == "BJ"

    return [dict(row) for row in rows if keep(row)]


def _hithink_daily_rows(
    client: HithinkClient, symbol: str, start: date, end: date, adjust: str
) -> list[dict[str, Any]]:
    """同花顺历史日K → akshare 日线帧形状（date/open/high/low/close/volume/amount）。"""
    code = symbol[2:] if symbol[:2] in ("sh", "sz", "bj") else symbol
    data = client.historical(
        hithink_daily.thscode_of(code),
        start_ms=hithink_daily.ms_of_date(start),
        end_ms=hithink_daily.ms_of_date(end),
        adjust="backward" if adjust == "hfq" else "none",
    )
    items = data.get("item") or []
    rows: list[dict[str, Any]] = []
    for row in items:
        if not isinstance(row, Mapping):
            continue
        day = hithink_daily.date_of_ms(row.get("date_ms"))
        rows.append(
            {
                "date": day.isoformat() if day else None,
                "open": row.get("open_price"),
                "high": row.get("high_price"),
                "low": row.get("low_price"),
                "close": row.get("close_price"),
                "volume": row.get("volume"),
                "amount": row.get("turnover"),
            }
        )
    return rows


def _real_relay_fetch() -> RelayCall:
    """真联网的 relay 入口：只有手动跑这个脚本时才走到（CI 无网络也过得了这一层）。"""
    from zhixing_quant.sources.relay.client import fetch as relay_fetch

    return relay_fetch


def build_fetchers(
    window: tuple[date, date],
    symbols: tuple[str, ...],
    *,
    periods: tuple[str, ...] = ("5", "30", "60"),
    call: fetch.AkCall | None = None,
    relay_call: RelayCall | None = None,
    hithink: HithinkClient | None = None,
) -> dict[str, Fetcher]:
    """这次抓取要落哪些样本：窗口与代码写在这一处，不散落在调用处。

    **主数据要的快照一份不能少**：名单组四份（主板/创业板/科创板/北交所）+ 停牌组两份
    （东财区间 / 百度按日），与 `master.SNAPSHOT_NAMES` 一致——重抓会覆盖 manifest，
    少一份就会把 `read_master` 弄断。名单前三份从 `fetch.LISTINGS` 来、北交所走 relay
    （见 `BSE_LISTING_KEY`），停牌两份见 `em_suspend_frame` / `baidu_suspend_frame`。

    真正发请求的是 `sources/akshare/fetch.py`——每日任务用的就是它。在这里再写一遍参数拼装
    迟早漂：漂了的样子是"样本重放全绿、线上天天告警"，两边各自都测得过。

    key 的约定是 `<函数名>__<参数>`，双下划线分隔：key 直接可做文件名，参数一眼可见。
    换窗口就是换 key，覆盖同名文件等于把一份已批准的样本悄悄换掉。

    分钟线是唯一不带窗口的 key（`__{period}min`）：源没有窗口参数，每次抓都是"最近 1970 根"
    （ADR-0009 决定 6），所以重抓必然覆盖同名文件、内容整体前移。这在本项目里只对它成立，
    后果也写在这里：分钟样本的断言不许钉具体日期，否则下次重抓后自己变红。
    """
    start, end = window
    tag = f"{start:%Y%m%d}_{end:%Y%m%d}"

    def calendar_frame() -> Sequence[Row]:
        """日历：sina 全史打底 + 同花顺未来段并集（同花顺只有滚动 1 年，
        历史段替代不了；未来段它优先）。同花顺失败只丢未来段，不丢全史。"""
        rows = [dict(row) for row in fetch.fetch_calendar(call=call)]
        if hithink is not None:
            try:
                known = {str(row.get("trade_date"))[:10] for row in rows}
                for item in hithink.trading_days().get("item") or []:
                    if isinstance(item, Mapping):
                        day = to_date(item.get("date"))
                        if day is not None and day.isoformat() not in known:
                            rows.append({"trade_date": day.isoformat()})
            except Exception as exc:
                print(f"[hithink] 日历未来段没拿到（{exc}），只落 sina 全史", file=sys.stderr)
        return rows

    listing_cache: list[dict[str, Any]] | None = None

    def listing_frame(function: str, group: str) -> Sequence[Row]:
        nonlocal listing_cache
        if hithink is not None:
            try:
                if listing_cache is None:
                    listing_cache = _hithink_listing_rows(hithink)
                rows = _listing_group(listing_cache, group)
                if rows:
                    return rows
            except Exception as exc:
                print(f"[hithink] 名单 {group} 没拿到（{exc}），落回原源", file=sys.stderr)
        if group == "BJ":
            return relay_listing_frame(relay_call=relay_call)
        return fetch.listing_frame(function, group, call=call)

    def daily_frame(symbol: str, adjust: str) -> Sequence[Row]:
        if hithink is not None:
            try:
                rows = _hithink_daily_rows(hithink, symbol, start, end, adjust)
                if rows:
                    return rows
            except Exception as exc:
                print(f"[hithink] 日线 {symbol} 没拿到（{exc}），落回 sina", file=sys.stderr)
        return fetch.daily_frame(symbol, start, end, adjust=adjust, call=call)

    fetchers: dict[str, Fetcher] = {
        "tool_trade_date_hist_sina": calendar_frame,
        # 北交所名单：同花顺优先（它有 BSE 全量），落回 relay `stock_basic`
        BSE_LISTING_KEY: partial(listing_frame, "", "BJ"),
        # 停牌两份（任务 #57）：键进 `master.SUSPENSION_SNAPSHOT_NAMES`，缺一份 read_master 拒收
        EM_SUSPEND_KEY: partial(em_suspend_frame, call=call),
        BAIDU_SUSPEND_KEY: partial(baidu_suspend_frame, call=call),
    }
    # `partial` 而不是闭包：闭包捕获循环变量会让所有 key 都抓最后一只票，而 key 的名字
    # 全对得上——那种错只有 `partial` 的实参绑定才不会犯。
    for function, group in fetch.LISTINGS:
        fetchers[f"{function}__{group}"] = partial(listing_frame, function, group)
    for symbol in symbols:
        for adjust, name in FRAMES:
            fetchers[f"stock_zh_a_daily__{symbol}__{tag}__{name}"] = partial(
                daily_frame, symbol, adjust
            )
        for period in periods:
            fetchers[f"stock_zh_a_minute__{symbol}__{period}min"] = partial(
                fetch.minute_frame, symbol, period, call=call
            )
    return fetchers


def main(
    argv: list[str] | None = None,
    *,
    call: fetch.AkCall | None = None,
    relay_call: RelayCall | None = None,
    hithink: HithinkClient | None = None,
) -> int:
    """`capture_golden.py [start end] [symbols,csv]`，默认抓 2024 年 1 月的两只票。

    默认窗口是写死在这里的：黄金样本报的是"源在某个已知窗口里给了什么形状"，窗口跟着日期
    每天变会让样本每次重抓都是新数据，漂移与更新就分不开了。

    `call` 是抓取边界的注入点，测试用它换掉真网络；命令行上不暴露——手滑打错一个参数
    就该去改代码，而不是让一个只写着 `--call fake` 的选项把"抓的是真响应"这句话变得含糊。
    """
    args = list(sys.argv[1:] if argv is None else argv)
    window = (
        (datetime.strptime(args[0], "%Y%m%d").date(), datetime.strptime(args[1], "%Y%m%d").date())
        if len(args) >= 2
        else (date(2024, 1, 2), date(2024, 1, 31))
    )
    symbols = tuple(args[2].split(",")) if len(args) >= 3 else ("sh600519", "sz300750")
    out_dir = golden_dir()
    if hithink is None and call is None:
        try:
            hithink = HithinkClient()
        except HithinkUnavailable as exc:
            print(f"[hithink] {exc}；样本整批走原源", file=sys.stderr)
    fetchers = build_fetchers(window, symbols, call=call, relay_call=relay_call, hithink=hithink)
    records = capture(fetchers, out_dir, captured_at=datetime.now())
    for record in records:
        print(f"{record['status']:5} {record['key']} rows={record['rows']}")
    bad = [r for r in records if r["status"] != "ok"]
    if bad:
        print(
            f"{len(bad)} 个样本没抓到，原因见 {out_dir / MANIFEST_NAME}",
            file=sys.stderr,
        )
        return 1
    print(f"样本已落到 {out_dir}；纳入 tests/golden/ 需用户批准（05 Q1-③）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
