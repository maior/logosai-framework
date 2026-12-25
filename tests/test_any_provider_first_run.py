"""A newcomer with any one key, or no key at all.

Measured 2026-12-25 on a clean `pip install "logosai[llm]"` of 0.18.0:
- `LOGOSAI_LLM_PROVIDER=openai` was ignored by `quick_llm` and `@agent`, and everywhere else the
  Gemini model name was sent to OpenAI;
- every Anthropic call failed: anthropic 2.x has no `temperature` argument;
- the config JSON files were not in the wheel;
- nothing in the package could be tried without a key.
"""
import inspect
import json
import os
import re
import subprocess
import sys
import types
from pathlib import Path

import pytest

from logosai import simple_agent as sa
from logosai.config import llm_defaults as d
from logosai.utils import llm_client as lc

ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text(encoding="utf-8")
HANGUL = re.compile(r"[가-힣]")
KEYS = {"google": "GOOGLE_API_KEY", "openai": "OPENAI_API_KEY", "anthropic": "ANTHROPIC_API_KEY"}


@pytest.fixture
def fresh(monkeypatch, tmp_path):
    """A machine with no config file and no keys. Call it with env vars to set."""
    monkeypatch.setenv("HOME", str(tmp_path))
    for k in list(os.environ):
        if k.startswith("LOGOSAI_LLM_") or k in KEYS.values():
            monkeypatch.delenv(k)

    def go(config=None, **env):
        if config is not None:
            (tmp_path / ".logosai").mkdir(exist_ok=True)
            (tmp_path / ".logosai/config.json").write_text(json.dumps({"llm": config}))
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        d.reload_config()
    go()
    yield go
    monkeypatch.undo()
    d.reload_config()


# ── which provider ────────────────────────────────────────────────────
def test_nothing_set_is_still_google(fresh):
    assert (d.get_default_provider(), d.get_default_model()) == ("google", "gemini-2.5-flash-lite")


@pytest.mark.parametrize("provider", KEYS)
def test_the_one_key_you_have_picks_the_provider(fresh, provider):
    fresh(**{KEYS[provider]: "k"})
    c = lc.LLMClient()
    assert (c.provider, c.api_key) == (provider, "k")
    assert c.model == d.PROVIDER_MODELS[provider]


def test_google_stays_first_when_several_keys_are_set(fresh):
    fresh(OPENAI_API_KEY="k", GOOGLE_API_KEY="k", ANTHROPIC_API_KEY="k")
    assert d.get_default_provider() == "google"


def test_a_configured_provider_beats_the_key_you_have(fresh):
    fresh(config={"provider": "google"}, OPENAI_API_KEY="k")
    assert d.get_default_provider() == "google"
    fresh(LOGOSAI_LLM_PROVIDER="anthropic")
    assert d.get_default_provider() == "anthropic"


def test_a_key_set_after_the_first_read_counts(fresh):
    assert d.get_default_provider() == "google"
    os.environ["OPENAI_API_KEY"] = "k"          # e.g. load_dotenv() after import; `fresh` restores the environment
    try:
        assert d.get_default_provider() == "openai"
    finally:
        del os.environ["OPENAI_API_KEY"]


# ── which model: never another provider's ─────────────────────────────
@pytest.mark.parametrize("provider", ["openai", "anthropic", "ollama"])
def test_switching_provider_switches_the_model(fresh, provider):
    fresh(LOGOSAI_LLM_PROVIDER=provider, OPENAI_API_KEY="k", ANTHROPIC_API_KEY="k")
    assert lc.LLMClient().model == d.PROVIDER_MODELS[provider]
    assert "gemini" not in lc.LLMClient().model
    fresh(LOGOSAI_LLM_MODEL="mine")
    assert lc.LLMClient().model == "mine"
    assert lc.LLMClient(provider="google", api_key="k").model == d.PROVIDER_MODELS["google"]


def test_the_model_in_the_config_file_belongs_to_the_provider_in_that_file(fresh):
    fresh(config={"provider": "google", "model": "gemini-x"}, OPENAI_API_KEY="k", GOOGLE_API_KEY="k")
    assert lc.LLMClient().model == "gemini-x"
    assert lc.LLMClient(provider="openai").model == d.PROVIDER_MODELS["openai"]
    fresh(LOGOSAI_LLM_PROVIDER="openai")
    assert lc.LLMClient().model == d.PROVIDER_MODELS["openai"]


def test_your_own_server_keeps_the_configured_model(fresh):
    fresh(config={"provider": "openai", "model": "qwen3", "base_url": "http://x/v1"})
    assert lc.LLMClient().model == "qwen3" == lc.LLMClient(provider="openai").model


def test_a_provider_without_a_default_asks_for_a_model(fresh):
    fresh(LOGOSAI_LLM_PROVIDER="groq", GROQ_API_KEY="k")
    with pytest.raises(ValueError, match="LOGOSAI_LLM_MODEL") as e:
        lc.LLMClient()
    assert "groq" in str(e.value)
    assert lc.LLMClient(model="llama-x").model == "llama-x"


# ── every short way in follows the setting ────────────────────────────
def test_short_forms_do_not_pin_a_provider():
    for f in (lc.quick_llm, lc.create_llm_client, sa.agent, sa.create_simple_agent):
        assert inspect.signature(f).parameters["provider"].default is None, f.__name__


def test_agents_follow_the_provider(fresh):
    fresh(LOGOSAI_LLM_PROVIDER="openai", OPENAI_API_KEY="k")

    @sa.agent(name="A")
    async def one(query, context=None, llm=None): ...

    class Two(sa.SimpleAgent):
        agent_name = "B"

    class Claude(sa.SimpleAgent):
        agent_name = "C"
        llm_provider = "anthropic"

    for a in (one(), Two(), sa.create_simple_agent("D", one)):
        assert (a._llm_provider, a._llm_model) == ("openai", d.PROVIDER_MODELS["openai"])
    assert Claude()._llm_model == d.PROVIDER_MODELS["anthropic"]


@pytest.mark.asyncio
async def test_quick_llm_follows_the_provider(fresh, monkeypatch):
    fresh(LOGOSAI_LLM_PROVIDER="openai", OPENAI_API_KEY="k")
    used = []

    async def invoke(self, message, **kw):
        used.append((self.provider, self.model))
        return types.SimpleNamespace(content="ok")
    monkeypatch.setattr(lc.LLMClient, "invoke", invoke)
    assert await lc.quick_llm("hi") == "ok"
    assert used == [("openai", d.PROVIDER_MODELS["openai"])]


# ── anthropic 2.x has no `temperature` ────────────────────────────────
class _Stream:
    async def __aenter__(self):
        async def texts():
            yield "ok"
        self.text_stream = texts()
        return self

    async def __aexit__(self, *a):
        return False


class _Messages2x:
    """The two calls with 2.x's shape: an unknown keyword is a TypeError before any request."""
    def __init__(self):
        self.sent = []

    async def create(self, *, model, messages, max_tokens, system=None, tools=None):
        self.sent.append(max_tokens)
        block = types.SimpleNamespace
        return block(content=[block(type="thinking", thinking=""), block(type="text", text="ok")],
                     usage=block(input_tokens=1, output_tokens=1))

    def stream(self, *, model, messages, max_tokens, system=None):
        self.sent.append(max_tokens)
        return _Stream()


@pytest.mark.asyncio
async def test_every_anthropic_path_works_without_temperature(monkeypatch):
    monkeypatch.setattr(lc, "_PARAM_QUIRKS", {})

    async def text(c):
        return (await c.invoke("hi")).content

    async def tools(c):
        return (await c.invoke_with_tools([lc.LLMMessage(role="user", content="hi")],
                                          [{"name": "t", "description": "", "parameters": {}}])).content

    async def stream(c):
        return "".join([x async for x in c.invoke_stream("hi")])

    for call in (text, tools, stream):
        lc._PARAM_QUIRKS.clear()
        c = lc.LLMClient(provider="anthropic", model="claude-x", api_key="k")
        c._client, c._initialized = types.SimpleNamespace(messages=_Messages2x()), True
        assert await call(c) == "ok", call.__name__
        assert len(c._client.messages.sent) == 1, call.__name__


@pytest.mark.asyncio
async def test_any_other_type_error_is_not_swallowed(monkeypatch):
    monkeypatch.setattr(lc, "_PARAM_QUIRKS", {})
    c = lc.LLMClient(provider="anthropic", model="claude-x", api_key="k")
    assert not c._learn_quirk(TypeError("create() got an unexpected keyword argument 'system'"))
    assert not c._learn_quirk(TypeError("'NoneType' object is not callable"))
    assert c._learn_quirk(TypeError("create() got an unexpected keyword argument 'temperature'"))


def test_a_model_that_thinks_gets_room_for_the_answer(fresh):
    fresh(ANTHROPIC_API_KEY="k")
    assert lc.LLMClient().max_tokens >= 8000
    assert lc.LLMClient(max_tokens=50).max_tokens == 50


# ── what the terminal says ────────────────────────────────────────────
def test_the_llm_client_logs_in_english_and_never_part_of_a_key():
    src = Path(lc.__file__).read_text(encoding="utf-8").splitlines()
    logs = [x for x in src if re.search(r"logger\.\w+\(", x)]
    assert len(logs) > 20
    assert [x for x in logs if HANGUL.search(x)] == []
    assert [x for x in logs if "api_key[" in x] == []


def _cli(tmp_path, *args, **env):
    base = {k: v for k, v in os.environ.items() if k not in KEYS.values() and not k.startswith("LOGOSAI_")}
    return subprocess.run([sys.executable, "-m", "logosai.cli.main", *args], capture_output=True, text=True, timeout=60,
                          cwd=ROOT, env={**base, "HOME": str(tmp_path), "PYTHONPATH": str(ROOT), **env})


def test_status_names_the_version_and_the_model_in_use(tmp_path):
    import logosai
    out = _cli(tmp_path, "status", OPENAI_API_KEY="sk-secret1234").stdout
    assert logosai.__version__ in out
    assert f"openai/{d.PROVIDER_MODELS['openai']}" in out
    assert "1234" not in out


def test_init_keeps_the_provider_of_the_key_you_have(tmp_path):
    out = _cli(tmp_path, "init", OPENAI_API_KEY="k")
    assert out.returncode == 0, out.stderr
    llm = json.loads((tmp_path / ".logosai/config.json").read_text())["llm"]
    assert (llm["provider"], llm["model"]) == ("openai", d.PROVIDER_MODELS["openai"])


# ── the demo ──────────────────────────────────────────────────────────
def test_demo_runs_without_a_key_and_says_what_is_scripted(tmp_path):
    r = _cli(tmp_path, "demo")
    assert r.returncode == 0, r.stderr[-1500:]
    assert r.stderr.strip() == ""                       # nothing but the demo on a newcomer's screen
    out = r.stdout
    assert not HANGUL.search(out) and "scripted" in out
    for name in ("finance", "market", "collateral", "report"):
        assert name in out
    assert "http://127.0.0.1:" in out
    assert "78.0%" in out                               # computed by an agent, carried by the report
    assert re.search(r"refused.*0 agents called", out, re.S)


@pytest.mark.asyncio
async def test_demo_agents_really_talk_over_a2a_and_start_together():
    from logosai import demo
    seen = await demo.run(say=lambda *a: None)
    assert [c["agent"] for c in seen["calls"]][-1] == "report"
    first = [c for c in seen["calls"] if c["agent"] != "report"]
    assert len(first) == 3
    assert max(c["start"] for c in first) < min(c["end"] for c in first)      # overlapping, not one by one
    assert sorted(seen["calls"][-1]["received"]) == ["collateral", "finance", "market"]
    assert seen["result"].success and seen["refused_calls"] == 0


def test_demo_live_without_a_key_says_how(tmp_path):
    r = _cli(tmp_path, "demo", "--live")
    assert r.returncode != 0
    assert "GOOGLE_API_KEY" in r.stdout + r.stderr and "Traceback" not in r.stderr


# ── what ships, and what the README says ──────────────────────────────
def test_config_files_ship():
    import tomllib
    p = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    pkg = ROOT / "logosai"
    shipped = {f for g in p["tool"]["setuptools"]["package-data"]["logosai"] for f in pkg.glob(g)}
    needed = set((pkg / "config").glob("*.json"))
    assert len(needed) > 5 and needed <= shipped


def test_readme_first_steps():
    start = README[:README.index("## Architecture")]
    assert "logosai demo" in start and "OPENAI_API_KEY" in start and "ANTHROPIC_API_KEY" in start
    assert "query=3+5" not in README                   # `+` in a URL is a space
    assert 'print(result.content["answer"])' not in README     # KeyError when the key is missing
