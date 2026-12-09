# -*- coding: utf-8 -*-
"""v1.7.0 采样语义测试:温度 未设置=请求不带字段(ollama 默认),显式设置(含 0)=
显式下发。v3.3.2:思考从三态升级五档(default/off/low/medium/high),本文件
同步换值;载荷断言口径不变(直接对 /api/chat 载荷构造断言,不发真实网络请求,
urlopen 被替换,载荷从捕获的请求体解析)。
"""
import importlib.util
import io
import json
import os
import sys
import urllib.error

import pytest

_spec = importlib.util.spec_from_file_location(
    "ollama_agent", os.path.join(os.path.dirname(__file__), "..", "ollama_agent.py"))
sys.argv = ["test"]


@pytest.fixture(scope="module")
def oa():
    mod = importlib.util.module_from_spec(_spec)
    try:
        _spec.loader.exec_module(mod)
    except SystemExit:
        pass
    return mod


@pytest.fixture(autouse=True)
def _clean_engine_cfg(oa, monkeypatch):
    """v3.3.2:引擎门禁钉死干净本地 ollama 配置。call_chat 按 cloud_provider/
    backend_openai 分发引擎——本机 config.json 2026-12-08 起 cloud=enabled,
    不钉则本文件全部载荷测试走云端分支,结果取决于跑测试的机器(issue#7
    no_proxy 事故同款机器态依赖;全量跑时曾被其他文件的缓存残留偶然掩盖,
    单跑即翻车——实锤过)。"""
    import appconfig as _ac
    monkeypatch.setattr(_ac, "_cache", {"local_backend": {"type": "ollama"}})


class FakeResp:
    """非流式 /api/chat 假响应。"""
    def __init__(self, body): self._b = body
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def read(self): return self._b


class FakeStreamResp:
    """流式假响应:可迭代的 NDJSON 行(思考+正文)。"""
    def __init__(self, lines): self._lines = lines
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def __iter__(self): return iter(self._lines)


def _capture_urlopen(captured, resp=None):
    """替换 urlopen:记录请求体,返回固定响应。"""
    def fake(req, timeout=10):
        captured.append(json.loads(req.data))
        return resp
    return fake


# ---- 环境变量解析:三态入口 ----

def test_parse_temp_env_three_states(oa):
    assert oa._parse_temp_env(None) is None          # 未设置 → None
    assert oa._parse_temp_env("") is None            # 空串 → None
    assert oa._parse_temp_env("  ") is None
    assert oa._parse_temp_env("0") == 0.0            # 显式 0 = 用户选择,不是未设置
    assert oa._parse_temp_env("0.7") == 0.7
    assert oa._parse_temp_env("abc") is None         # 非法按未设置处理(不崩)


def test_parse_think_env_levels(oa):
    """v3.3.2 五档:未设置/空 → default(跟随引擎默认);旧三态兼容 "1"→high
    (=旧 think:true 同线语义)、"0"→off。完整真值表在 test_think_levels.py。"""
    assert oa._parse_think_env(None) == "default"
    assert oa._parse_think_env("") == "default"
    assert oa._parse_think_env("1") == "high"
    assert oa._parse_think_env("0") == "off"
    assert oa._parse_think_env("low") == "low"
    assert oa._parse_think_env("medium") == "medium"
    assert oa._parse_think_env("high") == "high"


# ---- 载荷构造:未设置 = 完全不带字段 ----

def test_unset_omits_temperature_and_think(oa, monkeypatch):
    """用户未设置 → options 无 temperature 字段、顶层无 think 字段(ollama 默认)。"""
    captured = []
    monkeypatch.setattr(oa.urllib.request, "urlopen",
                        _capture_urlopen(captured, FakeResp(
                            b'{"message":{"role":"assistant","content":"ok"}}')))
    monkeypatch.setattr(oa, "TEMP", None)
    monkeypatch.setattr(oa, "THINK", "default")
    oa.call_chat("m", [{"role": "user", "content": "hi"}], ctx=1024, tools=[])
    p = captured[0]
    assert "temperature" not in p["options"]
    assert "think" not in p
    assert p["options"]["num_ctx"] == 1024           # 其余 options 不受影响


def test_explicit_temp_zero_is_sent(oa, monkeypatch):
    """显式 0 是用户选择:必须显式下发 temperature=0,不得当作未设置。"""
    captured = []
    monkeypatch.setattr(oa.urllib.request, "urlopen",
                        _capture_urlopen(captured, FakeResp(
                            b'{"message":{"role":"assistant","content":"ok"}}')))
    monkeypatch.setattr(oa, "TEMP", 0.0)
    monkeypatch.setattr(oa, "THINK", "default")
    oa.call_chat("m", [{"role": "user", "content": "hi"}], ctx=1024, tools=[])
    p = captured[0]
    assert p["options"]["temperature"] == 0.0
    assert "think" not in p


def test_explicit_temp_value_is_sent(oa, monkeypatch):
    captured = []
    monkeypatch.setattr(oa.urllib.request, "urlopen",
                        _capture_urlopen(captured, FakeResp(
                            b'{"message":{"role":"assistant","content":"ok"}}')))
    monkeypatch.setattr(oa, "TEMP", 0.7)
    monkeypatch.setattr(oa, "THINK", "default")
    oa.call_chat("m", [{"role": "user", "content": "hi"}], ctx=1024, tools=[])
    assert captured[0]["options"]["temperature"] == 0.7


# ---- 载荷构造:思考档位 → 顶层 think 字段(v3.3.2 实测:ollama 只认顶层布尔) ----

def test_explicit_think_on_level_is_top_level(oa, monkeypatch):
    """显式档位(low/medium/high 任一)→ 顶层 think=true;放 options 会被 ollama
    静默丢弃(2026-09-02 实锤),档位本身 ollama 不分级(2026-12-09 实测)。"""
    captured = []
    monkeypatch.setattr(oa.urllib.request, "urlopen",
                        _capture_urlopen(captured, FakeResp(
                            b'{"message":{"role":"assistant","content":"ok"}}')))
    monkeypatch.setattr(oa, "TEMP", None)
    monkeypatch.setattr(oa, "THINK", "high")
    oa.call_chat("m", [{"role": "user", "content": "hi"}], ctx=1024, tools=[])
    p = captured[0]
    assert p["think"] is True
    assert "think" not in p["options"]               # 顶层字段,放 options 会被 ollama 丢弃


def test_explicit_think_off_is_top_level_false(oa, monkeypatch):
    captured = []
    monkeypatch.setattr(oa.urllib.request, "urlopen",
                        _capture_urlopen(captured, FakeResp(
                            b'{"message":{"role":"assistant","content":"ok"}}')))
    monkeypatch.setattr(oa, "TEMP", None)
    monkeypatch.setattr(oa, "THINK", "off")
    oa.call_chat("m", [{"role": "user", "content": "hi"}], ctx=1024, tools=[])
    p = captured[0]
    assert p["think"] is False
    assert "think" not in p["options"]


def test_non_thinking_model_400_retry_drops_think(oa, monkeypatch):
    """非 thinking 模型拒收 think 字段(400)→ 去参重试一次;重试载荷无 think。"""
    captured = []
    calls = {"n": 0}

    def flaky(req, timeout=10):
        calls["n"] += 1
        if calls["n"] == 1:
            raise urllib.error.HTTPError("http://x", 400, "bad", {}, io.BytesIO(b""))
        captured.append(json.loads(req.data))
        return FakeResp(b'{"message":{"role":"assistant","content":"ok"}}')

    monkeypatch.setattr(oa.urllib.request, "urlopen", flaky)
    monkeypatch.setattr(oa, "TEMP", None)
    monkeypatch.setattr(oa, "THINK", "off")
    r = oa.call_chat("m", [{"role": "user", "content": "hi"}], ctx=1024, tools=[])
    assert calls["n"] == 2
    assert "think" not in captured[0]
    assert r["message"]["content"] == "ok"


def test_think_unset_400_does_not_retry(oa, monkeypatch):
    """default 档(载荷无 think)400 不应触发去参重试(重试无意义)。"""
    calls = {"n": 0}

    def boom(req, timeout=10):
        calls["n"] += 1
        raise urllib.error.HTTPError("http://x", 400, "bad", {}, io.BytesIO(b""))

    monkeypatch.setattr(oa.urllib.request, "urlopen", boom)
    monkeypatch.setattr(oa, "TEMP", None)
    monkeypatch.setattr(oa, "THINK", "default")
    with pytest.raises(urllib.error.HTTPError):
        oa.call_chat("m", [{"role": "user", "content": "hi"}], ctx=1024, tools=[])
    assert calls["n"] == 1


# ---- 思考非空、正文为空:如实上报,按正常空响应路径处理 ----

def test_stream_thinking_only_response_carries_thinking(oa, monkeypatch):
    """thinking 模型裸请求(default 档)下思考烧光预算 → 流式返回携带 thinking、
    content 为空;主循环据此计空轮进防护梯,不崩、不死循环。"""
    lines = [
        json.dumps({"message": {"role": "assistant", "thinking": "让我想想…"},
                    "done": False}),
        json.dumps({"message": {"role": "assistant", "content": ""},
                    "done_reason": "length", "done": True,
                    "prompt_eval_count": 10, "eval_count": 500}),
    ]
    captured = []
    monkeypatch.setattr(oa.urllib.request, "urlopen",
                        _capture_urlopen(captured, FakeStreamResp(lines)))
    monkeypatch.setattr(oa, "TEMP", None)
    monkeypatch.setattr(oa, "THINK", "default")
    toks, thinks = [], []
    r = oa.call_chat("m", [{"role": "user", "content": "hi"}], ctx=1024, tools=[],
                     stream=True, on_token=toks.append, on_think=thinks.append)
    assert thinks == ["让我想想…"]                    # 思考流实时回调不丢
    assert r["message"]["content"] == ""
    assert r["message"]["thinking"] == "让我想想…"    # 思考随返回结构上交,可记录
    assert oa._semantically_empty(r["message"]["content"])   # 计空轮,防护梯接管