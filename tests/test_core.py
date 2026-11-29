"""Unit tests for Mingbird core modules. No network / no Ollama required."""
import os
import sys
import json
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import ollama_agent as A


# ---------------- path safety (guard system) ----------------
class TestSafePath:
    def test_relative_inside(self, tmp_path):
        real, inside = A._safe_path(str(tmp_path), "sub/file.txt")
        assert inside and real.startswith(str(tmp_path))

    def test_absolute_escape(self, tmp_path):
        _, inside = A._safe_path(str(tmp_path), "C:\\Windows\\system32\\evil.dll")
        assert not inside

    def test_dotdot_escape(self, tmp_path):
        _, inside = A._safe_path(str(tmp_path), "..\\..\\secret.txt")
        assert not inside

    def test_nested_inside(self, tmp_path):
        _, inside = A._safe_path(str(tmp_path), "a/b/c.txt")
        assert inside


class TestSensitivePath:
    def test_ssh_blocked(self, tmp_path):
        real = os.path.join(str(tmp_path), ".ssh", "id_rsa")
        assert A._is_sensitive_path(real)

    def test_env_blocked(self, tmp_path):
        assert A._is_sensitive_path(os.path.join(str(tmp_path), ".env"))

    def test_normal_file_ok(self, tmp_path):
        assert not A._is_sensitive_path(os.path.join(str(tmp_path), "report.md"))


class TestGateCheck:
    def test_dangerous_command_blocked(self, tmp_path):
        msg = A._gate_check("run_bash", {"command": "rm -rf C:/x"}, str(tmp_path))
        assert msg and "危险操作" in msg

    def test_outside_file_tool_blocked_cli(self, tmp_path, monkeypatch):
        monkeypatch.delenv("AGENT_STREAM", raising=False)
        msg = A._gate_check("read_file", {"path": "C:\\Windows\\notepad.exe"}, str(tmp_path))
        assert msg and "安全门" in msg or "工作目录" in msg

    def test_inside_file_tool_allowed(self, tmp_path):
        assert A._gate_check("create_file", {"path": "ok.txt"}, str(tmp_path)) is None


# ---------------- batch tools ----------------
class TestBatchTools:
    def test_serial_file_ops_no_race(self, tmp_path):
        calls = [
            {"tool": "create_file", "args": {"path": "a.txt", "content": "AAA"}},
            {"tool": "read_file", "args": {"path": "a.txt"}},
        ]
        out = A.batch_tools(calls, tmp_path)
        assert "AAA" in out

    def test_nested_blocked(self, tmp_path):
        out = A.batch_tools([{"tool": "batch_tools", "args": {}}], tmp_path)
        assert "禁止嵌套" in out

    def test_dangerous_still_blocked(self, tmp_path):
        out = A.batch_tools([{"tool": "run_bash", "args": {"command": "rm -rf /x"}}], tmp_path)
        assert "危险操作" in out

    def test_parallel_search(self, tmp_path):
        calls = [{"tool": "web_search_multi", "args": {"queries": ["x"], "max_results": 1}}]
        out = A.batch_tools(calls, tmp_path)
        assert "### [1]" in out


# ---------------- context compaction ----------------
class TestCompactHistory:
    def _msgs(self):
        # v3.3.1 B2 keep-tail:tail 按 token 预算保留原文——fixture 内容加长到
        # 真实量级,否则 tiny 消息全被 tail 吞掉、L3 无从压缩(行为正确,fixture 失真)
        return [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "task " * 150},
            {"role": "assistant", "content": "plan " * 150},
            {"role": "tool", "content": "x" * 500},
            {"role": "assistant", "content": "done " * 150},
            {"role": "user", "content": "next " * 150},
        ]

    def test_l1_pointers_old_long_tool_output(self, tmp_path, monkeypatch):
        """B1:旧工具长输出全文落盘 .mingbird/scratch/ + 指针(read_file 可回捞),
        不再焚毁;铁律:system/user 消息永不触碰。"""
        monkeypatch.setattr(A, "_TASK_WORKDIR", str(tmp_path))
        msgs = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "task " * 150},
            {"role": "tool", "content": "x" * 500},   # 旧·长 → 落盘+指针
            {"role": "tool", "content": "y" * 200},   # 旧·中(≤240) → 原地截断
            {"role": "assistant", "content": "a"},
            {"role": "tool", "content": "z" * 50},    # 近期·短 → 原样
            {"role": "assistant", "content": "b"},
            {"role": "tool", "content": "w" * 500},   # 近期·长 → 原样(keep-tail 4)
            {"role": "assistant", "content": "c"},
        ]
        out = A.compact_history("m", msgs, level=1)
        assert len(out) == len(msgs)   # L1 只改写不删条
        old_long = out[2]
        assert "全文已存到" in old_long["content"] and "read_file" in old_long["content"]
        rel = old_long["content"].split("全文已存到 ")[1].split("。")[0]
        f = tmp_path / rel
        assert f.exists() and f.read_text(encoding="utf-8") == "x" * 500
        old_mid = out[3]
        assert "已截断" in old_mid["content"] and "全文已存到" not in old_mid["content"]
        assert out[5]["content"] == "z" * 50           # 近期短:原样
        assert out[7]["content"] == "w" * 500          # 近期长:原样
        assert out[0]["content"] == "sys"              # system 不触碰
        assert out[1]["content"] == "task " * 150      # user 不触碰(字节原样铁律)

    def test_l1_keeps_recent_tool_output(self):
        # 最近 4 条(刚发生的工具往返)不指针化/截断 —— 设计意图,回归钉死
        msgs = self._msgs() + [
            {"role": "tool", "content": "y" * 500},
            {"role": "assistant", "content": "all done"},
        ]
        out = A.compact_history("m", msgs, level=1)
        tools = [m for m in out if m.get("role") == "tool"]
        assert "全文已存到" in tools[0]["content"]     # 旧·长 → 指针化
        assert "全文已存到" not in tools[1]["content"] # 近期 → 原文保留

    def test_l1_pointer_fallback_truncates(self, tmp_path, monkeypatch):
        """落盘失败(目录不可建)退回原截断行为:压缩不因指针失败而失败。"""
        monkeypatch.setattr(A, "_TASK_WORKDIR", str(tmp_path))
        real_makedirs = os.makedirs

        def boom(path, *a, **k):
            if ".mingbird" in str(path):
                raise OSError("denied")
            return real_makedirs(path, *a, **k)

        monkeypatch.setattr(A.os, "makedirs", boom)
        msgs = self._msgs() + [
            {"role": "tool", "content": "y" * 500},
            {"role": "assistant", "content": "all done"},
        ]
        out = A.compact_history("m", msgs, level=1)
        tools = [m for m in out if m.get("role") == "tool"]
        assert "已截断" in tools[0]["content"] and "全文已存到" not in tools[0]["content"]

    def test_l3_produces_summary(self, monkeypatch):
        # L3 calls the model to summarize: mock call_chat (no ollama in CI)
        monkeypatch.setattr(A, "call_chat", lambda *a, **k: {"message": {"content": "summary"}})
        msgs = self._msgs() * 4
        out = A.compact_history("m", msgs, level=3)
        assert len(out) < len(msgs)
        assert "先前上下文摘要" in out[1]["content"]

    def test_short_history_untouched(self):
        msgs = [{"role": "user", "content": "hi"}]
        assert A.compact_history("m", msgs, level=3) == msgs


# ---------------- category routing ----------------
class TestRouting:
    @pytest.fixture(autouse=True)
    def _online(self, monkeypatch):
        # 本类测"联网态"的工具装配:显式用 env 钉死在线,不受本机真实
        # config.json 的 offline_mode 影响(2026-09-21 真机配置被断网开关
        # 写成 True 后该测试误红,暴露了缺隔离)。
        monkeypatch.setenv("AGENT_OFFLINE", "0")

    def test_code_keywords(self):
        cats = A.route_categories("帮我写一个 python 脚本")
        assert "代码" in cats

    def test_default_is_broad(self):
        assert A.route_categories("随便说点什么") == {"文件", "代码", "网络"}

    def test_tools_for_categories_small(self):
        tools = A.tools_for_categories({"网络"})
        names = [t["function"]["name"] for t in tools]
        assert "read_file" in names          # base tools always present
        assert "web_search" in names         # network tools loaded
        assert "run_bash" not in names       # code tools not loaded


# ---------------- token estimation ----------------
class TestEstimation:
    def test_cjk_dense(self):
        assert A._estimate_tokens("钛合金时效处理") >= 7

    def test_english_sparse(self):
        assert A._estimate_tokens("titanium alloy aging") >= 5

    def test_messages_aggregate(self):
        msgs = [{"role": "user", "content": "word " * 100}]
        assert A._estimate_messages_tokens(msgs) > 20


# ---------------- disk cache ----------------
class TestCache:
    def test_roundtrip(self):
        key = A._cache_key("t", "k")
        A._cache_set(key, {"v": 42})
        assert A._cache_get(key) == {"v": 42}

    def test_missing_returns_none(self):
        assert A._cache_get(A._cache_key("nope", "x")) is None


# ---------------- mcp expose parsing ----------------
class TestMcpManifest:
    def test_expose_parser(self):
        per_tool = {"a": ["网络"], "b": {"categories": ["文件"], "expose": "on-demand"}}
        assert A._mcp_expose(per_tool, "a", None) == "auto"
        assert A._mcp_expose(per_tool, "b", None) == "on-demand"
        assert A._mcp_expose({}, "c", "disabled") == "disabled"

    def test_on_demand_excluded_from_default(self, monkeypatch):
        monkeypatch.setattr(A, "_MCP_CACHE", {"t": 0, "data": None})
        defs = A.mcp_tool_defs(["网络"])
        names = [d["function"]["name"] for d in defs]
        assert "playwright.browser_navigate" not in names   # on-demand server


# ---------------- task utilities ----------------
class TestDedupeAssistant:
    def test_merges_trailing_assistants(self):
        msgs = [{"role": "user", "content": "u"},
                {"role": "assistant", "content": "a"},
                {"role": "assistant", "content": "b"}]
        out = A._dedupe_trailing_assistant(msgs)
        assert out[-1]["content"] == "a\nb"



# ---------------- safety-refusal failure counting (2026-09-22) ----------------
class TestRefusalEscalation:
    """安全环拒绝必须计入工具失败阶梯——2026-09-22 minicpm 试点实锤:越界路径
    拒绝此前不计入,升级阶梯永不触发,模型换着路径无限重试(175 次拒绝/449 条消息)。"""

    def test_gate_refusals_count_as_tool_failures(self):
        cases = [
            "[安全门拦截:路径 X 在工作目录之外。工作目录: Y。已拒绝。CLI 模式不允许越界访问。",
            "[安全门拦截:命令含危险操作,已拒绝执行。",
            "[安全垫:检测到卸载/移除软件包,无人值守模式下默认拒绝。",
            "[安全垫:递归删除目标 X 在工作目录之外,已拒绝。",
            "[覆盖防护: a.txt 已有 9000 字节内容。",
            "[安全门:等待用户确认超时(120s),已按拒绝处理]",
            "[子agent安全门拦截(default-deny,无升级路径): 越界写",
        ]
        for c in cases:
            assert A._is_tool_error(c), c

    def test_plain_success_not_error(self):
        assert not A._is_tool_error("[created] a.txt (128 bytes)")
        assert not A._is_tool_error("done: 3 files written")
