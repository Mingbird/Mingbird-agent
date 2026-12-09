# -*- coding: utf-8 -*-
"""v3.3.2 云端真流式(用户需求:云端模型的流式思考/回答要像本地一样可见)。

旧版 _call_cloud 固定 stream:False——请求憋到结尾拿到完整 JSON 才一次性触发
回调,GUI 看不到云端模型的增量输出。现在 stream=True 走真 SSE:delta 随到随
回调,消费逻辑与本地 openai 路径共享 _openai_stream_sse(单一实现)。
回落守卫:部分服务器无视 stream=true 仍回整个 JSON 体(Content-Type 非
event-stream)→ 按非流式口径解析并一次性触发回调,好过静默返回空。
全部离线:urlopen 替换为假响应,载荷/流逐字节可断言。"""
import json
import os
import sys

import pytest

_HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import ollama_agent as A

MSGS = [{"role": "user", "content": "hi"}]
CLOUD = {"base_url": "http://127.0.0.1:9/v1", "model": "remote-m", "api_key": "k"}


class _FakeSSE:
    """SSE/JSON 假响应:headers + 可迭代字节行(+read 兜底)。"""
    def __init__(self, lines, ctype="text/event-stream"):
        self._lines = [l.encode() if isinstance(l, str) else l for l in lines]
        self.headers = {"Content-Type": ctype}
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False
    def __iter__(self):
        return iter(self._lines)
    def read(self):
        return b"".join(self._lines)


def test_call_cloud_stream_request_flag_and_incremental_callbacks(monkeypatch):
    """stream=True → 请求体 stream:true;思考/回答逐 delta 增量回调(非结尾一坨);
    usage/done_reason 随组装结果上交。"""
    seen = {}

    def fake_urlopen(req, timeout=None):
        seen["body"] = json.loads(req.data.decode())
        return _FakeSSE([
            'data: {"choices":[{"delta":{"reasoning_content":"想"}}]}',
            'data: {"choices":[{"delta":{"reasoning_content":"一下"}}]}',
            'data: {"choices":[{"delta":{"content":"1+1="}}]}',
            'data: {"choices":[{"delta":{"content":"2"}}]}',
            'data: {"choices":[{"delta":{},"finish_reason":"stop"}],'
            '"usage":{"prompt_tokens":9,"completion_tokens":5}}',
            'data: [DONE]',
        ])
    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    monkeypatch.setattr(A, "THINK", "default")
    toks, thinks = [], []
    res = A._call_cloud(CLOUD, "remote-m", MSGS, [], True, toks.append, thinks.append)
    assert seen["body"]["stream"] is True            # 真 SSE 请求,不是假流式
    assert toks == ["1+1=", "2"]                     # 增量到达(旧版=一次整段)
    assert thinks == ["想", "一下"]                  # reasoning delta=增量片段,累加
    m = res["message"]
    assert m["content"] == "1+1=2"
    assert m["thinking"] == "想一下"                 # 与本地流式分支同字段名
    assert res["prompt_eval_count"] == 9 and res["eval_count"] == 5
    assert res["done_reason"] == "stop" and res["done"] is True


def test_call_cloud_stream_tool_calls_assembled_across_deltas(monkeypatch):
    """工具调用流式:参数字符串跨 delta 撕裂,按 index 拼装成完整 dict。"""
    def fake_urlopen(req, timeout=None):
        return _FakeSSE([
            'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c1",'
            '"function":{"name":"write_file","arguments":"{\\"path\\""}}]}}]}',
            'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":'
            '{"arguments":": \\"a.txt\\"}"}}]}}]}',
            'data: {"choices":[{"delta":{"tool_calls":[{"index":1,"id":"c2",'
            '"function":{"name":"read_file","arguments":"{}"}}]}}]}',
            'data: {"choices":[{"delta":{},"finish_reason":"tool_calls"}]}',
            'data: [DONE]',
        ])
    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    monkeypatch.setattr(A, "THINK", "default")
    res = A._call_cloud(CLOUD, "remote-m", MSGS, [], True, None, None)
    tcs = res["message"]["tool_calls"]
    assert [t["function"]["name"] for t in tcs] == ["write_file", "read_file"]
    assert tcs[0]["function"]["arguments"] == {"path": "a.txt"}   # 撕裂参数拼合
    assert tcs[1]["id"] == "c2"
    assert res["done_reason"] == "tool_calls"


def test_call_cloud_stream_inline_think_split(monkeypatch):
    """无 reasoning 解析器的服务器把 <think> 混在 content 里吐:流式分流器
    剥进思考通道,正文流不闪现思考文本(与本地路径同口径)。"""
    def fake_urlopen(req, timeout=None):
        return _FakeSSE([
            'data: {"choices":[{"delta":{"content":"<think>推理中"}}]}',
            'data: {"choices":[{"delta":{"content":"</think>答案是42"}}]}',
            'data: [DONE]',
        ])
    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    monkeypatch.setattr(A, "THINK", "default")
    toks, thinks = [], []
    res = A._call_cloud(CLOUD, "remote-m", MSGS, [], True, toks.append, thinks.append)
    assert res["message"]["content"] == "答案是42"
    assert res["message"]["thinking"] == "推理中"
    assert "".join(toks) == "答案是42"               # 正文回调不含思考文本


def test_call_cloud_stream_json_fallback_guard(monkeypatch):
    """服务器无视 stream=true 回整个 JSON(Content-Type: application/json):
    回落按非流式口径解析,回调一次性触发,不静默返回空。"""
    body = json.dumps({"choices": [{"message": {
        "role": "assistant", "content": "<think>内部</think>结果是7",
        "reasoning_content": ""}}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 8}}).encode()
    monkeypatch.setattr("urllib.request.urlopen",
                        lambda req, timeout=None: _FakeSSE([body],
                                                           ctype="application/json"))
    monkeypatch.setattr(A, "THINK", "default")
    toks, thinks = [], []
    res = A._call_cloud(CLOUD, "remote-m", MSGS, [], True, toks.append, thinks.append)
    assert toks == ["结果是7"] and thinks == ["内部"]
    assert res["message"]["content"] == "结果是7"
    assert res["prompt_eval_count"] == 3


def test_call_cloud_nonstream_unchanged_shape(monkeypatch):
    """非流式路径(压缩/内部调用)形状不变:一次性回调 + reasoning_content 字段。"""
    def fake_urlopen(req, timeout=None):
        return _FakeSSE([json.dumps({"choices": [{"message": {
            "role": "assistant", "content": "ok",
            "reasoning_content": "r"}}], "usage": {}}).encode()],
            ctype="application/json")
    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    monkeypatch.setattr(A, "THINK", "default")
    toks, thinks = [], []
    res = A._call_cloud(CLOUD, "remote-m", MSGS, [], False, toks.append, thinks.append)
    assert toks == ["ok"] and thinks == ["r"]
    assert res["message"]["reasoning_content"] == "r"


def test_local_openai_path_shares_sse_helper():
    """源钉:本地 openai 流式分支已收编进共享解析器(单一实现,防分叉回潮)。"""
    src = open(os.path.join(_HERE, "ollama_agent.py"), encoding="utf-8").read()
    assert src.count("_openai_stream_sse(") >= 3      # def + 云端 + 本地
    assert "splitter = _InlineThinkSplitter()" in src
    # 本地流式分支不再自带一份 SSE 循环(旧内联代码特征串已消失)
    assert src.count('if payload == "[DONE]":') == 1