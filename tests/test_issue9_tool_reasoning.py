"""Issue #9. Exercise both directions of the local tool protocol without a server."""
import io
import json

import pytest

import appconfig
import ollama_agent as agent


LOCAL = "http://127.0.0.1:8080/v1"
MARKER = "\n  only-the-explicit-field  \n"


def _response(message, stream):
    if stream:
        first = dict(message)
        reason = first.pop("reasoning_content", None)
        chunks = [first]
        if reason is not None:
            chunks.extend([{"reasoning_content": reason[:5]}, {"reasoning_content": reason[5:]}])
        data = "".join("data: " + json.dumps({"choices": [{"delta": part}]}) + "\n"
                       for part in chunks) + "data: [DONE]\n"
    else:
        data = json.dumps({"choices": [{"message": message}]})
    resp = io.BytesIO(data.encode())
    resp.headers = {"Content-Type": "text/event-stream" if stream else "application/json"}
    return resp


@pytest.fixture
def backend(monkeypatch, tmp_path):
    cfg = {"type": "openai", "base_url": LOCAL, "replay_reasoning": True}
    monkeypatch.setattr(appconfig, "_cache", {"local_backend": cfg})
    monkeypatch.setattr(agent, "THINK", "default")
    monkeypatch.setattr(agent, "_THINK_DIALECT", {})
    monkeypatch.setattr(agent, "SESSIONS_DIR", str(tmp_path))
    monkeypatch.setattr(agent, "_TL_SESSION", None)
    monkeypatch.setattr(agent, "_TL_NEXT", 0)
    monkeypatch.setattr(agent, "_TL_COMPACTED", False)
    monkeypatch.setattr(agent, "mcp_manifest", lambda force=False: None)
    monkeypatch.setattr(agent, "mcp_tool_defs", lambda cats, extra=None: [])
    monkeypatch.setenv("AGENT_PARALLEL", "0")
    return cfg


def _run(monkeypatch, tmp_path, *, stream=False, fallback=False, marker=MARKER):
    requests = []

    def respond(req, timeout):
        requests.append(json.loads(req.data))
        n = len(requests)
        if n > 4:
            pytest.fail("unexpected retry")
        if n <= 2:
            name, args = "read_file", {"path": f"part{n}.txt"}
        else:
            name, args = "finish", {"summary": "Recorded both codes."}
        message = {"content": "<think>display-only</think>",
                   "reasoning_content": marker if n == 1 else "second",
                   "tool_calls": [{"id": f"call_{n}", "type": "function",
                                   "function": {"name": name, "arguments": json.dumps(args)}}]}
        if message["reasoning_content"] is None:
            del message["reasoning_content"]
            message["reasoning"] = "alias-only"
        return _response(message, stream and not fallback)

    def run_tool(name, *args, **kwargs):
        return "[TASK_COMPLETE] done" if name == "finish" else "code"

    monkeypatch.setattr(appconfig, "local_open", respond)
    monkeypatch.setattr(agent, "STREAM", stream)
    monkeypatch.setattr(agent, "run_tool", run_tool)
    history = [{"role": "system", "content": "Test"},
               {"role": "user", "content": "Use tools to read part1.txt and part2.txt."}]
    completed = agent.agent_loop("local", history, str(tmp_path), "example")
    for turns in (history, completed):
        assert all(type(m) is dict for m in turns)  # Interactive CLI reuses history.
        assert MARKER.strip() not in json.dumps(turns)
    return requests


@pytest.mark.parametrize("stream,fallback", [(False, False), (True, False), (True, True)])
def test_tool_history_round_trip(monkeypatch, tmp_path, backend, stream, fallback):
    requests = _run(monkeypatch, tmp_path, stream=stream, fallback=fallback)
    followup = requests[1]["messages"]
    first = next(m for m in followup if m["role"] == "assistant")
    assert first["reasoning_content"] == MARKER
    assert first["tool_calls"][0]["id"] == "call_1"
    assert next(m for m in followup if m["role"] == "tool")["tool_call_id"] == "call_1"
    messages = requests[2]["messages"]
    turns = [m for m in messages if m["role"] == "assistant"]
    assert [m.get("reasoning_content") for m in turns] == [MARKER, "second"]
    assert [m["tool_call_id"] for m in messages if m["role"] == "tool"] == ["call_1", "call_2"]
    assert "display-only" not in json.dumps(messages)
    for name in ("example.json", "example.transcript.jsonl", ".agent_state.json"):
        saved = (tmp_path / name).read_text(encoding="utf-8")
        assert "call_1" in saved
        assert "reasoning_content" not in saved and MARKER.strip() not in saved
        assert "display-only" not in saved


@pytest.mark.parametrize("url,enable", [(LOCAL, None), (LOCAL, False), (LOCAL, "true"),
                                        ("https://remote.invalid/v1", True)])
def test_requires_loopback_and_explicit_opt_in(monkeypatch, tmp_path, backend, url, enable):
    backend["base_url"] = url
    if enable is None:
        backend.pop("replay_reasoning")
    else:
        backend["replay_reasoning"] = enable
    for request in _run(monkeypatch, tmp_path):
        assert "reasoning_content" not in json.dumps(request)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("marker", [None, "  \n"])
def test_display_only_thinking_is_never_replayed(monkeypatch, tmp_path, backend, stream, marker):
    req = _run(monkeypatch, tmp_path, stream=stream, marker=marker)[1]
    wire = json.dumps(req["messages"])
    assert "reasoning_content" not in wire
    assert "alias-only" not in wire and "display-only" not in wire


def _tool_turn():
    msg = {"content": "", "reasoning_content": MARKER, "tool_calls": [
        {"id": "one", "function": {"name": "read_file", "arguments": "{}"}}]}
    return agent._openai_normalize_message(msg, replay_to=(LOCAL, "local")).for_history()


def test_replay_is_bound_to_the_local_endpoint_and_model(monkeypatch, backend):
    history = [_tool_turn(), {"role": "tool", "content": "ok"}]
    sent = []

    def respond(req, timeout):
        sent.append(json.loads(req.data)["messages"][0])
        return _response({"content": "answer", "reasoning_content": MARKER}, False)

    monkeypatch.setattr(appconfig, "local_open", respond)
    monkeypatch.setattr(agent.urllib.request, "urlopen", respond)
    result = agent.call_chat("local", history)
    assert type(result["message"]) is dict  # No replay data for a final answer.
    agent.call_chat("other", history)
    backend["base_url"] = "http://localhost:9000/v1"
    agent.call_chat("local", history)
    backend["base_url"] = "https://remote.invalid/v1"
    agent.call_chat("local", history)
    backend.update(base_url=LOCAL, replay_reasoning=False)
    agent.call_chat("local", history)
    agent._call_cloud({"base_url": LOCAL, "model": "local"}, "local", history,
                      [], False, None, None)
    backend["type"] = "ollama"
    agent.call_chat("local", history)
    assert len(sent) == 7 and sent[0]["reasoning_content"] == MARKER
    assert MARKER.strip() not in json.dumps(sent[1:])
    assert all("reasoning_content" not in turn for turn in sent[1:])


def test_compaction_counts_reasoning_and_keeps_call_with_its_result():
    turn = _tool_turn()
    cost = agent._estimate_messages_tokens([turn]) - agent._estimate_messages_tokens([dict(turn)])
    assert cost == agent._estimate_tokens(MARKER)
    history = [{"role": "system", "content": "system"}, {"role": "user", "content": "task"},
               {"role": "assistant", "content": "earlier"}, turn, {"role": "tool", "content": "ok"}]
    compacted = agent.compact_history("local", history, level=1)
    assert agent._tail_by_tokens(compacted, cost, 2) == history[-2:]
    assert agent._tail_by_tokens(compacted, 1, 1) == history[-2:]
    wire = agent._cloud_to_openai_messages(compacted, replay_to=(LOCAL, "local"))
    assert wire[-2]["reasoning_content"] == MARKER
    assert wire[-1]["tool_call_id"] == "one"
    assert MARKER.strip() not in agent._summary_text(compacted)


@pytest.mark.parametrize("level", [2, 3])
def test_summary_excludes_reasoning_and_keeps_recent_call(monkeypatch, backend, level):
    sent = []

    def respond(req, timeout):
        sent.append(json.loads(req.data))
        return _response({"content": "summary"}, False)

    monkeypatch.setattr(appconfig, "local_open", respond)
    monkeypatch.setattr(agent, f"_KEEP_TAIL_TOK_L{level}", 1)
    history = [{"role": "system", "content": "system"}, {"role": "user", "content": "task"},
               _tool_turn(), {"role": "tool", "content": "old result"},
               _tool_turn(), {"role": "tool", "content": "recent result"},
               {"role": "user", "content": "continue"}]
    compacted = agent.compact_history("local", history, level=level)
    assert len(sent) == 1 and "old result" in json.dumps(sent[0])
    assert MARKER.strip() not in json.dumps(sent[0])
    assert MARKER.strip() not in json.dumps(compacted)
    agent.call_chat("local", compacted)
    turns = [m for m in sent[1]["messages"] if m["role"] == "assistant"]
    assert len(turns) == 1 and turns[0]["reasoning_content"] == MARKER


def test_plain_answer_ends_replay_before_next_question(monkeypatch, tmp_path, backend):
    sent = []

    def respond(req, timeout):
        sent.append(json.loads(req.data))
        if len(sent) == 1:
            return _response({"reasoning_content": MARKER, "tool_calls": [
                {"id": "one", "function": {"name": "list_dir", "arguments": "{}"}}]}, False)
        if len(sent) > 3:
            pytest.fail("unexpected retry")
        return _response({"content": "answer", "reasoning_content": "final-only"}, False)

    monkeypatch.setattr(appconfig, "local_open", respond)
    monkeypatch.setattr(agent, "STREAM", False)
    monkeypatch.setattr(agent, "run_tool", lambda *a, **kw: "ok")
    history = [{"role": "system", "content": "Test"}, {"role": "user", "content": "你好"}]
    completed = agent.agent_loop("local", history, str(tmp_path), "qa")
    assert MARKER.strip() in json.dumps(sent[1])
    agent.call_chat("local", completed + [{"role": "user", "content": "Next question"}])
    assert "reasoning_content" not in json.dumps(sent[2])
    assert "final-only" not in json.dumps(sent[2])
