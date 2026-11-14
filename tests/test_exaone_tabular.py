"""EXAONE Tabular — 표 데이터 분류·회귀 클라이언트 (2026-11-13).

LLMClient 가 아니다. 계약이 다르다: 메시지 → 글 이 아니라 CSV 두 장(학습·질의) → 예측.
  POST {base}/tabular/classification | /tabular/regression   (multipart: train_file, test_file,
  mode=default, output_type, target_columns)  →  {"result_code":200,"description":null,"data":{...}}

실측(2026-11-13):
  - 429 "service is busy, too many concurrent requests(600)" 가 잦다(서버 전체 한도). 2~5회 재시도로 성공.
  - 없는 target → 422 (재시도해도 같다).
  - test 에 target 칸이 있어도 받는다.

계약:
  - 입력: list[dict] · DataFrame(to_csv) · CSV 텍스트 · 파일 경로 · bytes. 해석 못 하면 ValueError.
  - 요청 전에 막는다(비용 0): target 이 학습 칸에 없음 · 학습/질의 행 0개 · 키 없음.
  - 429·5xx·연결 실패만 재시도(지수 대기). 다른 4xx 는 즉시 TabularError.
  - 결과는 행 단위로 펴서 돌려준다: labels[i] · probabilities[i]{class:p} · predictions[i] · quantiles[i][999].
  - 호출마다 Pulse span 하나 (stage=external) — LLMClient 를 거치지 않으니 스스로 남긴다.
  - 에이전트 도구: tabular_classify · tabular_regress. 분포는 999개 대신 구간(p10·p50·p90)으로 준다.
"""
import json

import pytest

from logosai.utils import exaone_tabular as et

TRAIN = [{"fee": 30, "months": 40, "churn": 0}, {"fee": 110, "months": 3, "churn": 1}, {"fee": 90, "months": 5, "churn": 1}]
TEST = [{"fee": 100, "months": 2}, {"fee": 25, "months": 30}]


class Transport:
    """가짜 전송 — (status, body) 를 차례로 돌려주고 받은 요청을 적는다."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    async def __call__(self, url, headers, fields, files):
        self.calls.append({"url": url, "headers": headers, "fields": fields, "files": files})
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def ok(data):
    return 200, {"result_code": 200, "description": None, "data": data}


BUSY = (429, {"result_code": 429, "description": "RateLimitError,service is busy, too many concurrent requests(600)"})


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("EXAONE_API_KEY", "sk-exaone-test")
    monkeypatch.setenv("LOGOS_PULSE_DISABLED", "1")


@pytest.fixture
def sleeps():
    return []


def _client(transport, sleeps, **kw):
    async def fake_sleep(s):
        sleeps.append(s)
    return et.ExaoneTabularClient(transport=transport, sleep=fake_sleep, **kw)


# ── 요청 모양 ───────────────────────────────────────────────────────────
async def test_classify_posts_multipart_and_flattens_labels(sleeps):
    t = Transport(ok({"target_columns": ["churn"], "classes": [["0", "1"]], "labels": [["1"], ["0"]], "probabilities": None}))
    r = await _client(t, sleeps).classify(TRAIN, TEST, target="churn")
    call = t.calls[0]
    assert call["url"] == "https://api.exaone.ai/v1/tabular/classification"
    assert call["headers"]["Authorization"] == "Bearer sk-exaone-test"
    assert call["fields"] == {"mode": "default", "output_type": "class", "target_columns": "churn"}
    train_csv = call["files"]["train_file"].decode()
    assert train_csv.splitlines()[0] == "fee,months,churn" and "110,3,1" in train_csv
    assert call["files"]["test_file"].decode().splitlines() == ["fee,months", "100,2", "25,30"]
    assert r.labels == ["1", "0"] and r.classes == ["0", "1"] and r.attempts == 1


async def test_probability_rows_map_classes(sleeps):
    t = Transport(ok({"target_columns": ["churn"], "classes": [["0", "1"]], "labels": None,
                      "probabilities": [[[0.9, 0.1]], [[0.2, 0.8]]]}))
    r = await _client(t, sleeps).classify(TRAIN, TEST, target="churn", output_type="probability")
    assert t.calls[0]["fields"]["output_type"] == "probability"
    assert r.probabilities == [{"0": 0.9, "1": 0.1}, {"0": 0.2, "1": 0.8}]


async def test_regress_point_and_full(sleeps):
    t = Transport(ok({"target_columns": ["churn"], "predictions": [[85.9], [117.0]]}),
                  ok({"target_columns": ["churn"], "quantiles": [[[float(i) for i in range(999)]]]}))
    c = _client(t, sleeps)
    r = await c.regress(TRAIN, TEST, target="churn")
    assert t.calls[0]["url"].endswith("/tabular/regression") and t.calls[0]["fields"]["output_type"] == "point"
    assert r.predictions == [85.9, 117.0]
    r2 = await c.regress(TRAIN, TEST[:1], target="churn", output_type="full")
    assert len(r2.quantiles[0]) == 999
    assert r2.quantile_levels[0] == pytest.approx(1 / 1000)            # 응답에 없으면 i/(N+1) 로 만든다
    lo, mid, hi = r2.interval(0.1, 0.9)[0]
    assert (lo, mid, hi) == (99.0, 499.0, 899.0)


async def test_real_quantile_levels_shape_is_per_target(sleeps):
    """실측(2026-11-13): quantile_levels 는 [target][N] 로 한 겹 감싸여 온다. 가짜만 믿고 평평한 목록을
    가정했다가 interval() 이 list - float 로 터졌다."""
    levels = [(i + 1) / 1000 for i in range(999)]
    t = Transport(ok({"target_columns": ["y"], "predictions": None,
                      "quantiles": [[[float(i) for i in range(999)]]], "quantile_levels": [levels]}))
    r = await _client(t, sleeps).regress(TRAIN, TEST[:1], target="churn", output_type="full")
    assert r.quantile_levels == levels
    assert r.interval(0.1, 0.9)[0] == (99.0, 499.0, 899.0)


@pytest.mark.parametrize("bad", ["regression", "point"])
async def test_wrong_output_type_is_rejected_before_request(sleeps, bad):
    t = Transport()
    with pytest.raises(ValueError):
        await _client(t, sleeps).classify(TRAIN, TEST, target="churn", output_type=bad)
    assert t.calls == []


# ── 입력 형태 ───────────────────────────────────────────────────────────
async def test_csv_text_path_and_bytes_inputs(sleeps, tmp_path):
    p = tmp_path / "train.csv"
    p.write_text("fee,months,churn\n30,40,0\n110,3,1\n")
    t = Transport(*[ok({"classes": [["0", "1"]], "labels": [["1"]]})] * 3)
    c = _client(t, sleeps)
    await c.classify(str(p), "fee,months\n100,2\n", target="churn")
    await c.classify(p, b"fee,months\n100,2\n", target="churn")
    await c.classify("fee,months,churn\n30,40,0\n", "fee,months\n1,2\n", target="churn")
    assert all(call["files"]["train_file"].startswith(b"fee,months,churn") for call in t.calls)


async def test_dataframe_input(sleeps):
    pd = pytest.importorskip("pandas")
    t = Transport(ok({"classes": [["0", "1"]], "labels": [["1"], ["0"]]}))
    await _client(t, sleeps).classify(pd.DataFrame(TRAIN), pd.DataFrame(TEST), target="churn")
    assert t.calls[0]["files"]["test_file"].decode().splitlines()[0] == "fee,months"


@pytest.mark.parametrize("train, test, target, why", [
    (TRAIN, TEST, "price", "price"),                 # 학습 칸에 없는 target — 서버는 422 를 낸다, 비용 전에 막는다
    ([], TEST, "churn", "training data has no rows"),
    (TRAIN, [], "churn", "test data has no rows"),
    ("no-such-file.csv", TEST, "churn", "CSV"),      # 줄바꿈 없는 문자열이 파일도 아니면 해석할 수 없다
])
async def test_invalid_input_fails_before_any_request(sleeps, train, test, target, why):
    t = Transport()
    with pytest.raises(ValueError, match=why):
        await _client(t, sleeps).classify(train, test, target=target)
    assert t.calls == []


def test_missing_key_fails_at_construction(monkeypatch):
    monkeypatch.delenv("EXAONE_API_KEY")
    with pytest.raises(ValueError, match="EXAONE_API_KEY"):
        et.ExaoneTabularClient()
    assert et.ExaoneTabularClient(api_key="sk-explicit").api_key == "sk-explicit"   # 대조군


# ── 재시도 ─────────────────────────────────────────────────────────────
async def test_busy_is_retried_with_growing_waits(sleeps):
    t = Transport(BUSY, BUSY, ok({"classes": [["0", "1"]], "labels": [["1"], ["0"]]}))
    r = await _client(t, sleeps, backoff=2.0).classify(TRAIN, TEST, target="churn")
    assert r.attempts == 3 and len(t.calls) == 3
    assert sleeps == [2.0, 4.0]


async def test_connection_error_and_5xx_are_retried(sleeps):
    t = Transport(OSError("reset"), (503, {"result_code": 503, "description": "down"}),
                  ok({"classes": [["0", "1"]], "labels": [["1"], ["0"]]}))
    assert (await _client(t, sleeps).classify(TRAIN, TEST, target="churn")).attempts == 3


async def test_dropped_response_body_is_retried(sleeps):
    """실측(2026-11-13): 서버가 응답 도중 끊어 aiohttp.ClientPayloadError. 이건 OSError 가 아니라서
    'aiohttp 오류는 OSError 하위' 라는 가정으로는 재시도 없이 터졌다."""
    aiohttp = pytest.importorskip("aiohttp")
    t = Transport(aiohttp.ClientPayloadError("Response payload is not completed"),
                  ok({"classes": [["0", "1"]], "labels": [["1"], ["0"]]}))
    assert (await _client(t, sleeps).classify(TRAIN, TEST, target="churn")).attempts == 2


async def test_programming_errors_are_not_swallowed_as_network(sleeps):
    """대조군 — 재시도 그물을 넓혀도 우리 코드의 버그(TypeError 등)는 재시도로 숨기지 않는다."""
    t = Transport(TypeError("bug"))
    with pytest.raises(TypeError):
        await _client(t, sleeps).classify(TRAIN, TEST, target="churn")
    assert sleeps == []


async def test_client_error_is_not_retried(sleeps):
    t = Transport((422, {"result_code": 422, "description": "UnprocessableContentError"}))
    with pytest.raises(et.TabularError) as e:
        await _client(t, sleeps).classify(TRAIN, TEST, target="churn")
    assert e.value.status == 422 and "Unprocessable" in str(e.value)
    assert len(t.calls) == 1 and sleeps == []


async def test_retries_exhausted_raises_with_last_status(sleeps):
    t = Transport(*[BUSY] * 3)
    with pytest.raises(et.TabularError) as e:
        await _client(t, sleeps, max_retries=2).classify(TRAIN, TEST, target="churn")
    assert e.value.status == 429 and len(t.calls) == 3


async def test_200_with_error_result_code_is_an_error(sleeps):
    """HTTP 200 이어도 본문 result_code 가 실패면 실패다 — 200 OK ≠ 성공."""
    t = Transport((200, {"result_code": 422, "description": "bad", "data": None}))
    with pytest.raises(et.TabularError):
        await _client(t, sleeps).classify(TRAIN, TEST, target="churn")


# ── 관측 ───────────────────────────────────────────────────────────────
@pytest.fixture
def spans(monkeypatch):
    rec = []

    class Span:
        def __init__(self, **kw):
            self.start_kw, self.end_kw = kw, None
            rec.append(self)

        def end(self, **kw):
            self.end_kw = kw

    from logosai.utils import trace_span
    monkeypatch.setattr(trace_span.TraceSpan, "start", classmethod(lambda cls, **kw: Span(**kw)))
    return rec


async def test_success_records_one_external_span(sleeps, spans):
    t = Transport(BUSY, ok({"classes": [["0", "1"]], "labels": [["1"], ["0"]]}))
    await _client(t, sleeps).classify(TRAIN, TEST, target="churn")
    assert len(spans) == 1
    s = spans[0]
    assert s.start_kw["name"] == "tabular.exaone.classification" and s.start_kw["stage"] == "external"
    assert s.end_kw["success"] is True
    meta = s.end_kw["metadata"]
    assert (meta["train_rows"], meta["test_rows"], meta["attempts"], meta["target"]) == (3, 2, 2, "churn")


async def test_failure_records_failed_span(sleeps, spans):
    t = Transport((422, {"result_code": 422, "description": "bad"}))
    with pytest.raises(et.TabularError):
        await _client(t, sleeps).classify(TRAIN, TEST, target="churn")
    assert spans[0].end_kw["success"] is False and spans[0].end_kw["metadata"]["status"] == 422


# ── 에이전트 도구 ───────────────────────────────────────────────────────
class FakeAgent:
    def __init__(self):
        self.tools = {}

    def register_tool(self, name, description, executor, parameters=None):
        self.tools[name] = {"description": description, "executor": executor, "parameters": parameters}


async def test_tools_register_and_execute(sleeps):
    t = Transport(ok({"classes": [["0", "1"]], "labels": [["1"]]}),
                  ok({"quantiles": [[[float(i) for i in range(999)]]]}))
    agent = FakeAgent()
    et.register_tabular_tools(agent, client=_client(t, sleeps))
    assert set(agent.tools) == {"tabular_classify", "tabular_regress"}
    assert {"train_csv", "test_csv", "target"} <= set(agent.tools["tabular_regress"]["parameters"])

    out = await agent.tools["tabular_classify"]["executor"](
        train_csv="fee,months,churn\n30,40,0\n110,3,1\n", test_csv="fee,months\n100,2\n", target="churn")
    assert out["labels"] == ["1"]
    out = await agent.tools["tabular_regress"]["executor"](
        train_csv="fee,months,churn\n30,40,0\n", test_csv="fee,months\n100,2\n", target="churn", output_type="full")
    assert "quantiles" not in out                       # 999개를 LLM 에 쏟지 않는다
    assert out["intervals"] == [{"p10": 99.0, "p50": 499.0, "p90": 899.0}]
    json.dumps(out)                                     # 도구 결과는 JSON 으로 직렬화된다


async def test_tool_reports_error_instead_of_raising(sleeps):
    """도구 실행기가 예외를 던지면 에이전트 루프가 끊긴다 — 오류를 결과로 돌려 LLM 이 읽게 한다."""
    agent = FakeAgent()
    et.register_tabular_tools(agent, client=_client(Transport(), sleeps))
    out = await agent.tools["tabular_classify"]["executor"](train_csv="a,b\n1,2\n", test_csv="a\n1\n", target="zzz")
    assert "error" in out and "zzz" in out["error"]


async def test_daily_quota_is_not_retried(sleeps):
    """실측(2026-11-13): 키 하나에 '하루 100회' 한도가 있고 초과도 429 로 온다. 혼잡 429 처럼 기다려 봐야
    오늘은 풀리지 않는다 — 재시도는 시간만 쓴다. 즉시 실패시키고 사유를 그대로 보인다."""
    t = Transport((429, {"result_code": 429, "description": "RateLimitError,day limit(100), called 100 times today"}))
    with pytest.raises(et.TabularError, match="day limit") as e:
        await _client(t, sleeps).classify(TRAIN, TEST, target="churn")
    assert e.value.status == 429 and len(t.calls) == 1 and sleeps == []
