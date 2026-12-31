# -*- coding: utf-8 -*-
"""v3.4.1 本地模型适配 Harness 升级回归测试。

覆盖:
1. edit_file 四级容错匹配引擎(精确原样保字面转义 / CRLF 归一 / 行尾空白与缩进容错+自动重排 /
   高置信唯一块模糊匹配 / 歧义拒绝 / 最近似行号片段诊断)
2. 工具参数键别名归一(_PARAM_ALIASES: file_path→path, old_string→old, cmd→command 等)
3. try_parse_tool_calls 升级(多块 <tool_call> 全提取 / XML <function=><parameter=> /
   围栏内坏 JSON 自动修复 / 非法工具名防误伤)
4. OpenAI 兼容路径坏 JSON 归一化修复 + agent_loop 对 {"_raw":...} 的安全拦截回放
5. KV-cache 工具顺序确定性 + cached_tokens 遥测 + search_files C 档回捞增强
6. WebUI 回环直连代理隔离(appconfig.local_open) + 出厂 prefill 1319 零增长钉
"""
import io
import json
import os
import sys

import pytest

_HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import appconfig
import ollama_agent as A


# ==================== 1. edit_file 四级容错引擎 ====================

def test_edit_exact_preserves_literal_escapes(tmp_path):
    """回归:旧版无条件 .replace('\\n','\n') 会误伤源码里的字面 \\n / \\t。"""
    p = tmp_path / "demo.py"
    p.write_text('def greet():\n    print("hello\\nworld\\t!")\n', encoding="utf-8")
    out = A.run_tool("edit_file", {
        "path": "demo.py",
        "old": 'print("hello\\nworld\\t!")',
        "new": 'print("hi\\nworld\\t!")',
    }, str(tmp_path))
    assert out.startswith("[edited demo.py")
    assert 'print("hi\\nworld\\t!")' in p.read_text(encoding="utf-8")


def test_edit_crlf_preserved(tmp_path):
    p = tmp_path / "win.txt"
    p.write_bytes(b"line1\r\nline2\r\nline3\r\n")
    out = A.run_tool("edit_file", {"path": "win.txt", "old": "line1\nline2", "new": "LINE1\nLINE2"}, str(tmp_path))
    assert out.startswith("[edited win.txt")
    assert p.read_bytes() == b"LINE1\r\nLINE2\r\nline3\r\n"


def test_edit_trailing_whitespace_tolerance(tmp_path):
    p = tmp_path / "ws.py"
    p.write_text("def f():   \n    return 1  \n", encoding="utf-8")
    out = A.run_tool("edit_file", {"path": "ws.py", "old": "def f():\n    return 1", "new": "def f():\n    return 2"}, str(tmp_path))
    assert "行尾空白容错" in out
    assert "return 2" in p.read_text(encoding="utf-8")


def test_edit_indentation_tolerance_reindents_new(tmp_path):
    p = tmp_path / "ind.py"
    p.write_text(
        "class Box:\n"
        "    def calc(self, x):\n"
        "        y = x + 1\n"
        "        return y\n",
        encoding="utf-8",
    )
    # 小模型漏掉外层 4 空格缩进
    out = A.run_tool("edit_file", {
        "path": "ind.py",
        "old": "def calc(self, x):\n    y = x + 1\n    return y",
        "new": "def calc(self, x):\n    y = x * 2\n    return y",
    }, str(tmp_path))
    assert "缩进容错" in out
    txt = p.read_text(encoding="utf-8")
    assert "    def calc(self, x):\n        y = x * 2\n        return y" in txt


def test_edit_indentation_ambiguity_rejected_safely(tmp_path):
    p2 = tmp_path / "dup2.py"
    p2.write_text(
        "class A:\n    def run(self):\n        val = compute(1)\n        return val\n"
        "class B:\n    def run(self):\n        val = compute(1)\n        return val\n",
        encoding="utf-8",
    )
    # 缩进漂移且命中两处歧义块:绝不能盲改第一处
    out2 = A.run_tool("edit_file", {
        "path": "dup2.py",
        "old": "def run(self):\n    val = compute(1)\n    return val",
        "new": "def run(self):\n    val = compute(2)\n    return val",
    }, str(tmp_path))
    assert out2.startswith("[edit failed") and "歧义" in out2


def test_edit_fuzzy_high_confidence_block(tmp_path):
    p = tmp_path / "fuz.py"
    p.write_text(
        "def process_records(items):\n"
        "    total_count = 0\n"
        "    for record in items:\n"
        "        total_count += record['value']\n"
        "    return total_count\n",
        encoding="utf-8",
    )
    # 小模型把单引号/少量字符记偏,但整体块高置信唯一匹配(>=0.85)
    out = A.run_tool("edit_file", {
        "path": "fuz.py",
        "old": "    total_count = 0\n    for record in items:\n        total_count += record[\"value\"]",
        "new": "    total_count = 0\n    for record in items:\n        total_count += int(record['value'])",
    }, str(tmp_path))
    assert "模糊容错" in out
    assert "int(record['value'])" in p.read_text(encoding="utf-8")


def test_edit_failure_reports_closest_line_numbers(tmp_path):
    p = tmp_path / "big.py"
    lines = [f"# filler line {i}" for i in range(1, 50)]
    lines.append("def compute_target_metric(alpha, beta):")
    lines.append("    return alpha * beta + 42")
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    out = A.run_tool("edit_file", {
        "path": "big.py",
        "old": "def compute_target_metric(gamma, delta):\n    return gamma - delta - 999999",
        "new": "pass",
    }, str(tmp_path))
    assert out.startswith("[edit failed")
    assert "L50" in out and "compute_target_metric" in out


# ==================== 2. 工具参数键别名归一 ====================

def test_param_aliases_normalize_and_preserve_canonical(tmp_path):
    assert A._normalize_param_keys("create_file", {"file_path": "a.txt", "text": "hello"}) == {
        "path": "a.txt", "content": "hello"}
    # 规范键已存在时不被别名覆盖
    assert A._normalize_param_keys("create_file", {"path": "real.txt", "file_path": "other.txt", "content": "ok"})["path"] == "real.txt"
    assert A._normalize_param_keys("edit_file", {"filepath": "x.py", "old_string": "a", "new_string": "b"}) == {
        "path": "x.py", "old": "a", "new": "b"}
    assert A._normalize_param_keys("run_bash", {"cmd": "echo 1"}) == {"command": "echo 1"}
    # 端到端通过 run_tool
    r = A.run_tool("create_file", {"file_path": "alias_ok.txt", "text": "body"}, str(tmp_path))
    assert r.startswith("[created alias_ok.txt")
    assert (tmp_path / "alias_ok.txt").read_text(encoding="utf-8") == "body"


# ==================== 3. try_parse_tool_calls 升级 ====================

def test_try_parse_multi_tool_call_blocks():
    raw = (
        '<tool_call>\n{"name": "create_file", "arguments": {"path": "a.txt", "content": "1"}}\n</tool_call>\n'
        '<tool_call>\n{"name": "create_file", "arguments": {"path": "b.txt", "content": "2"}}\n</tool_call>'
    )
    res = A.try_parse_tool_calls(raw)
    assert res == [
        ("create_file", {"path": "a.txt", "content": "1"}),
        ("create_file", {"path": "b.txt", "content": "2"}),
    ]


def test_try_parse_xml_function_calls_and_safety():
    raw = (
        "<tool_call>\n"
        "<function=create_file>\n"
        "<parameter=path>hello.py</parameter>\n"
        "<parameter=content>\nprint('ok')\n</parameter>\n"
        "</function>\n"
        "</tool_call>"
    )
    res = A.try_parse_tool_calls(raw)
    assert res == [("create_file", {"path": "hello.py", "content": "print('ok')"})]
    # 未知函数名不被误判为工具调用
    assert A.try_parse_tool_calls("<function=unknown_html_tag><parameter=x>1</parameter></function>") is None


def test_try_parse_repairs_broken_json_in_fence():
    raw = "```json\n{'name': 'read_file', 'arguments': {'path': 'a.py',},}\n```"
    res = A.try_parse_tool_calls(raw)
    assert res == [("read_file", {"path": "a.py"})]


# ==================== 4. OpenAI 坏 JSON 修复与 _raw 拦截回放 ====================

def test_openai_normalize_repairs_trailing_comma_and_keeps_raw_on_garbage():
    om = A._openai_normalize_message({
        "role": "assistant", "content": "",
        "tool_calls": [
            {"id": "c1", "function": {"name": "read_file", "arguments": '{"path": "a.py",}'}},
            {"id": "c2", "function": {"name": "t", "arguments": "{彻底坏掉"}},
        ],
    })
    assert om["tool_calls"][0]["function"]["arguments"] == {"path": "a.py"}
    assert om["tool_calls"][1]["function"]["arguments"] == {"_raw": "{彻底坏掉"}
    assert A._openai_tc_args_from_str('{"path": "b.py",}') == {"path": "b.py"}
    assert A._openai_tc_args_from_str("{彻底坏掉") == {"_raw": "{彻底坏掉"}


def test_agent_loop_rejects_raw_bad_json_cleanly(tmp_path, monkeypatch):
    """stub 整链回放:OpenAI 路径传来 {"_raw": ...} 时拒绝执行并回喂修正提示,模型第二轮修复后完成。"""
    monkeypatch.setattr(A, "_TASK_WORKDIR", str(tmp_path))
    monkeypatch.setattr(appconfig, "_cache", dict(appconfig.DEFAULTS))
    calls = {"n": 0}

    def fake_chat(model, messages, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"message": {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c1", "type": "function",
                 "function": {"name": "create_file", "arguments": {"_raw": "{bad json"}}}
            ]}}
        if calls["n"] == 2:
            # 确认上一轮收到了参数解析失败提示而非缺参 KeyError
            assert any("参数解析失败" in str(m.get("content", "")) for m in messages if m.get("role") == "tool")
            return {"message": {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c2", "type": "function",
                 "function": {"name": "create_file", "arguments": {"path": "fixed.txt", "content": "ok"}}}
            ]}}
        return {"message": {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c3", "type": "function",
             "function": {"name": "finish", "arguments": {"summary": "created fixed.txt"}}}
        ]}}

    monkeypatch.setattr(A, "call_chat", fake_chat)
    monkeypatch.setattr(A, "mcp_manifest", lambda *a, **k: {})
    msgs = [{"role": "system", "content": A.SYSTEM},
            {"role": "user", "content": "创建文件 fixed.txt 写入 ok"}]
    A.agent_loop("qwen3.5:9b", msgs, str(tmp_path), "sess_raw_test")
    assert (tmp_path / "fixed.txt").read_text(encoding="utf-8") == "ok"


# ==================== 5. KV 顺序确定性 + cached_tokens + search_files ====================

def test_tools_for_categories_deterministic_order():
    A._disabled_tools.clear()
    t1 = A.tools_for_categories({"网络", "代码", "文件"}, active=[])
    t2 = A.tools_for_categories({"文件", "网络", "代码"}, active=[])
    names1 = [t["function"]["name"] for t in t1]
    names2 = [t["function"]["name"] for t in t2]
    assert names1 == names2
    # 严格按声明序单调递增
    idxs = [A._CANONICAL_TOOL_ORDER[n] for n in names1 if n in A._CANONICAL_TOOL_ORDER]
    assert idxs == sorted(idxs)


def test_openai_local_captures_cached_tokens(monkeypatch):
    saved = appconfig._cache
    try:
        appconfig._cache = {
            **appconfig.DEFAULTS,
            "local_backend": {"type": "openai", "base_url": "http://127.0.0.1:8080/v1", "api_key": ""},
        }
        payload = {
            "choices": [{"message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 2000, "completion_tokens": 20,
                      "prompt_tokens_details": {"cached_tokens": 1600}},
        }
        class _R:
            headers = {"Content-Type": "application/json"}
            def read(self): return json.dumps(payload).encode()
            def __enter__(self): return self
            def __exit__(self, *a): return False
        monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=None: _R())
        r = A.call_chat("local-m", [{"role": "user", "content": "hi"}], tools=[], stream=False)
        assert r["cached_prompt_tokens"] == 1600
    finally:
        appconfig._cache = saved


def test_search_files_case_fallback_invalid_regex_and_scratch(tmp_path):
    scratch = tmp_path / ".mingbird" / "scratch"
    scratch.mkdir(parents=True)
    (scratch / "out_0001_bash.txt").write_text("alpha\nNEEDLE_TOKEN [bracket]\nomega\n", encoding="utf-8")
    # 大小写无关回退
    r1 = A.run_tool("search_files", {"path": ".mingbird/scratch", "pattern": "needle_token"}, str(tmp_path))
    assert "NEEDLE_TOKEN" in r1 and ":2:" in r1
    # 非法正则自动字面量搜索不抛异常
    r2 = A.run_tool("search_files", {"path": ".mingbird/scratch", "pattern": "[bracket"}, str(tmp_path))
    assert "[bracket]" in r2


# ==================== 6. WebUI local_open + Prefill 零增长 ====================

def test_webui_uses_local_open_and_prefill_frozen():
    wsr = open(os.path.join(_HERE, "webui", "server.py"), encoding="utf-8").read()
    assert "appconfig.local_open(" in wsr
    assert "_ur.urlopen(" not in wsr
    _home = os.path.expanduser("~") or "~"
    msgs = [{"role": "system", "content": A.SYSTEM.replace(_home, "{USER_HOME}")}]
    assert A._estimate_messages_tokens(msgs, A.CORE_TOOLS) == 1319
