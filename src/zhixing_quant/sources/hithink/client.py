"""同花顺 Financial-API 客户端（ADR-0027）：REST 信封、限流退避、dump 续传下载。

全项目唯一碰同花顺网络的地方——适配器（`daily.py` 等）不联网，黄金样本才能离线
重放（03 §二 L2），与 akshare/relay/ngw 同一条分工。`transport`/`opener` 是注入点：
测试塞假响应，CI 不依赖真实网络与 Key。

2026-12-19 探针实测钉死的几条（连接器文档同源记录）：

- 成功须同时满足 HTTP 200 且信封 `code == 0`；业务错误也是 HTTP 200 + 非零 code
  （1002 代码格式错、1003 参数越界、4001 限流）。
- 响应无限流头，QPS/日额度不公开——日常同步只用 dump 把请求压到个位数，
  429/code=4001 按 1→5→30 分钟阶梯退避，`daily_limited` 当日停手不重试。
- 预签名 URL 约 5 分钟过期且是短期凭据：只在本进程内用，禁打印/落盘/写日志；
  全量 dump 约 184MB，一次性 read 会被中途掐断，必须流式 + Range 续传。
- key 沿 ADR-0014：git 外 `~/.zhixing_secrets/hithink.key`（chmod 600），
  缺失/为空要响（`HithinkUnavailable`），不静默降级成"这个源不存在"。
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from zhixing_quant import config

BASE_URL = "https://fuyao.aicubes.cn"
KEY_FILE = "hithink.key"
#: 退避阶梯（秒）：1 → 5 → 30 分钟，与 relay 同口径（ADR-0014 决定 2）。
BACKOFF_SECONDS: Sequence[int] = (60, 300, 1800)
#: dump 类型 → 端点段。日常只用 `daily-k-10d`；全量 `daily-k` 只作低频回填。
DUMP_TYPES = ("daily-k-10d", "daily-k", "adjustment-factors")


class HithinkUnavailable(RuntimeError):
    """key 缺失/为空，或退避阶梯走完仍拿不到——调用方按"这个源今天没开始"处置。"""


class HithinkDailyLimited(HithinkUnavailable):
    """日额度耗尽（`daily_limited`）：当日停手，次日再试，不进退避阶梯。"""


class HithinkApiError(RuntimeError):
    """业务层错误（HTTP 200 + code != 0，或非 200 非限流）。带 code 供调用方分流。"""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(f"同花顺 code={code}: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True)
class TransportResponse:
    status: int
    headers: Mapping[str, str]
    body: bytes


#: 注入边界：完整 URL + 请求头 → 响应。真实现走 urllib 且禁用重定向
#: （认证请求跟随重定向会把 key 头带去别的 host）。
Transport = Callable[[str, Mapping[str, str]], TransportResponse]


class DownloadStream(Protocol):
    """dump 下载的流式响应形状：状态、头、分块读。"""

    status: int
    headers: Mapping[str, str]

    def read(self, size: int) -> bytes: ...

    def __enter__(self) -> DownloadStream: ...

    def __exit__(self, *exc: object) -> None: ...


#: 注入边界：预签名 URL + Range 头 → 流。URL 只在进程内传递，不进日志。
Opener = Callable[[str, Mapping[str, str]], DownloadStream]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args: Any, **_kwargs: Any) -> None:
        return None


def _urllib_transport(timeout: float) -> Transport:
    opener = urllib.request.build_opener(_NoRedirect)

    def send(url: str, headers: Mapping[str, str]) -> TransportResponse:
        request = urllib.request.Request(url, headers=dict(headers), method="GET")
        try:
            with opener.open(request, timeout=timeout) as response:
                return TransportResponse(
                    status=response.status,
                    headers=dict(response.headers.items()),
                    body=response.read(),
                )
        except urllib.error.HTTPError as exc:
            return TransportResponse(
                status=exc.code,
                headers=dict(exc.headers.items()) if exc.headers else {},
                body=exc.read(),
            )

    return send


class _UrllibStream:
    def __init__(self, response: Any) -> None:
        self._response = response
        self.status: int = response.status
        self.headers: Mapping[str, str] = dict(response.headers.items())

    def read(self, size: int) -> bytes:
        data: bytes = self._response.read(size)
        return data

    def __enter__(self) -> _UrllibStream:
        return self

    def __exit__(self, *exc: object) -> None:
        self._response.close()


def _urllib_opener(timeout: float) -> Opener:
    def open_stream(url: str, headers: Mapping[str, str]) -> DownloadStream:
        request = urllib.request.Request(url, headers=dict(headers), method="GET")
        try:
            response = urllib.request.urlopen(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            raise HithinkUnavailable(f"dump 下载 HTTP {exc.code}") from exc
        return _UrllibStream(response)

    return open_stream


def load_key(key_file: Path | None = None) -> str:
    """读 key 文件。缺失/为空响 `HithinkUnavailable`——不静默（ADR-0014 决定 5）。"""
    path = key_file if key_file is not None else config.relay_key_file(KEY_FILE)
    if not path.is_file():
        raise HithinkUnavailable(
            f"没有同花顺 key 文件 {path}：把轮换后的 key 放进去（chmod 600）再跑，"
            "缺失时这个源停更并响，不静默降级"
        )
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        raise HithinkUnavailable(f"同花顺 key 文件 {path} 是空的：配上再跑")
    return text


class HithinkClient:
    """同花顺 REST 客户端。构造即读 key（缺失立刻响，不等第一次请求）。"""

    def __init__(
        self,
        *,
        key: str | None = None,
        key_file: Path | None = None,
        transport: Transport | None = None,
        opener: Opener | None = None,
        timeout: float = 20.0,
        sleep: Callable[[float], None] = time.sleep,
        backoff: Sequence[int] = BACKOFF_SECONDS,
    ) -> None:
        self._key = key if key is not None else load_key(key_file)
        self._transport = transport if transport is not None else _urllib_transport(timeout)
        self._opener = opener if opener is not None else _urllib_opener(max(timeout, 120.0))
        self._sleep = sleep
        self._backoff = backoff

    def get_json(self, path: str) -> dict[str, Any]:
        """GET 一个 API 路径，返回信封的 `data`。限流退避，业务错误抛 `HithinkApiError`。"""
        url = path if path.startswith("http") else f"{BASE_URL}{path}"
        errors: list[str] = []
        for attempt in range(len(self._backoff) + 1):
            try:
                response = self._transport(url, {"X-api-key": self._key})
            except OSError as exc:
                errors.append(f"{type(exc).__name__}: {exc}")
                if attempt < len(self._backoff):
                    self._sleep(self._backoff[attempt])
                continue
            if response.status == 429:
                detail = _envelope(response.body)
                if detail.get("daily_limited") or _data_flag(detail, "daily_limited"):
                    raise HithinkDailyLimited("同花顺日额度耗尽（daily_limited）：当日停手")
                errors.append("HTTP 429 限流")
                if attempt < len(self._backoff):
                    wait = self._backoff[attempt]
                    retry_after = response.headers.get("Retry-After", "")
                    if retry_after.isdigit():
                        wait = max(wait, int(retry_after))
                    self._sleep(wait)
                continue
            envelope = _envelope(response.body)
            code = envelope.get("code")
            if response.status == 200 and code == 0:
                data = envelope.get("data")
                return data if isinstance(data, dict) else {}
            if code == 4001:
                if envelope.get("daily_limited") or _data_flag(envelope, "daily_limited"):
                    raise HithinkDailyLimited("同花顺日额度耗尽（code=4001）：当日停手")
                errors.append("code=4001 限流")
                if attempt < len(self._backoff):
                    self._sleep(self._backoff[attempt])
                continue
            raise HithinkApiError(
                int(code) if isinstance(code, int) else response.status,
                str(envelope.get("message") or f"HTTP {response.status}"),
            )
        raise HithinkUnavailable(
            f"同花顺 {path} 退避阶梯走完仍失败：{'；'.join(errors[-4:])}"
        )

    # 端点形状集中在这里：适配器只收 `data`，URL 改版只改这一处。
    # 参数口径均为 2026-12-19 探针实测过的形；清单外端点先最小验证再加（04 §五）。

    def snapshot(self, thscodes: Sequence[str], *, index: bool = False) -> dict[str, Any]:
        kind = "a-share-index" if index else "a-share"
        return self.get_json(f"/api/{kind}/prices/snapshot?thscodes={','.join(thscodes)}")

    def tickers(self, asset_type: str = "a-share", *, limit: int = 10000) -> dict[str, Any]:
        return self.get_json(
            f"/api/meta/tickers/list?asset_type={asset_type}&limit={limit}&offset=0"
        )

    def trading_days(self) -> dict[str, Any]:
        return self.get_json("/api/a-share/calendar/trading-days")

    def historical(
        self,
        thscode: str,
        *,
        start_ms: int,
        end_ms: int,
        adjust: str = "none",
        index: bool = False,
    ) -> dict[str, Any]:
        kind = "a-share-index" if index else "a-share"
        return self.get_json(
            f"/api/{kind}/prices/historical?thscode={thscode}&interval=1d"
            f"&start={start_ms}&end={end_ms}&adjust={adjust}"
        )

    def valuations(self, thscodes: Sequence[str]) -> dict[str, Any]:
        return self.get_json(f"/api/a-share/valuations/snapshot?thscodes={','.join(thscodes)}")

    def financials(
        self, thscode: str, *, statement: str = "income-statements", limit: int = 8
    ) -> dict[str, Any]:
        return self.get_json(
            f"/api/a-share/financials/{statement}?thscode={thscode}&period=quarterly&limit={limit}"
        )

    def download_dump(self, dump_type: str, outfile: Path, *, attempts: int = 10) -> Path:
        """签预签名 URL 并流式下载 dump Parquet，断线 Range 续传、过期重新签名。

        URL 只在进程内用：不打印、不落盘、不进异常消息。`.part` 文件是续传账本，
        下完原子改名——半截文件冒充完整 dump 是最坏的一种"成功"。
        """
        if dump_type not in DUMP_TYPES:
            raise ValueError(f"dump 类型只认 {DUMP_TYPES}，收到 {dump_type!r}")
        outfile.parent.mkdir(parents=True, exist_ok=True)
        part = outfile.with_suffix(outfile.suffix + ".part")
        total: int | None = None
        last_error = ""
        for _ in range(attempts):
            data = self.get_json(f"/api/dump/market-dumps/{dump_type}/download-url")
            url = str(data.get("presigned_url") or "")
            if not url:
                raise HithinkApiError(0, f"dump {dump_type} 没给 presigned_url")
            have = part.stat().st_size if part.exists() else 0
            headers = {"Range": f"bytes={have}-"} if have else {}
            try:
                with self._opener(url, headers) as stream:
                    if have and stream.status == 200:
                        have = 0  # 服务端忽略 Range：从头来，不拼错位文件
                    length = stream.headers.get("Content-Length", "")
                    if length.isdigit():
                        total = have + int(length)
                    with part.open("ab" if have else "wb") as fh:
                        while chunk := stream.read(1024 * 1024):
                            fh.write(chunk)
            except (OSError, HithinkUnavailable) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                continue
            if total is None or part.stat().st_size >= total:
                part.replace(outfile)
                return outfile
            last_error = f"下载不完整：{part.stat().st_size}/{total} 字节，续传中"
        raise HithinkUnavailable(f"dump {dump_type} 下载 {attempts} 次仍未完成：{last_error}")


def _envelope(body: bytes) -> dict[str, Any]:
    try:
        parsed = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _data_flag(envelope: Mapping[str, Any], name: str) -> bool:
    data = envelope.get("data")
    return bool(data.get(name)) if isinstance(data, dict) else False
