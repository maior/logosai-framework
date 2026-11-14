"""EXAONE Tabular — 표 데이터 분류·회귀 (LG AI Research, 2026-11-13).

LLMClient 가 아니다: 메시지 → 글 이 아니라 **CSV 두 장(학습·질의) → 예측**이다. 같은 클래스에
넣으면 LLMClient 의 계약이 깨지므로 따로 둔다. 학습 단계 없이 한 번의 호출로 예측한다.

    client = ExaoneTabularClient()                   # 키: EXAONE_API_KEY
    r = await client.classify(train_rows, test_rows, target="churn")
    r.labels            # ["1", "0", ...]   (질의 행 순서)
    r = await client.regress(train_df, test_df, target="price", output_type="full")
    r.interval(0.1, 0.9)  # [(p10, p50, p90), ...]

에이전트 도구로: ``register_tabular_tools(agent)`` → tabular_classify · tabular_regress.

실측 주의:
  - 429 "too many concurrent requests(600)" 가 잦다(서버 전체 한도) → 재시도가 기본이다.
  - HTTP 200 이어도 본문 result_code 가 실패일 수 있다 — 200 OK ≠ 성공.
  - LLMClient 를 거치지 않으므로 Pulse 기록(span)을 여기서 스스로 남긴다.
"""
from __future__ import annotations

import asyncio
import csv
import io
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple, Union

try:
    from loguru import logger
except ImportError:  # pragma: no cover
    import logging
    logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api.exaone.ai/v1"
_OUTPUT_TYPES = {"classification": ("class", "probability"), "regression": ("point", "full")}
_RETRY_STATUS = {429, 500, 502, 503, 504}

# 연결·전송 실패만 재시도한다. aiohttp.ClientError 는 OSError 하위가 아니다 — 응답 도중 끊김
# (ClientPayloadError, 2026-11-13 실측)이 재시도 없이 터졌다. 우리 코드의 버그(TypeError 등)는 넣지 않는다.
try:
    import aiohttp as _aiohttp
    _NETWORK_ERRORS: Tuple[type, ...] = (OSError, asyncio.TimeoutError, _aiohttp.ClientError)
except ImportError:  # pragma: no cover
    _NETWORK_ERRORS = (OSError, asyncio.TimeoutError)

TableLike = Any  # list[dict] | pandas.DataFrame | CSV 텍스트 | 파일 경로 | bytes
Transport = Callable[[str, Dict[str, str], Dict[str, str], Dict[str, bytes]], Awaitable[Tuple[int, Dict[str, Any]]]]


class TabularError(Exception):
    """API 가 실패를 돌려줬다(재시도 소진 포함). status = HTTP 상태 또는 본문 result_code."""

    def __init__(self, status: int, message: str, attempts: int = 1):
        super().__init__(f"EXAONE Tabular {status}: {message}")
        self.status = status
        self.attempts = attempts


@dataclass
class TabularResult:
    task: str
    target: str
    output_type: str
    attempts: int
    classes: Optional[List[str]] = None
    labels: Optional[List[str]] = None
    probabilities: Optional[List[Dict[str, float]]] = None
    predictions: Optional[List[float]] = None
    quantiles: Optional[List[List[float]]] = None
    quantile_levels: Optional[List[float]] = None
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)

    def interval(self, lo: float = 0.1, hi: float = 0.9) -> List[Tuple[float, float, float]]:
        """분포(output_type=full) 에서 행마다 (lo 분위, 중앙값, hi 분위)."""
        if not self.quantiles:
            raise ValueError("No quantiles — interval() only works on a regress(output_type='full') result.")
        levels = self.quantile_levels or []

        def at(q: float, row: List[float]) -> float:
            i = min(range(len(levels)), key=lambda k: abs(levels[k] - q))
            return row[i]

        return [(at(lo, r), at(0.5, r), at(hi, r)) for r in self.quantiles]


# ── 입력 정규화 ─────────────────────────────────────────────────────────
def _to_csv_bytes(data: TableLike, what: str) -> bytes:
    if hasattr(data, "to_csv"):                                    # pandas.DataFrame
        return data.to_csv(index=False).encode("utf-8")
    if isinstance(data, bytes):
        return data
    if isinstance(data, Path):
        return data.read_bytes()
    if isinstance(data, str):
        if "\n" in data:
            return data.encode("utf-8")
        if os.path.isfile(data):
            return Path(data).read_bytes()
        raise ValueError(f"{what}: neither CSV text nor an existing file path — {data[:80]!r}")
    if isinstance(data, list):
        if not data:
            return b""
        cols: List[str] = []
        for row in data:
            for k in row:
                if k not in cols:
                    cols.append(k)
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=cols, lineterminator="\n")
        w.writeheader()
        w.writerows(data)
        return buf.getvalue().encode("utf-8")
    raise ValueError(f"{what}: unsupported type {type(data).__name__} (expected list[dict], DataFrame, CSV text, a path, or bytes)")


def _shape(blob: bytes) -> Tuple[List[str], int]:
    rows = list(csv.reader(io.StringIO(blob.decode("utf-8-sig"))))
    rows = [r for r in rows if any(c.strip() for c in r)]
    return (rows[0] if rows else []), max(len(rows) - 1, 0)


# ── 전송 (기본: aiohttp) ───────────────────────────────────────────────
async def _aiohttp_transport(url: str, headers: Dict[str, str], fields: Dict[str, str],
                             files: Dict[str, bytes], timeout: float = 300) -> Tuple[int, Dict[str, Any]]:
    import aiohttp

    form = aiohttp.FormData()
    for k, v in fields.items():
        form.add_field(k, v)
    for k, blob in files.items():
        form.add_field(k, blob, filename=f"{k}.csv", content_type="text/csv")
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as s:
        async with s.post(url, headers=headers, data=form) as r:
            try:
                body = await r.json(content_type=None)
            except Exception:
                body = {"result_code": r.status, "description": (await r.text())[:500]}
            return r.status, body if isinstance(body, dict) else {"result_code": r.status, "description": str(body)[:500]}


class ExaoneTabularClient:
    def __init__(self, api_key: Optional[str] = None, base_url: Optional[str] = None, *,
                 max_retries: int = 5, backoff: float = 2.0, max_wait: float = 30.0, timeout: float = 300,
                 transport: Optional[Transport] = None, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep):
        self.api_key = api_key or os.getenv("EXAONE_API_KEY")
        if not self.api_key:
            raise ValueError("EXAONE_API_KEY is not set — export it or pass api_key=...")
        self.base_url = (base_url or os.getenv("EXAONE_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
        self.max_retries, self.backoff, self.max_wait, self.timeout = max_retries, backoff, max_wait, timeout
        self._transport = transport
        self._sleep = sleep

    async def classify(self, train: TableLike, test: TableLike, *, target: str,
                       output_type: str = "class") -> TabularResult:
        """분류. output_type: class(라벨) | probability(클래스별 확률)."""
        return await self._run("classification", train, test, target, output_type)

    async def regress(self, train: TableLike, test: TableLike, *, target: str,
                      output_type: str = "point") -> TabularResult:
        """회귀. output_type: point(점 예측) | full(분위수 999개 분포)."""
        return await self._run("regression", train, test, target, output_type)

    # ──────────────────────────────────────────────────────────────────
    async def _run(self, task: str, train: TableLike, test: TableLike, target: str, output_type: str) -> TabularResult:
        # 요청 전에 막는다 — 서버는 422 로 같은 말을 하지만 그건 호출(과 대기열 자리)을 쓴 뒤다.
        if output_type not in _OUTPUT_TYPES[task]:
            raise ValueError(f"output_type for {task} must be one of {_OUTPUT_TYPES[task]} — got {output_type!r}")
        train_b, test_b = _to_csv_bytes(train, "학습 데이터"), _to_csv_bytes(test, "질의 데이터")
        train_cols, n_train = _shape(train_b)
        _, n_test = _shape(test_b)
        if n_train == 0:
            raise ValueError("The training data has no rows.")
        if n_test == 0:
            raise ValueError("The test data has no rows.")
        if target not in train_cols:
            raise ValueError(f"target '{target}' is not a column of the training data — columns: {train_cols}")

        span = self._span_start(task, target, n_train, n_test)
        t0 = time.time()
        meta = {"provider": "exaone", "task": task, "target": target, "output_type": output_type,
                "train_rows": n_train, "test_rows": n_test}
        try:
            body, attempts = await self._post(task, train_b, test_b, target, output_type)
        except TabularError as e:
            self._span_end(span, False, str(e), {**meta, "status": e.status, "attempts": e.attempts,
                                                 "duration_ms": (time.time() - t0) * 1000})
            raise
        result = self._parse(task, target, output_type, body.get("data") or {}, attempts)
        self._span_end(span, True, f"{n_test} rows predicted",
                       {**meta, "attempts": attempts, "duration_ms": (time.time() - t0) * 1000})
        return result

    async def _post(self, task, train_b, test_b, target, output_type) -> Tuple[Dict[str, Any], int]:
        url = f"{self.base_url}/tabular/{task}"
        headers = {"Authorization": f"Bearer {self.api_key}"}
        fields = {"mode": "default", "output_type": output_type, "target_columns": target}
        files = {"train_file": train_b, "test_file": test_b}
        status, msg = 0, ""
        for attempt in range(self.max_retries + 1):
            try:
                if self._transport is not None:
                    status, body = await self._transport(url, headers, fields, files)
                else:
                    status, body = await _aiohttp_transport(url, headers, fields, files, self.timeout)
            except _NETWORK_ERRORS as e:
                status, body = 0, {"description": f"{type(e).__name__}: {e}"}
            code = body.get("result_code", status)
            try:
                code = int(code)
            except (TypeError, ValueError):
                code = status
            if status == 200 and code == 200:
                return body, attempt + 1
            msg = body.get("description") or f"HTTP {status}"
            # 하루 한도(429 'day limit')는 기다려도 오늘 풀리지 않는다 — 재시도는 시간만 쓴다(2026-11-13 실측).
            quota = "day limit" in str(msg).lower()
            retryable = not quota and (status == 0 or status in _RETRY_STATUS or code in _RETRY_STATUS)
            if not retryable:
                raise TabularError(code if status == 200 else status, msg, attempt + 1)
            if attempt < self.max_retries:
                wait = min(self.backoff * (2 ** attempt), self.max_wait)
                logger.debug(f"EXAONE Tabular 재시도 {attempt + 1}/{self.max_retries} ({status}: {msg}) — {wait:.1f}s 대기")
                await self._sleep(wait)
        raise TabularError(status or 0, f"gave up after {self.max_retries} retries — {msg}", self.max_retries + 1)

    @staticmethod
    def _parse(task, target, output_type, data, attempts) -> TabularResult:
        r = TabularResult(task=task, target=target, output_type=output_type, attempts=attempts, raw=data)
        classes = (data.get("classes") or [None])[0]
        r.classes = [str(c) for c in classes] if classes else None
        if data.get("labels") is not None:                      # [row][target]
            r.labels = [str(row[0]) for row in data["labels"]]
        if data.get("probabilities") is not None:               # [row][target][class]
            r.probabilities = [dict(zip(r.classes or [], row[0])) for row in data["probabilities"]]
        if data.get("predictions") is not None:                 # (n, 1)
            r.predictions = [float(row[0]) for row in data["predictions"]]
        if data.get("quantiles") is not None:                   # (n, 1, N)
            r.quantiles = [[float(v) for v in row[0]] for row in data["quantiles"]]
            n = len(r.quantiles[0]) if r.quantiles else 0
            levels = data.get("quantile_levels")
            if levels and isinstance(levels[0], list):          # 실측: [target][N] 로 한 겹 감싸여 온다
                levels = levels[0]
            r.quantile_levels = [float(v) for v in levels] if levels else [i / (n + 1) for i in range(1, n + 1)]
        return r

    # ── 관측: LLMClient 를 거치지 않으니 스스로 남긴다 ─────────────────
    @staticmethod
    def _span_start(task, target, n_train, n_test):
        try:
            from .trace_span import TraceSpan
            return TraceSpan.start(name=f"tabular.exaone.{task}", stage="external",
                                   input_text=f"target={target} train={n_train} test={n_test}")
        except Exception:
            return None

    @staticmethod
    def _span_end(span, success, output, metadata):
        if span is None:
            return
        try:
            span.end(success=success, output=output, metadata=metadata)
        except Exception:
            pass  # 관측이 예측을 망치지 않는다


# ── 에이전트 도구 ───────────────────────────────────────────────────────
_TOOL_PARAMS = {
    "train_csv": {"type": "string", "description": "학습 데이터 — CSV 텍스트(첫 줄=칸 이름) 또는 CSV 파일 경로. target 칸 포함"},
    "test_csv": {"type": "string", "description": "예측할 행 — CSV 텍스트 또는 파일 경로. target 칸은 없어도 된다"},
    "target": {"type": "string", "description": "예측할 칸 이름"},
}


def register_tabular_tools(agent, client: Optional[ExaoneTabularClient] = None) -> ExaoneTabularClient:
    """에이전트에 tabular_classify · tabular_regress 도구를 단다. 오류는 예외 대신 {"error": ...} 로 돌려준다
    — 예외는 에이전트 도구 루프를 끊지만, 결과로 돌려주면 LLM 이 읽고 고쳐 다시 부를 수 있다."""
    client = client or ExaoneTabularClient()

    async def classify(train_csv: str, test_csv: str, target: str, output_type: str = "class") -> Dict[str, Any]:
        try:
            r = await client.classify(train_csv, test_csv, target=target, output_type=output_type)
        except (ValueError, TabularError) as e:
            return {"error": str(e)}
        out = {"target": r.target, "classes": r.classes}
        if r.labels is not None:
            out["labels"] = r.labels
        if r.probabilities is not None:
            out["probabilities"] = r.probabilities
        return out

    async def regress(train_csv: str, test_csv: str, target: str, output_type: str = "point") -> Dict[str, Any]:
        try:
            r = await client.regress(train_csv, test_csv, target=target, output_type=output_type)
        except (ValueError, TabularError) as e:
            return {"error": str(e)}
        if r.quantiles is not None:                             # 999개를 LLM 에 쏟지 않는다 — 구간으로
            return {"target": r.target,
                    "intervals": [{"p10": lo, "p50": mid, "p90": hi} for lo, mid, hi in r.interval(0.1, 0.9)]}
        return {"target": r.target, "predictions": r.predictions}

    agent.register_tool(
        "tabular_classify",
        "표 데이터 분류 (EXAONE Tabular). 학습 CSV 로 질의 CSV 각 행의 범주를 예측한다. "
        "output_type: class(라벨) | probability(확률)",
        classify, {**_TOOL_PARAMS, "output_type": {"type": "string", "description": "class | probability"}})
    agent.register_tool(
        "tabular_regress",
        "표 데이터 회귀 (EXAONE Tabular). 학습 CSV 로 질의 CSV 각 행의 숫자를 예측한다. "
        "output_type: point(예측값) | full(p10·p50·p90 구간)",
        regress, {**_TOOL_PARAMS, "output_type": {"type": "string", "description": "point | full"}})
    return client
