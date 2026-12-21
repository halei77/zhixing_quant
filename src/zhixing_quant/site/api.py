"""站点壳：一张页 + 四个端点（ADR-0013 决定 1、4；口令鉴权已按 ADR-0019 撤销）。

`/` 发 `site/static/` 里那三件静态件，`/api/*` 回数据。壳里没有口径（ADR-0013 决定 5）：token
数、价格口径行、"盘上 N 天而模板要 M 天"那句缺口，全部由 `prompt.build` 的返回值原样搬进响应，
页面只是把它们摆出来。这里只判两件事——留痕（决定 4）、请求里的字段到调用的对应。写在这里的
东西一旦被允许变多，站点就会长出第二套口径，而 ADR-0011 决定 3 那句"口径行由代码跟着配置生成，
模板作者删不掉"就白立了。

数据根与采集端同一个根（ADR-0012 决定 1）：站点读的是**发布过来**的干净区（ADR-0006 决定 1/2），
不是另抓一份。所以这个进程不需要采集能力，也不许在生成之路上联网（ADR-0012 决定 2）。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import asdict
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from zhixing_quant import config
from zhixing_quant.domain.calendar import TradingCalendar
from zhixing_quant.domain.security import Listing
from zhixing_quant.domain.symbol import UnknownCode, normalize_code
from zhixing_quant.site import chan, live, prompt, search, templates
from zhixing_quant.site.search import search_indexes
from zhixing_quant.site.templates import Selection
from zhixing_quant.sources.akshare.calendar import load_calendar
from zhixing_quant.sources.akshare.master import read_master

#: 06 §四 那句"上限 10 只"里的 10。它是产品口径，不是"这一页显示几条"，所以不从请求里来。
RECENT_CAP = 10
#: 缠论（笔级别）计算窗口（根）：展示统一 240 根（用户 2026-12-17 定），计算窗口
#: 按周期放大，早期结构才不缺前文。分钟源固定回最近约 1970 根（60 分实测约
#: 1068 根），窗口给到源的深度上限，实际根数以源为准、如实进 `basis_bars`。
CHAN_BASIS_BARS = {"daily": 800, "minute_60": 1500, "minute_30": 1800, "minute_5": 2000}
#: 详情页展示根数：四个周期统一 240 根。
DISPLAY_BARS = 240
#: 搜索一次回几条（下拉框容量），以及它的天花板——字典只有四千多只，而这是公网。
SEARCH_LIMIT = 20
SEARCH_MAX = 50
#: 旧前端那三件静态件的位置：包内目录，路径由本文件反推（与 `config.repo_root()` 同一手法——
#: 写死绝对路径换机即废，也过不了 02 §六 的路径扫描）。ADR-0018 后果二：新前端通过功能
#: 验收前它仍是线上，验收通过后退役（文件保留到 05 Q1-② 批准删除）。
STATIC_DIR = Path(__file__).resolve().parent / "static"
#: 新前端（Vue 3 + Vite）的构建产物（ADR-0018 决定 2）。它在 `.gitignore` 里（构建产物不
#: 入库），所以只在本机与发布目标上存在——测试一律读 `frontend/src`，不读这里。
FRONTEND_DIST = config.repo_root() / "frontend" / "dist"


def _assets_dir(static_dir: Path) -> Path:
    """`/assets` 该映到哪个目录：两种前端的落盘形状不一样，这一格就是那个不一样。

    - 新前端（`frontend/dist`）：Vite 把构建产物放在 `dist/assets/` 里面，`index.html` 引用
      的就是 `/assets/<hash>.js`，所以映到 `dist/assets`。
    - 旧前端（`site/static`）：三件**平铺**在目录里，`index.html` 引用 `/assets/style.css`，
      于是只能映到目录本身。

    判据是盘上有没有 `assets/` 子目录，不是"哪个前端"——那是 `served_dir()` 的事。两个形状都在
    并存期里活着（ADR-0018 后果二），所以这里都得能发，且各有测试钉着。
    """
    nested = static_dir / "assets"
    return nested if nested.is_dir() else static_dir


#: e2e 的定点开关：两个壳各有各的 spec，必须能各起一个服务各测各的（见 `served_dir`）。
#: 只认 `built` / `legacy` 两个值，写错就不起来——“猜一个”等于让那条 e2e 测到对面那个壳上去。
SHELL_ENV = "ZX_SITE_SHELL"
SHELLS = ("built", "legacy")


def served_dir(
    built: Path = FRONTEND_DIST, legacy: Path = STATIC_DIR, shell: str | None = None
) -> Path:
    """该发哪个前端目录（ADR-0018 决定 2）：构建产物在就发它，不在就退回旧的 `site/static`。

    退回**是契约内的情形**：后果二明写并存期里 `site/static` 仍是线上，所以退回不是谎报，是
    并存期的规定状态。两个都没有才起不来。

    那为什么不默默挑一个？因为代价二另外半句是「哪个是真前端要写清楚」——目录不能由构建时序
    悄悄决定，`main()` 会把它打进 stderr（写在服务自己的日志里，不是藏在代码里）。

    `shell`（`ZX_SITE_SHELL`）是并存期给 e2e 用的定点开关：`site.spec.ts` 测旧壳、
    `site-vue.spec.ts` 测新壳，两个 DOM 的 id 一个都不重叠，**共用一个服务就必然红一半**
    （2026-09-24 实测 3 红——不是断言松，是两条 spec 各测一个壳却指着同一个服务）。指名了
    就只认那一个，它不在就起来：退回去发另一个壳，那条 e2e 绿了也测不到自己该测的东西。

    两个目录都走参数：测试于是能在临时目录里各造一份，把四个分支全钉住，而不依赖 npm build
    （CI 的干净 checkout 里没有 dist——它在 .gitignore 里）。
    """
    if shell is not None and shell not in SHELLS:
        raise RuntimeError(f"{SHELL_ENV} 只认 {'/'.join(SHELLS)}，收到 {shell!r}")
    names = {"built": built, "legacy": legacy}
    for name in SHELLS if shell is None else (shell,):
        if (names[name] / "index.html").is_file():
            return names[name]
    if shell is not None:
        raise RuntimeError(f"{SHELL_ENV}={shell} 指名的 {names[shell]} 里没有 index.html")
    raise RuntimeError(
        f"两个前端目录都没有 index.html：{built} 与 {legacy}。"
        "先在 frontend/ 跑 npm run build（ADR-0018 决定 2）"
    )


#: http 中间件的下一个处理器。这一版 FastAPI 没导出这个别名，所以自己写。
_Dispatch = Callable[[Request], Awaitable[Response]]


class Entry(BaseModel):
    """留痕里的一条（ADR-0013 决定 4）。`at` 是写下的时刻，给人看"多久之前"。"""

    code: str
    name: str
    at: str


class CustomEntry(BaseModel):
    """自定义组合的一段数据选择（ADR-0017）：K线 dataset + 交易日数。"""

    dataset: str
    days: int


class PromptBody(BaseModel):
    """生成请求。`as_of` 不给就是今天：周日生成的提示词，末行自己退到周五那根K线

    （ADR-0012 决定 2：区间终点是 ≤ as_of 的最后一个交易日，不是 as_of 本身。）
    `custom` 只在 `template == "自定义"` 时用（ADR-0017）：K线四种 × 天数，字段与
    口径固定，前端传不进来。
    """

    code: str
    template: str
    as_of: date | None = None
    custom: list[CustomEntry] | None = None


class RecentBody(BaseModel):
    code: str


class Recent:
    """最近搜索的票：一份 JSON 数组，同码再搜置顶，满了淘汰队尾（ADR-0013 决定 4）。

    记的是**票**不是敲过的字符串，所以 `record` 之前先按代码去掉旧的自己——按条目数上限的话，
    把一只票搜三次就挤掉了另外两只，而 06 §四 那句的量词是"只"。
    """

    def __init__(self, path: Path, *, cap: int = RECENT_CAP) -> None:
        self._path = path
        self._cap = cap

    def load(self) -> list[Entry]:
        """没有文件就是"还没搜过"，不是错误。形状不对则是错误，不清空。"""
        if not self._path.is_file():
            return []
        raw: list[dict[str, Any]] = json.loads(self._path.read_text(encoding="utf-8"))
        return [Entry.model_validate(item) for item in raw]

    def record(self, code: str, name: str, *, at: str) -> list[Entry]:
        entries = [entry for entry in self.load() if entry.code != code]
        entries.insert(0, Entry(code=code, name=name, at=at))
        kept = entries[: self._cap]
        self._save(kept)
        return kept

    def _save(self, entries: Sequence[Entry]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = [entry.model_dump() for entry in entries]
        self._path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def create_app(
    *,
    listings: Sequence[Listing],
    cfg: templates.Config,
    calendar: TradingCalendar,
    recent: Recent,
    static_dir: Path = STATIC_DIR,
    minute_source: prompt.MinuteSource | None = None,
    daily_source: prompt.DailySource | None = None,
    index_daily_source: prompt.IndexDailySource | None = None,
    index_minute_source: prompt.IndexMinuteSource | None = None,
) -> FastAPI:
    """装配应用。依赖全部从参数进来（与 ADR-0010 决定 1 同一手法），只有 `main` 从盘上取。

    `static_dir` 也走参数：发哪个前端是装配决定，不是模块常量——测试于是能在临时目录里
    造一份假 dist 判"发的是谁"，而不必先跑一次 npm build（CI 的干净 checkout 里没有 dist）。

    字典既用来搜，也用来判"这只票存不存在"（`_known`）——同一份名单，不另立第二份答案。
    `minute_source`（ADR-0026）是分钟K活取能力：生产由 `main()` 装配，测试注入假件；
    没给就是过渡态——分钟段读盘（盘上已无）出交代，行为与 ADR-0025 落地日一致。
    `daily_source`（2026-11-11）是日K活取能力，只喂 K线查询：没给就是改版前的
    纯读盘行为，测试与离线场合照旧。`index_daily_source` 是指数页的同一件事：
    没给就只读参考表 `index_daily`。`index_minute_source` 喂详情页指数分钟周期：
    没给则指数分钟页出空表，不拿日线冒充。
    """
    book = search.Index(listings)
    names = {listing.code: listing.name for listing in listings}
    app = FastAPI(title="知行 · 提示词站点", docs_url=None, redoc_url=None)

    app.mount("/assets", StaticFiles(directory=_assets_dir(static_dir)), name="assets")

    @app.middleware("http")
    async def no_asset_cache(request: Request, call_next: _Dispatch) -> Response:
        """静态件永远重验（etag/304 很便宜）：页面更新而 JS 被旧缓存拖着走的现场，
        排查的人会以为是新代码坏了——这次站点二期的"说明不变"就是它。"""
        response = await call_next(request)
        if request.url.path.startswith("/assets") or request.url.path == "/":
            response.headers["Cache-Control"] = "no-cache"
        return response

    @app.get("/")
    def index() -> FileResponse:
        """站点那张页（06 §八-1 的全流程在这里走）。

        站点已无口令也无会话（ADR-0019）：这张页与它的静态件、数据端点一样，谁来都给。
        """
        return FileResponse(static_dir / "index.html")

    @app.get("/api/search")
    def api_search(q: str, limit: int = Query(SEARCH_LIMIT, ge=1, le=SEARCH_MAX)) -> Any:
        stocks = [{**asdict(hit), "kind": "stock"} for hit in book.match(q, limit=limit)]
        indexes = [
            {"code": h.code, "name": h.name, "by": h.by, "kind": h.kind} for h in search_indexes(q)
        ]
        return {"hits": [*indexes, *stocks]}

    @app.get("/api/templates")
    def api_templates() -> Any:
        return {"templates": [asdict(template) for template in cfg.templates]}

    def _custom_template(entries: list[CustomEntry]) -> Any:
        """ADR-0017：自定义 = 一次性合成的 Template。role/task/output 固定文案不由前端传，
        可变面收窄到 dataset × days；校验粒度与模板装载同级，全部 ValueError → 400 带原话。"""
        if not entries:
            raise ValueError("自定义组合是空的：至少要选一个K线类型")
        #: K线白名单与 layout.SPECS 里能按天窗读的那几个 dataset 一一对应（字面量而不是
        #: layout 常量：ADR-0012 决定 1——storage 只出现在组合根，壳层只认名字）。
        allowed = {"daily", "minute_1", "minute_5", "minute_30", "minute_60"}
        seen: set[str] = set()
        selections: list[Selection] = []
        for entry in entries:
            if entry.dataset not in allowed:
                raise ValueError(
                    f"自定义的 K线类型 {entry.dataset!r} 不在可选里：{'、'.join(sorted(allowed))}"
                )
            if entry.dataset in seen:
                raise ValueError(f"K线类型 {entry.dataset} 选了两次")
            # 1 分K 单独封顶：10 天 ≈ 56.6k token、30 天 ≈ 170k（设计合成 §三 实测估算），
            # 自定义面再放宽就会把 10 万阈值顶破；别的周期仍是 1–750。
            cap = 30 if entry.dataset == "minute_1" else 750
            if not 1 <= entry.days <= cap:
                raise ValueError(f"{entry.dataset} 的天数 {entry.days} 越界（1–{cap}）")
            seen.add(entry.dataset)
            selections.append(Selection(dataset=entry.dataset, days=entry.days))
        from zhixing_quant.site.templates import Template as _T

        return _T(
            name="自定义",
            role="你是资深 A 股分析师",
            task="按用户自选的K线周期与深度，给出趋势、量价与关键价位判断",
            data=tuple(selections),
            output=(
                "先给结论（看多/看空/观望 + 一句话理由），再给依据。\n"
                "每条依据都要引用具体日期与表中的价格，不许出现表中没有的数字。"
            ),
            format="markdown",
            fields=("open", "high", "low", "close", "volume", "amount"),
            adjust="backward",
            status="ready",
            waiting_on="",
        )

    @app.post("/api/prompt")
    def api_prompt(body: PromptBody) -> Any:
        """生成一条提示词。失败一律 400 带上原来那句话，不改写、不翻译。

        收口成一条 `except ValueError` 是因为生成路上**可预期**的失败全是它的子类——pending 模板、
        缺分母、空表、日历不覆盖、代码不认、模板名不存在、自定义组合不合法。不是 ValueError 的
        就是程序错，让它 500：把 bug 伪装成"请求不对"是排查路上最贵的一种礼貌。
        指数不走这里——模板是股票口径（06 §四），指数有自己的 K线查询。
        """
        try:
            if body.template == "自定义":
                template = _custom_template(body.custom or [])
            else:
                template = cfg.by_name(body.template)
            code = _known(body.code, names)
            built = prompt.build(
                template,
                code,
                body.as_of or date.today(),
                calendar=calendar,
                token_warn_above=cfg.token_warn_above,
                minute_source=minute_source,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"text": built.text, "tokens": built.tokens, "warn": built.warn}

    @app.get("/api/kline")
    def api_kline(
        code: str,
        kind: str = Query("stock", pattern="^(stock|index)$"),
        days: int = Query(DISPLAY_BARS, ge=5, le=500),
        period: str = Query("daily", pattern="^(daily|minute_60|minute_30|minute_5)$"),
    ) -> Any:
        """K线查询（不复权）。数据的口径与形状由 `prompt.read_kline` 定。

        个股给了 `daily_source`、指数给了 `index_daily_source` 就活取优先（装配在
        `main`，与 `minute_source` 同一条注入纪律）；没给或活取回空，`read_kline`
        退回读干净区日线 / 参考表 `index_daily`。`period` 是详情页周期切换
        （日K/60分/30分/5分），每个周期独立算缠论；`days` 是展示根数（默认 240）。
        """
        if kind == "stock":
            code = _known(code, names)
        # 缠论结构要够长的历史才完整（中枢/背驰都看前文）：计算窗口按周期取
        # CHAN_BASIS_BARS 根，展示仍是请求的 days 根，chan 的下标在纯层换算到
        # 展示坐标。一次取数两处用，不为指标再打一遍活取源。
        wide = prompt.read_kline(
            code,
            days=max(days, CHAN_BASIS_BARS[period]),
            kind=kind,
            period=period,
            daily_source=daily_source,
            index_daily_source=index_daily_source,
            minute_source=minute_source,
            index_minute_source=index_minute_source,
        )
        bars = wide[-days:]
        return {
            "kind": kind,
            "code": code,
            "period": period,
            "bars": bars,
            # 面板那一行的展示值（含涨跌幅）在纯层算好，壳只搬不改（ADR-0013 决定 5）。
            "quote": prompt.quote_of(bars),
            "chan": _chan_payload(wide, display=len(bars)),
        }

    @app.get("/api/recent")
    def api_recent_list() -> Any:
        return {"entries": recent.load()}

    @app.post("/api/recent")
    def api_recent_add(body: RecentBody) -> Any:
        """记下"看过的那只票"。名字从字典现取，不信前端传来的副本（决定 4 那句"真值是 code"）。"""
        code = _known(body.code, names)
        return {"entries": recent.record(code, names[code], at=_now())}

    return app


def _chan_payload(wide: list[dict[str, object]], *, display: int) -> dict[str, object] | None:
    """缠论字段：纯层算，壳只搬。算失败降级为 None 并记日志——指标是附加信息，
    不能拖垮 K线本身（页面没有 chan 就只画K线）。"""
    try:
        result = chan.analyze(chan.candles_of(wide))
        return chan.to_payload(result, basis_bars=len(wide), display_offset=len(wide) - display)
    except Exception as exc:
        print(f"缠论计算失败，降级为无指标：{exc!r}", file=sys.stderr)
        return None


def _known(text: str, names: Mapping[str, str]) -> str:
    """把请求里的代码规成字典的键。认不出、或不在字典里，都是 404。

    "这只票不存在"与"这只票没有K线"是两件事：前者在这里响，后者由 `prompt.build` 里那张空表的
    拒绝来说（ADR-0013 代价三）。混成一件事的话，用户会以为站点在骗他。
    """
    try:
        code = normalize_code(text)
    except UnknownCode as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if code not in names:
        raise HTTPException(status_code=404, detail=f"主数据里没有 {code}：搜索字典是它的出处")
    return code


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def build_parser() -> argparse.ArgumentParser:
    """`zx-site` 的参数表，一张空表——**空表不等于不判**。

    这个进程的可调项全在环境变量里（`ZX_SITE_HOST`/`ZX_SITE_PORT`），所以没有
    flag 可选；而 `parse_args` 对多出来的参数直接退 2，于是 `zx-site --port 8765` 的结局是"这条
    命令写错了"，不是"起了一个监听 8000 的服务"（独立审计 M1）。忽略参数的那条路在 systemd 里
    一定会走一遍：写单位文件的人照别的服务的习惯加 `--port`，然后端口就对不上反代，而日志上说服务
    起来了。
    """
    return argparse.ArgumentParser(
        prog="zx-site",
        description="提示词站点：一张页 + 四个端点。可调项只有 ZX_SITE_HOST / "
        "ZX_SITE_PORT 这两个环境变量，没有任何命令行参数",
    )


def main(argv: Sequence[str] | None = None) -> None:
    """进程入口（`zx-site`）。默认只绑本机：公网那一步在阿里云侧由反代给出（ADR-0006）。"""
    build_parser().parse_args(argv)
    served = served_dir(shell=os.environ.get(SHELL_ENV))
    print(f"zx-site 发前端目录：{served}", file=sys.stderr)
    cfg = templates.load(config.prompt_templates_file())
    app = create_app(
        listings=read_master().listings,
        cfg=cfg,
        calendar=load_calendar(until=date.today()),
        recent=Recent(config.site_recent_file()),
        static_dir=served,
        minute_source=live.make_minute_source(),
        daily_source=live.make_daily_source(hithink=live.default_hithink()),
        index_daily_source=live.make_index_daily_source(hithink=live.default_hithink()),
        index_minute_source=live.make_index_minute_source(),
    )
    host = os.environ.get("ZX_SITE_HOST", "127.0.0.1")
    port = int(os.environ.get("ZX_SITE_PORT", "8000"))
    uvicorn.run(app, host=host, port=port)
