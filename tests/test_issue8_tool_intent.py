# -*- coding: utf-8 -*-
"""issue #8(2026-12-07):"调用工具,做一个鹅鹕骑自行车的svg"——云端 OpenAI 兼容接入,
模型答"没有文件写入的工具",直接把 SVG 贴进对话。

侦查结论(与后端无关,本地引擎同样中招):
- _is_qa:句子无任务词、≤40 字 → 落进"短消息→问答"兜底,换聊天提示 + 只发 4 个只读
  工具,模型如实回答。用户点名的"调用工具"和"做一个svg"都不在词表里。
- route_categories:"帮我做个网页版贪吃蛇"判成任务,但"网页"只命中网络类,工具面里
  没有 create_file——部分命中比完全没命中(宽默认)还窄。
不依赖网络 / 不调用任何后端。
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import ollama_agent as A


def _u(text):
    return {"role": "user", "content": text}


ISSUE_SENTENCE = "调用工具，做一个鹅鹕骑自行车的svg"


# ---------------- _is_qa:产出请求判任务 ----------------

class TestMakeRequestsAreTasks:
    @pytest.mark.parametrize("text", [
        ISSUE_SENTENCE,
        "使用工具，做一个鹅鹕骑自行车的svg",
        "做一个鹅鹕骑自行车的svg",
        "做个logo",
        "做个ppt",
        "做一个待办清单app",
        "你可以画一只猫的svg可以吗",
        "use your tools to draw a pelican svg",
        "make a logo",
    ])
    def test_make_or_tool_request_is_task(self, text):
        assert A._is_qa([_u(text)]) is False

    def test_ascii_noun_adjacent_to_cjk_counts(self):
        """通用 _hint_hit 的 \\b 含 CJK,"的svg"之间没有词边界——产物名词单独判邻接。"""
        assert A._hint_hit("svg", "做一个自行车的svg") is False
        assert A._noun_hit("做一个自行车的svg") is True
        assert A._noun_hit("做个logo") is True
        assert A._noun_hit("做个app") is True

    def test_ascii_noun_needs_letter_boundary(self):
        assert A._noun_hit("apple pie") is False
        assert A._noun_hit("this is svgjs") is False

    def test_verb_alone_is_not_enough(self):
        assert A._noun_hit("做一个") is False
        assert A._make_hit("做个自我介绍") is False

    @pytest.mark.parametrize("text", [
        "做个自我介绍", "随便说个笑话", "起个名字", "你好", "这是什么?",
        # 真疑问词在身:维持原问答判定,产出动词+产物名词也不抢
        "如何使用工具", "怎么做一个网站", "svg是什么", "这幅画是谁画的",
        "动画的制作原理", "什么是工具调用", "how do i make a website",
        "my website crashes",
    ])
    def test_plain_qa_stays_qa(self, text):
        assert A._is_qa([_u(text)]) is True


# ---------------- route_categories:部分命中不窄于不命中 ----------------

class TestRoutingNotNarrowerThanDefault:
    @pytest.fixture(autouse=True)
    def _online(self, monkeypatch):
        monkeypatch.setenv("AGENT_OFFLINE", "0")

    def _core(self, text):
        cats = A.route_categories(text)
        names = {t["function"]["name"] for t in A.tools_for_categories(cats, extra=set())}
        return names

    def test_web_app_gets_write_and_shell(self):
        names = self._core("帮我做个网页版贪吃蛇")
        assert {"create_file", "run_bash", "web_search"} <= names

    def test_issue_sentence_gets_create_file(self):
        assert "create_file" in self._core(ISSUE_SENTENCE)

    def test_pure_search_stays_narrow(self):
        names = self._core("搜索今天的新闻")
        assert "web_search" in names and "create_file" not in names

    def test_default_still_broad(self):
        assert A.route_categories("随便说点什么") == {"文件", "代码", "网络"}


# ---------------- 整链:issue 原句走 agent_loop 的工具面 ----------------

class TestIssueSentenceThroughLoop:
    def test_task_prompt_and_write_tool_offered(self, tmp_path, monkeypatch):
        """脚本化回放:issue 原句进 agent_loop,断言换的是任务提示(非聊天提示)、
        下发给模型的工具面含 create_file。不触网、不调后端。"""
        seen = {}

        def fake_call_chat(m, messages, ctx=None, tools=None, stream=False,
                           on_token=None, on_think=None):
            seen["tools"] = {t["function"]["name"] for t in (tools or [])}
            seen["system"] = next((x["content"] for x in messages
                                   if x.get("role") == "system"), "")
            return {"message": {"content": "done", "tool_calls": [
                        {"function": {"name": "finish", "arguments": {"summary": "done"}}}]},
                    "prompt_eval_count": 500}

        monkeypatch.setattr(A, "call_chat", fake_call_chat)
        monkeypatch.setattr(A, "run_tool", lambda *a, **k: "[TASK_COMPLETE] done")
        monkeypatch.setattr(A, "mcp_manifest", lambda force=False: None)
        monkeypatch.setattr(A, "mcp_tool_defs", lambda cats, extra=None: [])
        monkeypatch.setenv("AGENT_OFFLINE", "0")
        monkeypatch.setattr(A, "STREAM", False)
        msgs = [{"role": "system", "content": "TASK_PROMPT"}, _u(ISSUE_SENTENCE)]
        A.agent_loop("qwen4-35b-a3b", msgs, str(tmp_path), None)
        assert "create_file" in seen["tools"]
        assert seen["system"].startswith("TASK_PROMPT")
        assert A.CHAT_SYSTEM not in seen["system"]


# ---------------- v3.3.3 软任务:无证据短句不再靠兜底猜 ----------------
#
# 实验依据(4B 实测,exp 两臂):
# - 闲聊 18 句走任务模式:模型每轮文字回答后被 "Continue" 推着换个说法重答,
#   33 轮/270 秒才被重复检测拦下 → 不能简单把兜底翻成任务;
# - 同 18 句走软任务:零产出型调用、零落文件、平均 23 秒一轮收尾;
# - 无关键词任务句("来个贪吃蛇"等)走软任务:6/6 自己调 create_file 开工
#   (旧行为=判问答、卸工具、答"没有写入工具")。

CHIT_CHAT = "今天天气不错"
HINTLESS_TASK = "来个贪吃蛇"


def _loop_stub(monkeypatch, script, capture=None):
    """按脚本驱动 agent_loop。script 每项:"text"(纯文字轮)/("tool", name)(工具调用轮)。
    capture 记录 call_chat 次数、工具面、系统提示与注入的 user 消息。"""
    cap = capture if capture is not None else {}
    cap["calls"] = 0
    cap["user_notes"] = []

    def fake_call_chat(m, messages, ctx=None, tools=None, stream=False,
                       on_token=None, on_think=None):
        cap["calls"] += 1
        cap.setdefault("tools", {t["function"]["name"] for t in (tools or [])})
        cap.setdefault("system", next((x["content"] for x in messages
                                       if x.get("role") == "system"), ""))
        cap["user_notes"] = [x["content"] for x in messages[1:] if x.get("role") == "user"]
        step = script[min(cap["calls"] - 1, len(script) - 1)]
        if step == "finish":
            msg = {"content": "", "tool_calls": [
                {"function": {"name": "finish", "arguments": {"summary": "done"}}}]}
        elif step == "text":
            msg = {"content": "聊得挺好", "tool_calls": []}
        else:
            msg = {"content": "", "tool_calls": [
                {"function": {"name": step[1], "arguments": {"path": "a.txt", "content": "x"}}}]}
        return {"message": msg, "prompt_eval_count": 500}

    def fake_run_tool(name, args, wd, crawl_state=None):
        cap.setdefault("ran", []).append(name)
        return "[TASK_COMPLETE] done" if name == "finish" else "[ok] written"

    monkeypatch.setattr(A, "call_chat", fake_call_chat)
    monkeypatch.setattr(A, "run_tool", fake_run_tool)
    monkeypatch.setattr(A, "mcp_manifest", lambda force=False: None)
    monkeypatch.setattr(A, "mcp_tool_defs", lambda cats, extra=None: [])
    monkeypatch.setenv("AGENT_OFFLINE", "0")
    monkeypatch.setattr(A, "STREAM", False)
    return cap


def _run(tmp_path, text):
    A.agent_loop("qwen3.5:4b", [{"role": "system", "content": "TASK_PROMPT"},
                                {"role": "user", "content": text}], str(tmp_path), None)


class TestIntentReason:
    def test_three_way_truth_table(self):
        assert A._intent_reason("你好") == "qa"
        assert A._intent_reason("这是什么?") == "qa"
        assert A._intent_reason("帮我写个脚本") == "task"
        assert A._intent_reason(ISSUE_SENTENCE) == "task"
        assert A._intent_reason(CHIT_CHAT) == "fallback"
        assert A._intent_reason(HINTLESS_TASK) == "fallback"
        assert A._intent_reason("好的，开始吧") == "fallback"

    def test_long_hintless_is_task(self):
        assert A._intent_reason("把这几个月的实验记录按日期归一下类顺便把重复的去掉" * 2) == "task"


class TestSoftIntentSelection:
    def test_hintless_without_progress_is_soft(self):
        assert A._is_soft_intent([_u(CHIT_CHAT)]) is True
        assert A._is_soft_intent([_u(HINTLESS_TASK)]) is True

    def test_positive_evidence_is_not_soft(self):
        assert A._is_soft_intent([_u("你好")]) is False              # 问答证据 → 问答模式
        assert A._is_soft_intent([_u("帮我写个脚本")]) is False      # 任务证据 → 任务模式
        assert A._is_soft_intent([_u(ISSUE_SENTENCE)]) is False

    def test_session_with_progress_is_not_soft(self):
        msgs = [_u("帮我检查这批数据"), {"role": "assistant", "content": "",
                                       "tool_calls": [{"function": {"name": "run_bash", "arguments": {}}}]},
                _u("继续")]
        assert A._is_soft_intent(msgs, has_progress=A._has_task_progress(msgs)) is False

    def test_child_agent_never_enters_soft_mode(self, monkeypatch):
        """子代理的任务是确定的机械任务,文本可能又短又无关键词——不进软任务。"""
        monkeypatch.setattr(A, "_child_sandbox", object())
        try:
            assert A._is_soft_intent([_u(HINTLESS_TASK)]) is False
        finally:
            monkeypatch.setattr(A, "_child_sandbox", None)

    def test_is_qa_keeps_legacy_answer_for_fallback(self):
        """_is_qa 对无证据短句仍答 True(历史口径);软任务由 agent_loop 单独判。"""
        assert A._is_qa([_u(CHIT_CHAT)]) is True
        assert A._is_qa([_u(CHIT_CHAT)], has_progress=True) is False


class TestSoftModeInLoop:
    def test_text_only_answer_ends_in_one_turn(self, tmp_path, monkeypatch):
        cap = _loop_stub(monkeypatch, ["text"])
        _run(tmp_path, CHIT_CHAT)
        assert cap["calls"] == 1, "软任务纯文字回答后不得被 Continue 推着重答"
        assert "create_file" in cap["tools"]            # 工具照给,由模型自己决定
        assert cap["system"].startswith("TASK_PROMPT")

    def test_model_that_acts_gets_normal_task_behavior(self, tmp_path, monkeypatch):
        cap = _loop_stub(monkeypatch, [("tool", "create_file"), "text", "finish"])
        _run(tmp_path, HINTLESS_TASK)
        assert cap["ran"][:1] == ["create_file"]
        assert cap["calls"] >= 3                 # 动手后照常:自查门禁等多绕的 finish 属正常
        assert any(n.startswith("Continue:") for n in cap["user_notes"])

    def test_soft_mode_offers_broad_tool_surface(self, tmp_path, monkeypatch):
        """无证据短句的关键词路由不可靠("今天天气不错"→仅网络类);软任务给宽默认。"""
        assert "create_file" not in {t["function"]["name"] for t in A.tools_for_categories(
            A.route_categories(CHIT_CHAT), extra=set())}
        cap = _loop_stub(monkeypatch, ["text"])
        _run(tmp_path, CHIT_CHAT)
        assert {"create_file", "run_bash", "web_search"} <= cap["tools"]

    def test_direct_finish_is_not_rejected(self, tmp_path, monkeypatch, capsys):
        """没动手就 finish = 对话即交付:假完成门禁不得拒(4B 实测被拒后多绕 2-5 轮)。"""
        monkeypatch.setattr(A, "_semantically_empty", lambda _s: True)   # 最严口径下也不拒
        _loop_stub(monkeypatch, ["finish"])
        _run(tmp_path, CHIT_CHAT)
        assert "拒绝假 finish" not in capsys.readouterr().out

    def test_gates_apply_once_model_has_worked(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(A, "_semantically_empty", lambda _s: True)
        _loop_stub(monkeypatch, [("tool", "todo"), "finish", "finish", "finish"])
        _run(tmp_path, HINTLESS_TASK)
        # todo 不是产出型工具:动过手后假完成门恢复生效
        assert "拒绝假 finish" in capsys.readouterr().out

    def test_env_switch_restores_plain_task(self, tmp_path, monkeypatch):
        monkeypatch.setattr(A, "_INTENT_FALLBACK_QA", False)
        cap = _loop_stub(monkeypatch, ["text", "finish", "finish", "finish"])
        _run(tmp_path, CHIT_CHAT)
        assert cap["calls"] >= 2
        assert any(n.startswith("Continue:") for n in cap["user_notes"])

    def test_positive_qa_keeps_chat_mode(self, tmp_path, monkeypatch):
        cap = _loop_stub(monkeypatch, ["text"])
        _run(tmp_path, "你好")
        assert cap["calls"] == 1
        assert cap["system"].startswith(A.CHAT_SYSTEM)
        assert "create_file" not in cap["tools"]
