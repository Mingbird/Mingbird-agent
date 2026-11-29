# -*- coding: utf-8 -*-
"""v3.1.3 两连修的回归钉:
1. L2/L3 压缩摘要调用不得另设 num_ctx——ollama 按 (模型,options) 起 runner,
   ctx=8000 会让每次压缩多载一份模型(v1.4.0 遗产);摘要必须骑主循环同 ctx 的
   resident runner;
2. 压缩失败必须留痕(调用方无论成败都消耗压缩阶梯,静默失败="超上下文但不触发
   压缩"的无声复发)。"""
import importlib.util
import os
import sys

import pytest

_spec = importlib.util.spec_from_file_location(
    "ollama_agent", os.path.join(os.path.dirname(__file__), "..", "ollama_agent.py"))
sys.argv = ["test"]

_mod = importlib.util.module_from_spec(_spec)
try:
    _spec.loader.exec_module(_mod)
except SystemExit:
    pass
A = _mod


@pytest.fixture
def tl_state(monkeypatch):
    monkeypatch.setattr(A, "_TL_COMPACTED", False)


def _msgs(n=8):
    return ([{"role": "system", "content": "S"}] +
            [{"role": "user", "content": f"u{i}"} for i in range(n)])


def test_compact_summary_rides_main_ctx(monkeypatch, tl_state):
    """L2/L3 摘要调用的 ctx 形参必须是 None(落 call_chat 默认=CTX_BUDGET),
    不得钉任何独立 num_ctx——否则 ollama 另起一个 runner。"""
    seen = []
    def fake_chat(model, req, ctx=None, tools=None, **k):
        seen.append(ctx)
        return {"message": {"content": "摘要"}}
    monkeypatch.setattr(A, "call_chat", fake_chat)
    A.compact_history("m", _msgs(10), level=2)
    A.compact_history("m", _msgs(10), level=3)
    assert seen == [None, None]          # 两级都不带独立 ctx


def test_no_divergent_num_ctx_left_in_src():
    """源码钉:压缩路径不再出现 ctx=8000 之类的固定小 ctx。"""
    src = open(os.path.join(os.path.dirname(__file__), "..", "ollama_agent.py"),
               encoding="utf-8").read()
    assert "ctx=8000" not in src
    # 摘要调用形如 call_chat(model, req, tools=[]) —— 不带 ctx 形参
    assert 'call_chat(model, req, tools=[])' in src


def test_compact_failure_is_logged_not_silent(monkeypatch, tl_state, capsys, tmp_path):
    """摘要调用抛错:失败原因必须留痕;并退回 L1 兜底,不得原样返回装作
    压过(2026-11-05 起语义:失败也要让上下文确实下降)。
    v3.3.1 B1 起兜底=指针化/截断二选一(指针写 _TASK_WORKDIR 的 scratch,
    必须钉到 tmp_path——曾因未设而把 scratch 写进仓库 cwd,测试污染实锤)。"""
    def boom(*a, **k):
        raise RuntimeError("connection refused")
    monkeypatch.setattr(A, "call_chat", boom)
    monkeypatch.setattr(A, "_TASK_WORKDIR", str(tmp_path))
    # v3.3.1 keep-tail 按 token 预算保留原文:消息加长到真实量级、工具交错在
    # 中段——否则 tiny 消息全被 tail 吞掉,L1 兜底无从表现(行为正确,fixture 失真)
    msgs = ([{"role": "system", "content": "S"}] +
            [{"role": "user", "content": "u " * 150}] +
            [{"role": "tool", "content": "x" * 500}] +
            [{"role": "user", "content": "v " * 150}] +
            [{"role": "tool", "content": "y" * 500}] +
            [{"role": "user", "content": "w " * 150}] +
            [{"role": "tool", "content": "z" * 500}] +
            [{"role": "user", "content": "p " * 150} for _ in range(4)] +
            [{"role": "assistant", "content": "done"}])
    out = A.compact_history("m", msgs, level=3)
    err = capsys.readouterr().out
    assert "L3 失败" in err and "RuntimeError" in err and "connection refused" in err
    assert "退回 L1 机械截断兜底" in err
    assert len(out) == len(msgs)                    # L1 兜底保结构不丢消息
    old_tools = [m for m in out[:-2] if m.get("role") == "tool"]
    assert old_tools and all(
        len(m["content"]) < 500 and ("全文已存到" in m["content"] or "已截断" in m["content"])
        for m in old_tools)   # B1:指针化(可回捞)或截断,总之不再全量驻留
    out2 = A.compact_history("m", msgs, level=2)
    err2 = capsys.readouterr().out
    assert "L2 失败" in err2 and "退回 L1 机械截断兜底" in err2
