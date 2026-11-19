"""Resident — one long-lived agent that holds goals, runs them on a schedule and keeps a journal.

It does not plan or act by itself: each run is handed to an executor (the orchestrator, an ACP
agent, a function). What the resident adds is continuity — which goals exist, when each is due,
what happened last time — and the rules that keep unattended runs honest and bounded:
a person adds or approves goals, a failed run is recorded as failed, a goal that keeps failing
is paused, and one tick runs at most a fixed number of goals.
"""
import asyncio
import json
import pytest

from logosai.agent_types import AgentResponse, AgentResponseType
from logosai.resident import Resident, ResidentRejected, ResidentStore


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def _resident(tmp_path, executor, clock=None, notify=None, **kw):
    clock = clock or Clock()
    store = ResidentStore(tmp_path, clock=clock)
    return Resident("desk", executor, store=store, notify=notify, clock=clock, **kw), store, clock


def _ok(text="환율은 1,380원입니다"):
    async def run(goal_text):
        return AgentResponse(type=AgentResponseType.SUCCESS, content={"answer": text}, message="ok")
    return run


def _tick(resident):
    return asyncio.run(resident.tick())


# ── goals belong to a person ──────────────────────────────────────────────────

def test_a_goal_added_by_a_person_is_active_and_due_at_once(tmp_path):
    r, store, _ = _resident(tmp_path, _ok())
    g = store.add_goal("매일 환율 요약", every_seconds=3600, by="owner")
    assert g.status == "active" and g.added_by == "owner"
    entries = _tick(r)
    assert [e["goal_id"] for e in entries] == [g.id] and entries[0]["ok"] is True


def test_a_goal_needs_an_owner_a_text_and_a_sane_interval(tmp_path):
    _, store, _ = _resident(tmp_path, _ok())
    for kw in ({"by": " "}, {"text": "  "}, {"every_seconds": 5}):
        args = {"text": "환율 요약", "every_seconds": 3600, "by": "owner", **kw}
        with pytest.raises(ResidentRejected):
            store.add_goal(args.pop("text"), **args)
    assert store.goals() == []


def test_a_goal_the_agent_proposes_does_not_run_until_approved(tmp_path):
    calls = []

    async def run(text):
        calls.append(text)
        return {"answer": "done"}
    r, store, _ = _resident(tmp_path, run)
    g = r.propose_goal("주간 보고서 초안", every_seconds=7 * 86400, reason="같은 요청이 3주 연속 들어왔다")
    assert g.status == "proposed"
    assert _tick(r) == [] and calls == []
    assert not any("approve" in n for n in dir(r))             # the agent has no way to approve
    store.approve_goal(g.id, by="owner")
    assert len(_tick(r)) == 1 and calls == ["주간 보고서 초안"]


# ── schedule ──────────────────────────────────────────────────────────────────

def test_a_goal_runs_again_only_after_its_interval(tmp_path):
    r, store, clock = _resident(tmp_path, _ok())
    store.add_goal("환율 요약", every_seconds=3600, by="owner")
    assert len(_tick(r)) == 1
    clock.t += 3599
    assert _tick(r) == []
    clock.t += 2
    assert len(_tick(r)) == 1


def test_one_tick_runs_a_bounded_number_of_goals_oldest_first(tmp_path):
    ran = []

    async def run(text):
        ran.append(text)
        return {"answer": "ok"}
    r, store, clock = _resident(tmp_path, run, max_runs_per_tick=2)
    for i in range(4):
        store.add_goal(f"goal-{i}", every_seconds=3600, by="owner")
        clock.t += 1
    assert len(_tick(r)) == 2 and ran == ["goal-0", "goal-1"]
    assert len(_tick(r)) == 2 and ran[2:] == ["goal-2", "goal-3"]     # the rest wait for the next tick


# ── honest outcomes ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("result, fragment", [
    (AgentResponse(type=AgentResponseType.ERROR, content={"error": "API 503"}, message="API 503"), "API 503"),
    ({"result": {"error": "분석할 숫자 데이터가 없습니다"}}, "숫자 데이터"),
    ({"answer": "부산 날씨만", "evaluation": {"passed": False, "reason": "비교가 없다"}}, "비교가 없다"),
])
def test_a_run_that_failed_is_journaled_as_failed(tmp_path, result, fragment):
    async def run(text):
        return result
    r, store, _ = _resident(tmp_path, run)
    store.add_goal("날씨 비교", every_seconds=3600, by="owner")
    entry = _tick(r)[0]
    assert entry["ok"] is False and fragment in entry["reason"]


def test_an_executor_exception_is_a_failed_run_not_a_crash(tmp_path):
    async def run(text):
        raise RuntimeError("connection refused")
    r, store, _ = _resident(tmp_path, run)
    store.add_goal("환율 요약", every_seconds=3600, by="owner")
    entry = _tick(r)[0]
    assert entry["ok"] is False and "connection refused" in entry["reason"]


def test_an_empty_answer_is_not_a_success(tmp_path):
    async def run(text):
        return {"answer": "   "}
    r, store, _ = _resident(tmp_path, run)
    store.add_goal("환율 요약", every_seconds=3600, by="owner")
    assert _tick(r)[0]["ok"] is False


def test_a_goal_that_keeps_failing_is_paused_and_a_person_resumes_it(tmp_path):
    state = {"fail": True}
    notes = []

    async def run(text):
        if state["fail"]:
            raise RuntimeError("down")
        return {"answer": "ok"}

    async def notify(entry):
        notes.append(entry)
    r, store, clock = _resident(tmp_path, run, notify=notify, pause_after_failures=3)
    g = store.add_goal("환율 요약", every_seconds=60, by="owner")
    for _ in range(3):
        _tick(r)
        clock.t += 61
    assert store.goal(g.id).status == "paused"
    assert _tick(r) == []                                      # paused goals do not run
    assert notes[-1]["event"] == "goal_paused" and notes[-1]["goal_id"] == g.id
    state["fail"] = False
    store.resume_goal(g.id, by="owner")
    assert _tick(r)[0]["ok"] is True and store.goal(g.id).consecutive_failures == 0


def test_a_success_resets_the_failure_count(tmp_path):
    seq = [RuntimeError("x"), RuntimeError("x"), {"answer": "ok"}, RuntimeError("x")]

    async def run(text):
        step = seq.pop(0)
        if isinstance(step, Exception):
            raise step
        return step
    r, store, clock = _resident(tmp_path, run, pause_after_failures=3)
    g = store.add_goal("환율 요약", every_seconds=60, by="owner")
    for _ in range(4):
        _tick(r)
        clock.t += 61
    assert store.goal(g.id).status == "active" and store.goal(g.id).consecutive_failures == 1


# ── continuity ────────────────────────────────────────────────────────────────

def test_state_survives_a_restart(tmp_path):
    clock = Clock()
    r, store, _ = _resident(tmp_path, _ok(), clock=clock)
    g = store.add_goal("환율 요약", every_seconds=3600, by="owner")
    _tick(r)
    r2, store2, _ = _resident(tmp_path, _ok(), clock=clock)     # a new process
    assert store2.goal(g.id).runs == 1
    assert _tick(r2) == []                                      # not due again just because it restarted
    journal = [json.loads(line) for line in (tmp_path / "journal.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(journal) == 1 and journal[0]["goal_id"] == g.id and journal[0]["answer"].startswith("환율은")


def test_notify_receives_each_run_and_its_failure_does_not_stop_the_tick(tmp_path):
    seen = []

    async def notify(entry):
        seen.append(entry["ok"])
        raise RuntimeError("telegram down")
    r, store, _ = _resident(tmp_path, _ok(), notify=notify)
    store.add_goal("a", every_seconds=3600, by="owner")
    store.add_goal("b", every_seconds=3600, by="owner")
    assert len(_tick(r)) == 2 and seen == [True, True]


def test_run_forever_stops_when_asked(tmp_path):
    r, store, _ = _resident(tmp_path, _ok())
    store.add_goal("환율 요약", every_seconds=3600, by="owner")

    async def main():
        stop = asyncio.Event()
        task = asyncio.create_task(r.run_forever(poll_seconds=0.01, stop=stop))
        await asyncio.sleep(0.05)
        stop.set()
        await asyncio.wait_for(task, timeout=1)
    asyncio.run(main())
    assert store.goals()[0].runs == 1


# ── orchestrator transcript ───────────────────────────────────────────────────

from logosai.resident import judge, parse_orchestrator_stream  # noqa: E402


def _sse(*events):
    return "".join(f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n" for name, data in events)


def test_transcript_with_a_passing_evaluation_is_a_completed_run():
    out = parse_orchestrator_stream(_sse(
        ("agent_start", {"agent_id": "weather_agent"}), ("agent_start", {"agent_id": "llm_search_agent"}),
        ("final_result", {"code": 0, "data": {"result": "부산이 더 따뜻합니다",
                                              "metadata": {"result_evaluation": {"passed": True, "reason": "비교함"}}}})))
    assert out["answer"] == "부산이 더 따뜻합니다" and out["agents"] == ["weather_agent", "llm_search_agent"]
    assert judge(out) == ""


def test_transcript_whose_evaluation_failed_is_a_failed_run_even_with_code_zero():
    out = parse_orchestrator_stream(_sse(
        ("result_evaluation", {"passed": False, "score": 0.0, "reason": "비교가 없다"}),
        ("final_result", {"code": 0, "data": {"result": "# busan 현재 날씨"}})))
    assert "비교가 없다" in judge(out)


def test_a_skipped_evaluation_is_not_treated_as_a_verdict():
    out = parse_orchestrator_stream(_sse(
        ("final_result", {"code": 0, "data": {"result": "답", "metadata": {
            "result_evaluation": {"passed": True, "skipped": True, "reason": "eval unavailable"}}}})))
    assert "evaluation" not in out and judge(out) == ""


def test_transcript_without_a_final_result_is_a_failed_run():
    out = parse_orchestrator_stream(_sse(("agent_start", {"agent_id": "weather_agent"})))
    assert judge(out) == "the run returned no answer"


def test_an_error_in_the_final_result_is_a_failed_run():
    out = parse_orchestrator_stream(_sse(("final_result", {"code": 0, "data": {"result": {"error": "invalid UUID"}}})))
    assert "invalid UUID" in judge(out)


def test_a_fallback_answer_is_a_failed_run_even_though_it_has_text_and_code_zero():
    """2026-11-18: 계획이 거절되면 오케스트레이터가 일반 모델의 답(가정 환율)을 code 0 으로 보냈고,
    상주 에이전트는 그것을 끝난 실행으로 적었다 — 6회전 중 3회."""
    out = parse_orchestrator_stream(_sse(("final_result", {"code": 0, "data": {
        "result": "환율을 1,300원으로 가정하면 195,000원입니다.", "agent_results": [],
        "metadata": {"fallback": True, "reason": "agent_unavailable"}}})))
    assert out["answer"].startswith("환율을")          # 답은 일지에 남긴다 — 무엇이 나갔는지 보여야 한다
    assert "fallback" in judge(out) and "agent_unavailable" in judge(out)


def test_an_ordinary_answer_with_other_metadata_is_not_called_a_fallback():
    out = parse_orchestrator_stream(_sse(("final_result", {"code": 0, "data": {
        "result": "200,325원입니다.", "metadata": {"fallback": False, "trace_id": "t"}}})))
    assert "fallback" not in out and judge(out) == ""


# ── observability: a run is visible in Pulse ──────────────────────────────────
# The resident had no trace of its own: only what the orchestrator recorded on its side. A run now
# leaves a span (the root of that run's trace), an execution row keyed by that span, and — on the
# transition only — an event when a goal is paused. Sending goes through pulse_client, so the
# opt-in / test block there applies; here the transport is replaced to read what would be sent.

@pytest.fixture
def pulse(monkeypatch):
    from logosai.utils import pulse_client
    sent = []

    async def fake_post(endpoint, data):
        sent.append((endpoint.rsplit("/", 1)[-1], data))
    monkeypatch.setattr(pulse_client, "_post", fake_post)
    return sent


def _of(sent, kind):
    return [d for k, d in sent if k == kind]


def test_a_run_sends_a_span_and_an_execution_that_share_an_id(tmp_path, pulse):
    r, store, _ = _resident(tmp_path, _ok())
    g = store.add_goal("환율 요약", every_seconds=3600, by="owner")
    _tick(r)
    span, = _of(pulse, "span")
    execution, = _of(pulse, "execution")
    assert span["name"] == "resident.run" and span["agent_id"] == "resident:desk" and span["status"] == "success"
    assert span["parent_id"] == "" and span["metadata"]["goal_id"] == g.id and span["metadata"]["stage"] == "ingress"
    assert execution["execution_id"] == span["span_id"]                 # the tree endpoint resolves either
    assert execution["metadata"]["trace_id"] == span["trace_id"]
    assert execution["agent_id"] == "resident:desk" and execution["success"] is True
    assert execution["query"] == "환율 요약" and execution["error_message"] == ""
    assert _of(pulse, "event") == []                                     # nothing happened worth an event


def test_a_failed_run_is_sent_as_failed_with_its_reason(tmp_path, pulse):
    async def run(text):
        return {"answer": "부산 날씨만", "evaluation": {"passed": False, "reason": "비교가 없다"}}
    r, store, _ = _resident(tmp_path, run)
    store.add_goal("날씨 비교", every_seconds=3600, by="owner")
    _tick(r)
    assert _of(pulse, "span")[0]["status"] == "error" and "비교가 없다" in _of(pulse, "span")[0]["output_text"]
    execution, = _of(pulse, "execution")
    assert execution["success"] is False and "비교가 없다" in execution["error_message"]


def test_the_executor_runs_inside_the_runs_trace(tmp_path, pulse):
    from logosai.utils.trace_span import get_current_span_id, get_current_trace_id
    seen = {}

    async def run(text):
        seen["trace"], seen["span"] = get_current_trace_id(), get_current_span_id()
        return {"answer": "ok"}
    r, store, _ = _resident(tmp_path, run)
    store.add_goal("환율 요약", every_seconds=3600, by="owner")
    _tick(r)
    span, = _of(pulse, "span")
    assert seen == {"trace": span["trace_id"], "span": span["span_id"]}
    assert get_current_trace_id() is None                                # and the run does not leak its trace


def test_each_run_is_its_own_trace(tmp_path, pulse):
    r, store, _ = _resident(tmp_path, _ok())
    store.add_goal("a", every_seconds=3600, by="owner")
    store.add_goal("b", every_seconds=3600, by="owner")
    _tick(r)
    spans = _of(pulse, "span")
    assert len(spans) == 2 and spans[0]["trace_id"] != spans[1]["trace_id"]


def test_pausing_a_goal_sends_one_event_at_the_transition(tmp_path, pulse):
    async def run(text):
        raise RuntimeError("down")
    r, store, clock = _resident(tmp_path, run, pause_after_failures=2)
    g = store.add_goal("환율 요약", every_seconds=60, by="owner")
    for _ in range(3):
        _tick(r)
        clock.t += 61
    events = _of(pulse, "event")
    assert [e["event_type"] for e in events] == ["resident.goal_paused"]       # once, not per failed run
    assert events[0]["severity"] == "warning" and events[0]["agent_id"] == "resident:desk"
    assert events[0]["payload"]["goal_id"] == g.id and "down" in events[0]["payload"]["reason"]
    assert len(_of(pulse, "span")) == 2                                         # the paused goal stopped running


def test_a_broken_transport_does_not_fail_or_hide_the_run(tmp_path, monkeypatch):
    from logosai.utils import pulse_client

    async def boom(endpoint, data):
        raise RuntimeError("pulse down")
    monkeypatch.setattr(pulse_client, "_post", boom)
    r, store, _ = _resident(tmp_path, _ok())
    store.add_goal("환율 요약", every_seconds=3600, by="owner")
    entry = _tick(r)[0]
    assert entry["ok"] is True and store.journal()[-1]["ok"] is True


def test_a_cancelled_run_still_closes_its_span(tmp_path, pulse):
    async def run(text):
        raise asyncio.CancelledError()
    r, store, _ = _resident(tmp_path, run)
    store.add_goal("환율 요약", every_seconds=3600, by="owner")
    with pytest.raises(asyncio.CancelledError):
        _tick(r)
    from logosai.utils.trace_span import get_current_trace_id
    assert get_current_trace_id() is None


def test_the_orchestrator_request_carries_the_runs_trace():
    from logosai.resident import orchestrator_request
    from logosai.utils.trace_span import TraceSpan
    assert orchestrator_request("환율", email="") == {"query": "환율"}          # outside a run: nothing extra
    span = TraceSpan.start("probe.resident.request")
    try:
        body = orchestrator_request("환율", email="a@example.com")
    finally:
        span.end()
    assert body["email"] == "a@example.com"
    assert body["context"] == {"trace": {"trace_id": span.trace_id, "parent_id": span.id}}


# ── heartbeat: a supervisor can tell a running resident from a stuck one ──────

def test_run_forever_writes_its_pid_to_the_heartbeat_file_every_cycle(tmp_path):
    import os
    r, store, _ = _resident(tmp_path, _ok())
    beat = tmp_path / "logs" / "resident.heartbeat"

    async def main():
        stop = asyncio.Event()
        task = asyncio.create_task(r.run_forever(poll_seconds=0.01, stop=stop, heartbeat=beat))
        await asyncio.sleep(0.05)
        first = beat.stat().st_mtime_ns
        await asyncio.sleep(0.05)
        stop.set()
        await asyncio.wait_for(task, timeout=1)
        return first
    first = asyncio.run(main())
    assert beat.read_text().splitlines()[0] == str(os.getpid())       # the supervisor checks this pid is alive
    assert beat.stat().st_mtime_ns > first                            # and that the file keeps being refreshed


def test_no_heartbeat_file_unless_asked(tmp_path):
    r, store, _ = _resident(tmp_path, _ok())

    async def main():
        stop = asyncio.Event()
        task = asyncio.create_task(r.run_forever(poll_seconds=0.01, stop=stop))
        await asyncio.sleep(0.03)
        stop.set()
        await asyncio.wait_for(task, timeout=1)
    asyncio.run(main())
    assert [p.name for p in tmp_path.iterdir() if "heartbeat" in p.name] == []


def test_an_unwritable_heartbeat_does_not_stop_the_resident(tmp_path):
    r, store, _ = _resident(tmp_path, _ok())
    store.add_goal("환율 요약", every_seconds=3600, by="owner")
    (tmp_path / "blocker").write_text("x")
    blocked = tmp_path / "blocker" / "x.heartbeat"                   # its parent is a file

    async def main():
        stop = asyncio.Event()
        task = asyncio.create_task(r.run_forever(poll_seconds=0.01, stop=stop, heartbeat=blocked))
        await asyncio.sleep(0.05)
        stop.set()
        await asyncio.wait_for(task, timeout=1)
    asyncio.run(main())
    assert store.goals()[0].runs == 1


# ── what a person sees in the terminal ────────────────────────────────────────
# 2026-11-19: `resident run --once` printed the first 160 characters of the answer as stored. For an
# agent that answers with an HTML card that was "# 💱 환율 변환 결과 ## 📊 데이터 출처 **🌐 …" and then
# `<div style='background:linear-gradient(…` — the amount never reached the screen. The journal keeps
# the answer as it came; the preview is for reading.

from logosai.resident import plain_preview  # noqa: E402

CARD = ("# 💱 환율 변환 결과\n\n## 📊 데이터 출처\n**🌐 데이터 제공:** [네이버 환율 API](https://m.search.naver.com)\n"
        "<div style='background:linear-gradient(135deg, #f5f7fa 0%, #e4e8f0 100%); padding:10px;'>\n"
        "<div style='font-size:18px;'>$ 100.00</div>\n<div>→</div>\n<div>1 USD = 1,330.5000 KRW</div>\n"
        "<div style='font-weight:bold'>₩ 133,050.00</div>\n</div>")


def test_the_preview_of_an_html_card_shows_the_amount_not_the_markup():
    out = plain_preview(CARD)
    assert "₩ 133,050.00" in out and "1 USD = 1,330.5000 KRW" in out
    assert "<div" not in out and "linear-gradient" not in out and "https://" not in out
    assert "네이버 환율 API" in out and "**" not in out and "\n" not in out


def test_plain_text_is_left_as_it_is():
    assert plain_preview("섭씨 30도는 화씨 86도입니다.") == "섭씨 30도는 화씨 86도입니다."
    assert plain_preview("3 < 5 이고 5 > 3 입니다") == "3 < 5 이고 5 > 3 입니다"          # 부등호는 태그가 아니다
    assert plain_preview("색상 코드는 #1E90FF 입니다") == "색상 코드는 #1E90FF 입니다"     # 제목 표시가 아닌 # 은 남긴다
    assert plain_preview("3 * 4 = 12") == "3 * 4 = 12"


def test_a_long_answer_is_cut_and_says_so():
    out = plain_preview("가" * 1000, limit=240)
    assert len(out) == 240 and out.endswith("…")
    assert plain_preview("가" * 240, limit=240) == "가" * 240


def test_nothing_to_show_is_an_empty_string():
    assert plain_preview("") == "" and plain_preview(None) == "" and plain_preview("<div></div>\n\n") == ""


def test_the_cli_prints_previews_through_plain_preview():
    """결선 — run 과 journal 두 출력이 모두 이 함수를 지난다 (한쪽만 고치면 다른 쪽은 계속 마크업을 찍는다)."""
    import ast
    import inspect
    from logosai.cli import main as cli
    tree = ast.parse(inspect.getsource(cli))
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "plain_preview"]
    assert len(calls) >= 2
    src = inspect.getsource(cli)
    assert "e['answer'])[:160]" not in src and "or '')[:120]" not in src
