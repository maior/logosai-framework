"""A newcomer's first five minutes — install, first LLM call, and what the SDK does unasked.

Measured 2026-11-13: `pip install logosai` + the README's first example raised a Korean
ImportError (the default provider's SDK is not a hard dependency), Pulse telemetry was on by
default (localhost traffic + a spool file in the home directory), and two Quick Start blocks
used a bare top-level `await`.
"""
import ast
import json
import re
from pathlib import Path

import pytest

from logosai.utils import llm_client as lc
from logosai.utils import pulse_client as pc

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "logosai"
README = (ROOT / "README.md").read_text(encoding="utf-8")
HANGUL = re.compile(r"[가-힣]")


# ── 1. first LLM call: errors say how to fix it, in English ─────────────────────────
def test_missing_provider_sdk_names_the_install_command(monkeypatch):
    monkeypatch.setitem(lc._PROVIDERS_AVAILABLE, "google", False)
    with pytest.raises(ImportError) as e:
        lc.LLMClient(provider="google", model="gemini-2.5-flash-lite")
    msg = str(e.value)
    assert 'pip install "logosai[llm]"' in msg
    assert "google-genai" in msg          # the single package, for people who want one provider
    assert "google" in msg
    assert not HANGUL.search(msg)


def test_installed_provider_sdk_does_not_raise(monkeypatch):
    """Control — the check above fails for the missing SDK, not for any construction."""
    monkeypatch.setitem(lc._PROVIDERS_AVAILABLE, "google", True)
    lc.LLMClient(provider="google", model="gemini-2.5-flash-lite", api_key="k")


def test_missing_sdk_for_openai_compatible_names_openai_package(monkeypatch):
    monkeypatch.setitem(lc._PROVIDERS_AVAILABLE, "openai", False)
    with pytest.raises(ImportError) as e:
        lc.LLMClient(provider="ollama", model="qwen3")
    assert "pip install openai" in str(e.value)


@pytest.mark.asyncio
async def test_missing_google_key_says_which_variable_and_how(monkeypatch):
    """The first call itself must carry the fix — initialize() only returns False and logs."""
    if not lc._PROVIDERS_AVAILABLE.get("google"):
        pytest.skip("google-genai not installed")
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setattr(lc, "get_api_key", lambda provider: None)
    client = lc.LLMClient(provider="google", model="gemini-2.5-flash-lite")
    assert await client.initialize() is False          # contract kept
    with pytest.raises(RuntimeError) as e:
        await client.invoke("hi")
    msg = str(e.value)
    assert "GOOGLE_API_KEY" in msg and "export GOOGLE_API_KEY=" in msg
    assert "LOGOSAI_LLM_PROVIDER" in msg   # the way out for people without a Google key
    assert "NoneType" not in msg
    assert not HANGUL.search(msg)


@pytest.mark.asyncio
@pytest.mark.parametrize("call", ["invoke_messages", "invoke_stream", "invoke_with_tools"])
async def test_every_call_path_reports_the_init_failure(monkeypatch, call):
    """Three entry points initialize lazily — a path left on the old check would still say NoneType."""
    if not lc._PROVIDERS_AVAILABLE.get("google"):
        pytest.skip("google-genai not installed")
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setattr(lc, "get_api_key", lambda provider: None)
    client = lc.LLMClient(provider="google", model="gemini-2.5-flash-lite")
    msgs = [{"role": "user", "content": "hi"}]
    with pytest.raises(RuntimeError, match="GOOGLE_API_KEY"):
        if call == "invoke_stream":
            async for _ in client.invoke_stream("hi"):
                pass
        elif call == "invoke_with_tools":
            await client.invoke_with_tools(msgs, tools=[])
        else:
            await client.invoke_messages(msgs)


def test_unknown_provider_lists_the_known_ones_in_english():
    with pytest.raises(ValueError) as e:
        lc.LLMClient(provider="no-such-provider", model="m")
    msg = str(e.value)
    assert "no-such-provider" in msg and "openai" in msg and "ollama" in msg
    assert not HANGUL.search(msg)


# ── 2. exception messages are English (everywhere outside the review layer) ──────────
#: The code-review layer keeps Korean messages for now: its tests are written against them
#: and it is not on a newcomer's path. Listed explicitly so the exemption cannot grow silently.
_EXEMPT_DIRS = ("review",)


def _korean_raises(source: str):
    """(line, text) for every `raise X("…")` whose literal text contains Hangul."""
    hits = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Raise) or not isinstance(node.exc, ast.Call):
            continue
        for sub in ast.walk(node.exc):
            if isinstance(sub, ast.Constant) and isinstance(sub.value, str) and HANGUL.search(sub.value):
                hits.append((node.lineno, sub.value[:60]))
    return hits


def test_korean_raise_detector_actually_detects():
    """Control for the sweep below — an empty result must mean 'none', not 'cannot see'."""
    src = 'def f(x):\n    raise ValueError(f"지원되지 않는 값: {x}")\n'
    assert _korean_raises(src) == [(2, "지원되지 않는 값: ")]
    assert _korean_raises('raise ValueError("unsupported")\n') == []


def test_no_korean_exception_messages_outside_review_layer():
    offenders = []
    scanned = 0
    for path in sorted(PKG.rglob("*.py")):
        rel = path.relative_to(PKG)
        if rel.parts[0] in _EXEMPT_DIRS or "examples" in rel.parts or "__pycache__" in rel.parts:
            continue
        scanned += 1
        for line, text in _korean_raises(path.read_text(encoding="utf-8")):
            offenders.append(f"{rel}:{line}: {text}")
    assert scanned > 100, f"scanned only {scanned} files — the sweep is not looking at the package"
    assert not offenders, "Korean exception messages:\n" + "\n".join(offenders)


# ── 3. Pulse telemetry is opt-in ─────────────────────────────────────────────────────
@pytest.fixture
def pulse_env(monkeypatch, tmp_path):
    """No env switches, an empty config file, and 'not under pytest' — a stranger's machine."""
    for name in ("LOGOS_PULSE_ENABLED", "LOGOS_PULSE_URL", "LOGOS_PULSE_DISABLED",
                 "LOGOSAI_PULSE_ALLOW_IN_TESTS"):
        monkeypatch.delenv(name, raising=False)
    cfg = tmp_path / "config.json"
    monkeypatch.setattr(pc, "_CONFIG_PATH", str(cfg))
    monkeypatch.setattr(pc, "_under_test", lambda: False)
    monkeypatch.setattr(pc, "_SPOOL_PATH", str(tmp_path / "spool.jsonl"))
    return cfg


def test_pulse_is_off_on_a_fresh_machine(pulse_env):
    assert pc.pulse_enabled() is False
    assert pc._sending_blocked() is True


def test_pulse_off_writes_nothing_to_disk(pulse_env, tmp_path):
    pc._spool_append("/api/v1/ingest/execution", {"execution_id": "x"})
    assert not (tmp_path / "spool.jsonl").exists()


def test_pulse_on_does_spool(pulse_env, tmp_path, monkeypatch):
    """Control — the 'writes nothing' test is measuring the switch, not a broken spool."""
    monkeypatch.setenv("LOGOS_PULSE_ENABLED", "1")
    pc._spool_append("/api/v1/ingest/execution", {"execution_id": "x"})
    assert (tmp_path / "spool.jsonl").exists()


@pytest.mark.parametrize("name,value", [("LOGOS_PULSE_ENABLED", "1"), ("LOGOS_PULSE_ENABLED", "true"),
                                        ("LOGOS_PULSE_URL", "http://pulse.internal:8095")])
def test_pulse_opt_in_by_env(pulse_env, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    assert pc.pulse_enabled() is True
    assert pc._sending_blocked() is False


def test_pulse_opt_in_by_config_file(pulse_env):
    pulse_env.write_text(json.dumps({"pulse": {"enabled": True}}))
    assert pc.pulse_enabled() is True
    assert pc._sending_blocked() is False


def test_config_without_pulse_section_stays_off(pulse_env):
    pulse_env.write_text(json.dumps({"llm": {"provider": "google"}}))
    assert pc.pulse_enabled() is False


def test_broken_config_file_stays_off(pulse_env):
    pulse_env.write_text("{not json")
    assert pc.pulse_enabled() is False


def test_explicit_env_false_beats_config(pulse_env, monkeypatch):
    pulse_env.write_text(json.dumps({"pulse": {"enabled": True}}))
    monkeypatch.setenv("LOGOS_PULSE_ENABLED", "false")
    assert pc.pulse_enabled() is False


def test_disabled_beats_every_opt_in(pulse_env, monkeypatch):
    pulse_env.write_text(json.dumps({"pulse": {"enabled": True}}))
    monkeypatch.setenv("LOGOS_PULSE_ENABLED", "1")
    monkeypatch.setenv("LOGOS_PULSE_DISABLED", "1")
    assert pc._sending_blocked() is True


def test_under_pytest_stays_blocked_even_when_opted_in(pulse_env, monkeypatch):
    monkeypatch.setattr(pc, "_under_test", lambda: True)
    monkeypatch.setenv("LOGOS_PULSE_ENABLED", "1")
    assert pc._sending_blocked() is True
    monkeypatch.setenv("LOGOSAI_PULSE_ALLOW_IN_TESTS", "1")
    assert pc._sending_blocked() is False


def test_stats_report_whether_pulse_is_on(pulse_env, monkeypatch):
    assert pc.get_pulse_stats()["enabled"] is False
    monkeypatch.setenv("LOGOS_PULSE_ENABLED", "1")
    assert pc.get_pulse_stats()["enabled"] is True


# ── 4. README: the first thing a newcomer copies actually runs ───────────────────────
def _quick_start_blocks():
    section = README.split("## Quick Start", 1)[1].split("\n## ", 1)[0]
    return re.findall(r"```python\n(.*?)```", section, re.S)


def test_quick_start_python_blocks_run_as_scripts():
    """A bare top-level `await` is a SyntaxError in a .py file — compile() says so (ast.parse does not)."""
    blocks = _quick_start_blocks()
    assert len(blocks) >= 5
    for i, block in enumerate(blocks, 1):
        try:
            compile(block, f"<README quick start {i}>", "exec")
        except SyntaxError as e:
            pytest.fail(f"Quick Start python block {i} does not run as a script: {e}")


def test_first_install_command_can_make_an_llm_call():
    first = re.search(r"```bash\n(.*?)```", README, re.S).group(1)
    assert "logosai[llm]" in first


def test_readme_says_where_the_key_goes_before_the_first_example():
    head = README.split("### 1.", 1)[0]
    assert "GOOGLE_API_KEY" in head


def test_readme_points_to_runnable_samples():
    assert "samples/" in README
    assert (ROOT / "samples" / "hello_agent.py").exists()


def test_readme_describes_pulse_as_opt_in():
    section = README.split("### Observability", 1)[1].split("\n### ", 1)[0]
    assert "LOGOS_PULSE_ENABLED" in section and "opt-in" in section.lower()
