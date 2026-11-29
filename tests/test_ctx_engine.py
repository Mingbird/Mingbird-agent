# -*- coding: utf-8 -*-
"""v3.3.1 B1/B2:上下文工程机制钉子(话术/机制类改动必须有 stub 整链回放钉子)。

B1 工具输出指针化:压缩不再焚毁旧工具输出——全文落盘 .mingbird/scratch/,
上下文留 摘录+指针,read_file 可回捞(Manus 原则:留一个可重取的指针,
内容就可以丢)。B2 摘要结构化:固定五段 checklist(目标/已决定/产物/教训/
待办,Claude Code 9 段的小模型适配版)+ keep-tail(近期原文按 token 预算
保留,OpenCode 同思路)。"""

import os
import sys

import pytest

_HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import ollama_agent as A


def _long_convo(n_pairs=6, tool_chars=4000):
    """user task + n 组 (assistant tool_call + tool 长输出) + 收尾两条。"""
    msgs = [{"role": "system", "content": "SYS"},
            {"role": "user", "content": "task " * 200}]
    for i in range(n_pairs):
        msgs.append({"role": "assistant", "content": "", "tool_calls": [
            {"id": f"c{i}", "type": "function",
             "function": {"name": f"tool_{i}", "arguments": {"k": i}}}]})
        msgs.append({"role": "tool", "tool_call_id": f"c{i}",
                     "content": f"OUTPUT-{i} " * (tool_chars // 9)})
    msgs.append({"role": "assistant", "content": "progress " * 100})
    msgs.append({"role": "user", "content": "go on"})
    return msgs


# ---------- B1 指针化 ----------

def test_l1_pointer_content_and_filename(tmp_path, monkeypatch):
    """整链回放:指针行给齐三要素(共多少字符/存到哪/用 read_file 回捞),
    文件名带工具名,全文逐字节等于原输出。"""
    monkeypatch.setattr(A, "_TASK_WORKDIR", str(tmp_path))
    msgs = _long_convo()
    out = A.compact_history("m", msgs, level=1)
    old = out[3]   # 第一组 tool 输出(len 16, recent=i>=12 → idx3 旧)
    assert "read_file" in old["content"] and "全文已存到" in old["content"]
    rel = old["content"].split("全文已存到 ")[1].split("。")[0]
    f = tmp_path / rel
    assert f.exists()
    assert f.read_text(encoding="utf-8") == "OUTPUT-0 " * (4000 // 9)
    assert "out_" in f.name and "tool_0" in f.name   # 文件名含序号与工具名


def test_l1_pointer_preserves_user_messages(tmp_path, monkeypatch):
    """字节原样铁律:L1 指针化只动 role=tool,user/system 逐字节不变。"""
    monkeypatch.setattr(A, "_TASK_WORKDIR", str(tmp_path))
    msgs = _long_convo()
    out = A.compact_history("m", msgs, level=1)
    assert out[0]["content"] == "SYS"
    assert out[1]["content"] == "task " * 200
    assert out[-1]["content"] == "go on"


def test_tool_call_before_resolves_call_id():
    msgs = [
        {"role": "user", "content": "t"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "web_search", "arguments": {"q": "x"}}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "r"},
    ]
    assert A._tool_call_before(msgs, 2) == ("web_search", {"q": "x"})
    assert A._tool_call_before(msgs, 1) == ("tool", {})   # 无配对 → 兜底


def test_l1_read_file_pointer_points_to_source(tmp_path, monkeypatch):
    """read_file 的长输出不落盘副本——源文件还在工作目录,指针给两条出路:
    分段重读原文件 / run_bash 搜索(防小模型把大文件整个读回来二次撑爆)。"""
    monkeypatch.setattr(A, "_TASK_WORKDIR", str(tmp_path))
    msgs = [
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": "task " * 200},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c0", "type": "function",
             "function": {"name": "read_file",
                          "arguments": {"path": "inventory.csv"}}}]},
        {"role": "tool", "tool_call_id": "c0", "content": "ROW " * 800},
        {"role": "assistant", "content": "progress " * 100},
        {"role": "tool", "tool_call_id": None, "content": "tail"},
        {"role": "assistant", "content": "b"},
        {"role": "tool", "tool_call_id": None, "content": "t2"},
        {"role": "assistant", "content": "c"},
        {"role": "tool", "tool_call_id": None, "content": "t3"},
        {"role": "assistant", "content": "d"},
    ]
    out = A.compact_history("m", msgs, level=1)
    ptr = out[3]["content"]
    assert "inventory.csv" in ptr and "start_line" in ptr and "run_bash" in ptr
    assert "全文已存到" not in ptr          # 不落盘副本
    scratch = tmp_path / ".mingbird" / "scratch"
    assert not scratch.exists() or not any(f.startswith("out_") for f in os.listdir(scratch))


# ---------- B2 结构化摘要 + keep-tail ----------

def test_compact_prompt_has_five_sections():
    """话术钉子:压缩指令必须含固定五段标签(防漏桶;待办段只许摘抄防编造)。"""
    for seg in ("目标", "已决定", "产物", "教训", "待办"):
        assert seg in A._COMPACT_PROMPT


def test_l2_stub_replay_structure(tmp_path, monkeypatch):
    """stub 整链回放:L2 请求带五段指令;输出 = [head, 摘要user, *keep-tail];
    todo/文件清单重注仍跟在摘要后。"""
    monkeypatch.setattr(A, "_TASK_WORKDIR", str(tmp_path))
    seen = {}

    def fake_call_chat(model, req, tools=None, **kw):
        seen["system"] = req[0]["content"]
        seen["user"] = req[1]["content"]
        return {"message": {"content": "目标:写报告\n已决定:用流式\n产物:report.md\n教训:无\n待办:复核"}}

    monkeypatch.setattr(A, "call_chat", fake_call_chat)
    msgs = _long_convo()
    out = A.compact_history("m", msgs, level=2, todo_text="[x] 1. 起草",
                            files_text="report.md")
    assert "目标" in seen["system"] and "待办" in seen["system"]
    assert out[0]["content"] == "SYS"
    assert out[1]["content"].startswith("[先前上下文摘要] ")
    assert "[当前计划(todo)" in out[1]["content"] and "report.md" in out[1]["content"]
    # keep-tail:近期原文保留(最后两条 progress/go on 必在,且不是摘要伪装)
    assert out[-1]["content"] == "go on"
    assert out[-2]["content"] == "progress " * 100
    assert len(out) < len(msgs)


def test_l2_summary_failure_falls_back_to_l1_pointer(tmp_path, monkeypatch):
    """L2 摘要调用失败 → 退回 L1:旧工具输出仍被指针化(不许原样假装压过)。"""
    monkeypatch.setattr(A, "_TASK_WORKDIR", str(tmp_path))

    def boom(*a, **k):
        raise OSError("runner dead")

    monkeypatch.setattr(A, "call_chat", boom)
    msgs = _long_convo()
    out = A.compact_history("m", msgs, level=2)
    tools = [m for m in out if m.get("role") == "tool"]
    assert "全文已存到" in tools[0]["content"]   # L1 指针化生效


def test_tail_by_tokens_budget_and_floor():
    msgs = [{"role": "system", "content": "SYS"}] + \
           [{"role": "user", "content": "u " * 900} for _ in range(6)]  # 各 ~600 tok
    tail = A._tail_by_tokens(msgs, 1200, 3)
    assert len(tail) == 3          # 两条 600 即超预算,但 min_keep=3 → 3 条
    tail2 = A._tail_by_tokens(msgs[:4], 120000, 3)
    assert len(tail2) == 2         # 不许吞掉 head:至多 len-2 条(给 to_zip 留 1)


# ---------- B1 源级 microcompact(2026-11-29 实跑迭代产物) ----------

def test_cap_read_file_full_read_capped_with_ranges_hint(monkeypatch, tmp_path):
    """4K 窗口全量读 20KB:源头收中段,头部摘录保住表头与文件开头
    (实锤:全量灌入后小模型失忆幻觉),指引给 分段读/搜索 两条出路。"""
    monkeypatch.setattr(A, "CTX_BUDGET", 4096)
    res = "CODE,ITEM,COLOR,QTY\nBADGE-7741,marker-8,amber,24\n" + "row " * 4000
    out = A._cap_tool_result("read_file", {"path": "inventory.csv"}, str(tmp_path), res)
    assert "BADGE-7741" in out            # 头部摘录可见(行 8 在头 65% 内)
    assert "中段已收起" in out            # 中段不进上下文(头+尾摘录设计)
    assert "start_line" in out            # 指引存在
    assert len(out) < len(res) * 0.5


def test_cap_read_file_explicit_range_hint(monkeypatch, tmp_path):
    monkeypatch.setattr(A, "CTX_BUDGET", 4096)
    res = "r " * 5000
    out = A._cap_tool_result("read_file", {"path": "f.csv", "start_line": 1,
                                           "end_line": 9000}, str(tmp_path), res)
    assert "缩小区间" in out


def test_cap_other_tools_scratch_pointer(monkeypatch, tmp_path):
    """bash/web/mcp 长输出:全文落盘 scratch + 指针回捞。"""
    monkeypatch.setattr(A, "CTX_BUDGET", 4096)
    monkeypatch.setattr(A, "_TASK_WORKDIR", str(tmp_path))
    res = "HTTP-RESULT " * 900
    out = A._cap_tool_result("web_fetch", {"url": "http://x"}, str(tmp_path), res)
    assert "全文已存到" in out and "read_file" in out
    rel = out.split("全文已存到 ")[1].split("——")[0].strip()
    assert (tmp_path / rel).exists()
    assert (tmp_path / rel).read_text(encoding="utf-8") == res   # 全文逐字节


def test_cap_short_and_bash_slim_pass_through(monkeypatch, tmp_path):
    """短结果不动;bash slim 量级(~1.4K tok)在 1500 下限之下通行——不二次处理。"""
    monkeypatch.setattr(A, "CTX_BUDGET", 4096)
    assert A._cap_tool_result("read_file", {}, str(tmp_path), "short") == "short"
    bash_slim = "[exit 0]\nSTDOUT:\n" + "x" * 3400 + "\nSTDERR:\n" + "e" * 500
    assert A._cap_tool_result("run_bash", {}, str(tmp_path), bash_slim) == bash_slim


def test_cap_large_window_untouched(monkeypatch, tmp_path):
    """128K 窗口:20KB 读(est ~6.6K tok ≤ cap 39K)零改动——大窗口行为不变。"""
    monkeypatch.setattr(A, "CTX_BUDGET", 131072)
    res = "row " * 5000
    assert A._cap_tool_result("read_file", {"path": "f.csv"}, str(tmp_path), res) == res
