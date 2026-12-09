# -*- coding: utf-8 -*-
"""v3.3.2 思考深度五档(default/off/low/medium/high)+ 跨后端方言兼容。

背景(2026-12-08/09 实测,用户 Strata 服务端 12 组对照 + 本机 Ollama 0.35.1
字段探测):思考开关的请求字段写法市面不统一——
  Ollama /api/chat   只认顶层 think 布尔;ctk/options/顶层 reasoning_effort
                     全部静默忽略;think:"high" 字符串接受但与 true 不可辨
  Strata(OpenAI 兼容) reasoning_effort ✓ / chat_template_kwargs ✓ /
                     顶层 enable_thinking 静默忽略(v1.8.0 云端默认发的正是
                     它,等于从没关过)
  严格 OpenAI 式      未知字段 400 拒收
设计:五档规范值;Ollama 折叠为布尔(off→false,三档→true,default→省略);
OpenAI 兼容路径走方言阶梯(effort→ctk→顶层et→不带),400/422 点名思考字段
才降级,成功档按端点缓存。旧三态兼容:"1"→high(=旧 think:true 同线)、
"0"→off;GUI/webui prefs bool→档位字符串迁移,两端同口径(gui_prefs.json 共用)。"""
import importlib.util
import io
import json
import os
import sys
import urllib.error

import pytest

_HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import appconfig
import ollama_agent as A

MSGS = [{"role": "user", "content": "hi"}]
LEVELS = ("default", "off", "low", "medium", "high")


@pytest.fixture(autouse=True)
def _clean_dialect_cache():
    """方言缓存/降级警告集是模块级状态:每测试清干净,防跨测试泄漏。"""
    A._THINK_DIALECT.clear()
    A._THINK_DEGRADED.clear()
    yield
    A._THINK_DIALECT.clear()
    A._THINK_DEGRADED.clear()


@pytest.fixture
def cfg_cache(monkeypatch):
    """钉死 appconfig 配置缓存(避免读真实 config.json——本机 2026-12-08 起
    cloud=enabled,不钉则引擎分发/账本门禁取决于跑测试的机器)。"""
    saved = appconfig._cache
    yield lambda cfg: setattr(appconfig, "_cache", dict(cfg))
    appconfig._cache = saved


class _FakeResp:
    def __init__(self, body=b'{"ok":1}'):
        self._b = body
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False
    def read(self):
        return self._b


def _http_err(code, msg):
    body = json.dumps({"error": {"message": msg}}).encode()
    return urllib.error.HTTPError("http://t/v1/chat/completions", code,
                                  "err", {}, io.BytesIO(body))


# ---------------- ① AGENT_THINK 五档解析(含旧三态兼容) ----------------

def test_parse_think_env_truth_table():
    cases = {"": "default", None: "default", "default": "default",
             "0": "off", "off": "off", "false": "off", "OFF": "off",
             "1": "high", "true": "high", "on": "high",      # 旧三态:"开"→high
             "low": "low", "medium": "medium", "high": "high",
             " Low ": "low", "garbage": "default"}            # 非法→default(同温度口径)
    for raw, want in cases.items():
        assert A._parse_think_env(raw) == want, raw


def test_legacy_one_maps_to_high_wire_equivalence():
    """旧 "1"(think:true 显式开)→ high:在 Ollama 路径折叠回 think:true,
    与旧版逐字节同线(基准脚本 AGENT_THINK=1/0 的历史语义不漂移)。"""
    assert A._parse_think_env("1") == "high"
    assert A._parse_think_env("0") == "off"


# ---------------- ② Ollama 路径:五档 → 顶层 think 布尔 ----------------

def _capture_ollama_payload(monkeypatch, level):
    """钉干净配置+假响应,捕获 call_chat 走 ollama 分支的请求体。"""
    saved = appconfig._cache
    appconfig._cache = {"local_backend": {"type": "ollama"}}
    try:
        monkeypatch.setattr(A, "THINK", level)
        seen = {}

        def fake_open(req, timeout=None):
            seen["body"] = json.loads(req.data.decode())
            return _FakeResp(b'{"message":{"role":"assistant","content":"ok"}}')
        monkeypatch.setattr(appconfig, "local_open", fake_open)
        A.call_chat("test:m", MSGS, ctx=1024, tools=[])
        return seen["body"]
    finally:
        appconfig._cache = saved


def test_ollama_payload_off_sends_think_false(monkeypatch):
    payload = _capture_ollama_payload(monkeypatch, "off")
    assert payload.get("think") is False
    assert "think" not in payload["options"]        # options 形态会被 ollama 静默丢弃


@pytest.mark.parametrize("level", ["low", "medium", "high"])
def test_ollama_payload_levels_collapse_to_think_true(monkeypatch, level):
    """实测 Ollama 只认顶层布尔:三个显式档位一律折叠 think:true(如实映射)。"""
    payload = _capture_ollama_payload(monkeypatch, level)
    assert payload.get("think") is True


def test_ollama_payload_default_omits_think(monkeypatch):
    payload = _capture_ollama_payload(monkeypatch, "default")
    assert "think" not in payload                    # 不带字段=跟随 ollama 出厂默认


# ---------------- ③ 方言阶梯:字段组形状与候选序 ----------------

def test_think_rungs_shapes():
    assert A._think_rungs("default") == [{}]
    off = A._think_rungs("off")
    assert len(off) == 4
    assert off[0] == {"reasoning_effort": "off"}
    assert off[1] == {"chat_template_kwargs": {"enable_thinking": False}}
    assert off[2] == {"enable_thinking": False}
    assert off[3] == {}
    for lv in ("low", "medium", "high"):
        rungs = A._think_rungs(lv)
        assert rungs[0] == {"reasoning_effort": lv}
        assert rungs[1] == {"chat_template_kwargs": {"enable_thinking": True}}
        assert rungs[2] == {"enable_thinking": True}
        assert rungs[3] == {}
    assert A._think_rungs("非法档位") == [{}]         # 非法值按 default


def test_think_candidates_cache_first_order():
    assert [i for i, _ in A._think_candidates("off", "u1")] == [0, 1, 2, 3]
    A._THINK_DIALECT["u1"] = 1
    assert [i for i, _ in A._think_candidates("off", "u1")] == [1, 0, 2, 3]
    A._THINK_DIALECT["u2"] = 99                       # 越界缓存值:忽略,按原序
    assert [i for i, _ in A._think_candidates("off", "u2")] == [0, 1, 2, 3]


# ---------------- ④ _think_send:降级/缓存/误伤防护 ----------------

def _recording_opener(fail_on_keys, fail_msg="Unrecognized request argument supplied: X",
                      code=400):
    """fail_on_keys 中任一字段出现在请求体 → 抛 400;否则成功。记录每次请求体。"""
    calls = []

    def opener(req, timeout=None):
        body = json.loads(req.data.decode())
        calls.append(body)
        if any(k in body for k in fail_on_keys):
            raise _http_err(code, fail_msg)
        return _FakeResp()
    return opener, calls


def test_think_send_walks_to_ctk_and_caches(monkeypatch):
    """服务端拒收 reasoning_effort(点名)→ 降 ctk 成功 → 缓存=1;
    同端点第二次请求直接命中 ctk(不再探 effort)。"""
    opener, calls = _recording_opener(["reasoning_effort"])
    A._think_send("http://t/v1/chat/completions", {"model": "m"}, {}, "off",
                  "http://t", opener, 5)
    assert "chat_template_kwargs" in calls[-1] and "reasoning_effort" not in calls[-1]
    assert A._THINK_DIALECT["http://t"] == 1
    n = len(calls)
    A._think_send("http://t/v1/chat/completions", {"model": "m"}, {}, "off",
                  "http://t", opener, 5)
    assert len(calls) == n + 1                        # 缓存命中:一次成功
    assert "chat_template_kwargs" in calls[-1]


def test_think_send_first_rung_success_no_walk():
    opener, calls = _recording_opener([])             # 全接受(effort 可用服务器)
    A._think_send("http://t/v1/chat/completions", {"model": "m"}, {}, "low",
                  "http://t", opener, 5)
    assert len(calls) == 1 and calls[0]["reasoning_effort"] == "low"
    assert A._THINK_DIALECT["http://t"] == 0


def test_think_send_unrelated_400_raises_immediately():
    """400 与思考字段无关(报错不点名)→ 原样抛,不空转阶梯。"""
    calls = []

    def opener(req, timeout=None):
        calls.append(json.loads(req.data.decode()))
        raise _http_err(400, "Invalid temperature: out of range")
    with pytest.raises(urllib.error.HTTPError):
        A._think_send("http://t/v1/chat/completions", {"model": "m"}, {}, "off",
                      "http://t", opener, 5)
    assert len(calls) == 1                           # 第一档就抛,没降级


def test_think_send_http_500_raises_immediately():
    def opener(req, timeout=None):
        raise _http_err(500, "server oops")
    with pytest.raises(urllib.error.HTTPError):
        A._think_send("http://t/v1/chat/completions", {"model": "m"}, {}, "off",
                      "http://t", opener, 5)


def test_think_send_all_rejected_degrades_to_bare_with_note(monkeypatch, capsys):
    """三种写法全被 400 拒 → 最后不带思考字段重试;成功则如实打一次日志
    (每端点只说一次,不刷屏)。"""
    def opener(req, timeout=None):
        body = json.loads(req.data.decode())
        if any(k in body for k in ("reasoning_effort", "chat_template_kwargs",
                                   "enable_thinking")):      # 任何思考字段都拒
            raise _http_err(400, "Unrecognized request argument supplied")
        return _FakeResp()
    A._think_send("http://t/v1/chat/completions", {"model": "m"}, {}, "off",
                  "http://t", opener, 5)
    out = capsys.readouterr().out
    assert "off 档" in out and "跟随服务端默认" in out
    assert A._THINK_DIALECT["http://t"] == 3
    capsys.readouterr()
    A._think_send("http://t/v1/chat/completions", {"model": "m"}, {}, "off",
                  "http://t", opener, 5)             # 缓存命中 rung3:无新警告
    assert capsys.readouterr().out == ""


def test_think_send_default_level_single_empty_rung():
    opener, calls = _recording_opener([])
    A._think_send("http://t/v1/chat/completions", {"model": "m"}, {}, "default",
                  "http://t", opener, 5)
    assert len(calls) == 1 and calls[0] == {"model": "m"}   # 不带任何思考字段


# ---------------- ⑤ _call_cloud:移除 v1.8.0 隐藏默认 + 档位下发 ----------------

CLOUD = {"base_url": "http://127.0.0.1:9/v1", "model": "remote-m", "api_key": "k"}


def _capture_cloud_body(monkeypatch, level):
    monkeypatch.setattr(A, "THINK", level)
    seen = {}

    def fake_urlopen(req, timeout=None):
        seen["body"] = json.loads(req.data.decode())
        seen["headers"] = dict(req.headers)
        return _FakeResp(json.dumps({"choices": [{"message": {
            "role": "assistant", "content": "ok"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1}}).encode())
    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    A._call_cloud(CLOUD, "remote-m", MSGS, [], False, None, None)
    return seen


def test_call_cloud_default_sends_no_thinking_fields(monkeypatch):
    """v3.3.2 行为变更钉:default 档不再发 v1.8.0 的无条件 enable_thinking:False
    (实测被 Strata 式服务器静默忽略=思考从未关成;严格 OpenAI 式还会 400)。"""
    seen = _capture_cloud_body(monkeypatch, "default")
    for k in ("enable_thinking", "reasoning_effort", "chat_template_kwargs"):
        assert k not in seen["body"]
    assert seen["headers"].get("Authorization") == "Bearer k"


def test_call_cloud_off_sends_effort_off(monkeypatch):
    seen = _capture_cloud_body(monkeypatch, "off")
    assert seen["body"].get("reasoning_effort") == "off"   # rung0(Strata 实测认)


# ---------------- ⑥ _call_openai_local:同走阶梯 ----------------

def test_call_openai_local_low_level_sends_effort(monkeypatch):
    saved = appconfig._cache
    appconfig._cache = {"local_backend": {"type": "openai",
                                          "base_url": "http://127.0.0.1:1234/v1",
                                          "api_key": ""}}
    try:
        monkeypatch.setattr(A, "THINK", "low")
        seen = {}

        def fake_urlopen(req, timeout=None):
            seen["body"] = json.loads(req.data.decode())
            return _FakeResp(json.dumps({"choices": [{"message": {
                "role": "assistant", "content": "ok"}}]}).encode())
        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        A._call_openai_local(appconfig.backend_openai(), "m", MSGS, [], False,
                             None, None)
        assert seen["body"].get("reasoning_effort") == "low"
    finally:
        appconfig._cache = saved


# ---------------- ⑦ GUI:prefs 迁移 + 五档菜单 + launch 透传 ----------------

def _load_gui():
    spec = importlib.util.spec_from_file_location(
        "agent_gui_think_probe", os.path.join(_HERE, "agent_gui.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_gui_prefs_migration_bool_to_levels(tmp_path, monkeypatch):
    G = _load_gui()
    pf = tmp_path / "gui_prefs.json"

    def load_with(content):
        if content is None:
            if pf.exists():
                pf.unlink()
        else:
            pf.write_text(json.dumps(content), encoding="utf-8")
        monkeypatch.setattr(G, "PREFS_FILE", str(pf))
        return G.AgentGUI.load_prefs(None)            # load_prefs 不引用 self

    assert load_with(None)["think"] == "default"      # 无文件 → default
    assert load_with({"think": True, "prefver": 2})["think"] == "high"
    assert load_with({"think": False, "prefver": 2})["think"] == "off"
    assert load_with({"think": None, "prefver": 2})["think"] == "default"
    assert load_with({"think": "low", "prefver": 2})["think"] == "low"
    assert load_with({"think": "medium", "prefver": 2})["think"] == "medium"
    assert load_with({"think": "垃圾", "prefver": 2})["think"] == "default"
    # 旧版隐藏默认迁移优先:无 prefver 标记的 think=True 不是用户显式选择
    assert load_with({"think": True})["think"] == "default"


def test_gui_think_states_five_levels():
    G = _load_gui()
    states = G.AgentGUI._think_states(None)           # 不引用 self
    assert sorted(states.values()) == sorted(LEVELS)
    assert len(states) == 5                           # 显示值互不重复(中文语境)


def test_gui_launch_env_and_menu_wiring():
    """源钉:launch 恒透传档位值;循环按钮已换成五档菜单;旧 _cycle_think 不复活。"""
    src = open(os.path.join(_HERE, "agent_gui.py"), encoding="utf-8").read()
    assert 'env["AGENT_THINK"] = str(_tv)' in src
    assert '_tv in ("default", "off", "low", "medium", "high")' in src
    assert "def _think_menu(self):" in src
    assert "def _pick_think(self, label):" in src
    assert "_cycle_think" not in src                  # 三态循环已废
    assert '"低": "Low", "中": "Medium", "高": "High"' in src   # i18n 档位名


# ---------------- ⑧ webui:同口径迁移 + 前端五档 ----------------

def _load_webui_server():
    spec = importlib.util.spec_from_file_location(
        "webui_server_probe", os.path.join(_HERE, "webui", "server.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_webui_prefs_load_same_migration(tmp_path, monkeypatch):
    S = _load_webui_server()
    pf = tmp_path / "gui_prefs.json"

    def load_with(content):
        pf.write_text(json.dumps(content), encoding="utf-8")
        monkeypatch.setattr(S, "PREFS_FILE", str(pf))
        return S._prefs_load()

    assert load_with({"think": True, "prefver": 2})["think"] == "high"
    assert load_with({"think": False, "prefver": 2})["think"] == "off"
    assert load_with({"think": "low", "prefver": 2})["think"] == "low"
    assert load_with({"think": True})["think"] == "default"     # 隐藏默认迁移优先
    assert load_with({"think": None, "prefver": 2})["think"] == "default"


def test_webui_frontend_five_levels():
    src = open(os.path.join(_HERE, "webui", "static", "index.html"),
              encoding="utf-8").read()
    for v in ('value="default"', 'value="off"', 'value="low"',
              'value="medium"', 'value="high"'):
        assert v in src
    assert "THINK_ORDER" in src and "function normThink" in src
    assert 'thinkState = "default"' in src            # 初始值=档位字符串
    assert "think_on" not in src                      # 旧三态词条不复活
    assert 'value === "1"' not in src