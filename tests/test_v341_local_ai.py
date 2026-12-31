# -*- coding: utf-8 -*-
"""v3.4.1 多模态本地 AI 兼容与文本大脑编排回归测试。

全离线、不依赖真外部服务:HTTP 交互通过 monkeypatch urlopen 或本机临时桩服务完成。
覆盖:
1. appconfig ai_services 持久化、CRUD、默认切换、api_key 绝不泄漏(public_services)
2. 断网红线(回环本地服务允许 / 非回环远程服务拒绝)+ 输出路径越界拒绝
3. 六类模态与全部核心协议:
   - image:     openai_image / a1111_image (txt2img+img2img) / comfyui_image (队列+轮询+下载+自动注入)
   - video:     comfyui_video (传图+轮询+视频拉取) / openai_video (异步任务轮询+二进制下载)
   - tts:       openai_tts (/v1/audio/speech) / rest_tts (模板替换+音频落盘)
   - stt:       openai_stt (multipart 上传+转写)
   - translate: libretranslate / deeplx / ollama_translate (剥<think>) / openai_translate
   - custom:    custom_http (二进制落盘 & JSON 文本返回)
4. probe_service 连通性探测
5. 文本大脑编排:无配置时零 prefill/零路由变化;配置后动态 1 行声明 + 完整 4 步多模态工作流回放
   (list_ai_services → translate_text → generate_image → text_to_speech → finish)+ 多引擎自由切换
6. WebUI REST API (/api/ai_services, probe, run, /api/workspace_file 含越界拦截) + GUI 接线钉
"""
import base64
import json
import os
import sys
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

_HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import appconfig
import local_ai
import ollama_agent as A


PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


@pytest.fixture
def isolated_cfg(tmp_path, monkeypatch):
    saved_home = appconfig.AGENT_HOME
    saved_file = appconfig.CONFIG_FILE
    saved_cache = appconfig._cache
    monkeypatch.setattr(appconfig, "AGENT_HOME", str(tmp_path))
    monkeypatch.setattr(appconfig, "CONFIG_FILE", str(tmp_path / "config.json"))
    appconfig._cache = dict(appconfig.DEFAULTS)
    yield tmp_path
    appconfig.AGENT_HOME = saved_home
    appconfig.CONFIG_FILE = saved_file
    appconfig._cache = saved_cache


class _Resp:
    def __init__(self, body, ctype="application/json", status=200):
        self._body = body if isinstance(body, (bytes, bytearray)) else json.dumps(body).encode("utf-8")
        self.headers = {"Content-Type": ctype}
        self.status = status
    def read(self): return self._body
    def __enter__(self): return self
    def __exit__(self, *a): return False


# ==================== 1. CRUD、密钥脱敏与离线安全 ====================

def test_service_crud_and_secret_redaction(isolated_cfg):
    assert "ai_services" in appconfig.DEFAULTS
    s1 = local_ai.upsert_service({
        "id": "img-a", "name": "Local Flux", "kind": "image", "protocol": "openai_image",
        "base_url": "http://127.0.0.1:8080/v1", "api_key": "sk-secret-123", "model": "flux",
    })
    assert s1["is_default"] is True
    # 公开视图绝不泄漏密钥
    pub = local_ai.public_services()
    assert len(pub) == 1 and pub[0]["has_key"] is True and "api_key" not in pub[0]
    assert "sk-secret-123" not in json.dumps(pub)
    # 留空 api_key 更新时保留旧密钥
    local_ai.upsert_service({
        "id": "img-a", "name": "Local Flux v2", "kind": "image", "protocol": "openai_image",
        "base_url": "http://127.0.0.1:8080/v1", "api_key": "", "model": "flux2",
    })
    assert local_ai.list_services()[0]["api_key"] == "sk-secret-123"
    # 同类新增第二家并切换默认
    local_ai.upsert_service({
        "id": "img-b", "name": "Comfy HQ", "kind": "image", "protocol": "comfyui_image",
        "base_url": "http://127.0.0.1:8188",
    })
    assert local_ai.set_default_service("img-b") is True
    assert local_ai.resolve_service(kind="image")["id"] == "img-b"
    assert local_ai.resolve_service(kind="image", service_ref="img-a")["id"] == "img-a"
    assert local_ai.delete_service("img-b") is True
    assert len(local_ai.list_services()) == 1


def test_offline_mode_allows_loopback_blocks_remote(isolated_cfg, monkeypatch):
    local_ai.upsert_service({
        "id": "loc-tr", "name": "Local LT", "kind": "translate", "protocol": "libretranslate",
        "base_url": "http://127.0.0.1:5000",
    })
    local_ai.upsert_service({
        "id": "rem-tr", "name": "Remote LT", "kind": "translate", "protocol": "libretranslate",
        "base_url": "https://translate.remote.example",
    })
    cfg = dict(appconfig.load_config()); cfg["offline_mode"] = True
    appconfig.save_config(cfg)
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=None: _Resp({"translatedText": "hello"}))
    # 本地回环服务在断网模式下照常可用
    r = local_ai.invoke_service(kind="translate", service_ref="loc-tr", workdir=str(isolated_cfg),
                                text="你好", target_lang="en")
    assert r["text"] == "hello"
    # 远程服务在断网模式下被拒绝
    with pytest.raises(local_ai.OfflineBlockedError):
        local_ai.invoke_service(kind="translate", service_ref="rem-tr", workdir=str(isolated_cfg),
                                text="你好", target_lang="en")
    # probe 同样返回 blocked
    assert local_ai.probe_service("rem-tr")["status"] == "blocked"


def test_output_path_escape_blocked(isolated_cfg, monkeypatch):
    local_ai.upsert_service({
        "id": "tts1", "name": "Kokoro", "kind": "tts", "protocol": "openai_tts",
        "base_url": "http://127.0.0.1:8880/v1",
    })
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=None: _Resp(b"ID3fake", "audio/mpeg"))
    with pytest.raises(local_ai.LocalAIError):
        local_ai.invoke_service(kind="tts", workdir=str(isolated_cfg),
                                text="hi", output_path="../escape.mp3")


# ==================== 2. 六类模态与核心协议执行器 ====================

def test_image_openai_and_a1111_and_comfyui(isolated_cfg, tmp_path, monkeypatch):
    wd = tmp_path / "work"; wd.mkdir()
    # A. OpenAI Image
    local_ai.upsert_service({
        "id": "sd-oai", "name": "sd-server", "kind": "image", "protocol": "openai_image",
        "base_url": "http://127.0.0.1:8080/v1", "model": "flux",
    })
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=None: _Resp({
        "data": [{"b64_json": base64.b64encode(PNG_1X1).decode(), "revised_prompt": "a cat"}]
    }))
    r1 = local_ai.invoke_service(kind="image", service_ref="sd-oai", workdir=str(wd),
                                 prompt="a cat", output_path="outputs/cat.png")
    assert (wd / r1["output_path"]).read_bytes() == PNG_1X1

    # B. A1111 txt2img + img2img
    local_ai.upsert_service({
        "id": "forge", "name": "SD Forge", "kind": "image", "protocol": "a1111_image",
        "base_url": "http://127.0.0.1:7860",
    })
    seen_urls = []
    def fake_a1111(req, timeout=None):
        seen_urls.append(req.full_url)
        return _Resp({"images": [base64.b64encode(PNG_1X1).decode()]})
    monkeypatch.setattr("urllib.request.urlopen", fake_a1111)
    r2 = local_ai.invoke_service(kind="image", service_ref="forge", workdir=str(wd),
                                 prompt="sunset", image_path="outputs/cat.png", output_path="outputs/cat2.png")
    assert seen_urls[-1].endswith("/sdapi/v1/img2img")
    assert (wd / r2["output_path"]).read_bytes() == PNG_1X1

    # C. ComfyUI Image (POST /prompt -> GET /history -> GET /view)
    local_ai.upsert_service({
        "id": "comfy-img", "name": "ComfyUI", "kind": "image", "protocol": "comfyui_image",
        "base_url": "http://127.0.0.1:8188", "extra": {"poll_interval": 0.01},
    })
    def fake_comfy(req, timeout=None):
        u = req.full_url
        if u.endswith("/prompt"):
            body = json.loads(req.data.decode())
            assert body["prompt"]["6"]["inputs"]["text"] == "cyberpunk bird"
            return _Resp({"prompt_id": "pid-99"})
        if "/history/pid-99" in u:
            return _Resp({"pid-99": {"status": {"completed": True, "status_str": "success"},
                                     "outputs": {"9": {"images": [{"filename": "out.png", "subfolder": "", "type": "output"}]}}}})
        if "/view?" in u:
            return _Resp(PNG_1X1, "image/png")
        raise AssertionError(u)
    monkeypatch.setattr("urllib.request.urlopen", fake_comfy)
    r3 = local_ai.invoke_service(kind="image", service_ref="comfy-img", workdir=str(wd),
                                 prompt="cyberpunk bird", output_path="outputs/bird.png")
    assert (wd / r3["output_path"]).read_bytes() == PNG_1X1


def test_video_comfyui_and_openai_async(isolated_cfg, tmp_path, monkeypatch):
    wd = tmp_path / "work"; wd.mkdir()
    (wd / "ref.png").write_bytes(PNG_1X1)
    wf_file = tmp_path / "wan_api.json"
    wf_file.write_text(json.dumps({
        "1": {"class_type": "LoadImage", "inputs": {"image": "init.png"}},
        "2": {"class_type": "CLIPTextEncode", "inputs": {"text": "old"}},
        "3": {"class_type": "KSampler", "inputs": {"positive": ["2", 0], "seed": 1, "steps": 10}},
    }), encoding="utf-8")
    local_ai.upsert_service({
        "id": "comfy-vid", "name": "Comfy Wan2.2", "kind": "video", "protocol": "comfyui_video",
        "base_url": "http://127.0.0.1:8188", "workflow_path": str(wf_file),
        "extra": {"poll_interval": 0.01},
    })
    seen = []
    def fake_comfy_vid(req, timeout=None):
        u = req.full_url; seen.append(u)
        if u.endswith("/upload/image"):
            return _Resp({"name": "uploaded_ref.png"})
        if u.endswith("/prompt"):
            body = json.loads(req.data.decode())
            assert body["prompt"]["1"]["inputs"]["image"] == "uploaded_ref.png"
            assert body["prompt"]["2"]["inputs"]["text"] == "bird flying"
            return _Resp({"prompt_id": "vpid-1"})
        if "/history/vpid-1" in u:
            return _Resp({"vpid-1": {"status": {"completed": True},
                                     "outputs": {"9": {"gifs": [{"filename": "clip.mp4", "subfolder": "", "type": "output"}]}}}})
        if "/view?" in u:
            return _Resp(b"FAKE_MP4_BYTES", "video/mp4")
        raise AssertionError(u)
    monkeypatch.setattr("urllib.request.urlopen", fake_comfy_vid)
    rv = local_ai.invoke_service(kind="video", service_ref="comfy-vid", workdir=str(wd),
                                 prompt="bird flying", image_path="ref.png", output_path="outputs/clip.mp4")
    assert (wd / rv["output_path"]).read_bytes() == b"FAKE_MP4_BYTES"

    # OpenAI async video polling
    local_ai.upsert_service({
        "id": "oai-vid", "name": "Local Video", "kind": "video", "protocol": "openai_video",
        "base_url": "http://127.0.0.1:8000/v1", "extra": {"poll_interval": 0.01},
    })
    polls = {"n": 0}
    def fake_oai_vid(req, timeout=None):
        u = req.full_url
        if u.endswith("/videos/generations"):
            return _Resp({"id": "job-42", "status": "queued"})
        if u.endswith("/videos/job-42"):
            polls["n"] += 1
            return _Resp({"id": "job-42", "status": "completed" if polls["n"] >= 1 else "running"})
        if u.endswith("/videos/job-42/content"):
            return _Resp(b"ASYNC_MP4", "video/mp4")
        raise AssertionError(u)
    monkeypatch.setattr("urllib.request.urlopen", fake_oai_vid)
    rv2 = local_ai.invoke_service(kind="video", service_ref="oai-vid", workdir=str(wd),
                                  prompt="ocean waves", output_path="outputs/waves.mp4")
    assert (wd / rv2["output_path"]).read_bytes() == b"ASYNC_MP4"


def test_tts_stt_translate_and_custom(isolated_cfg, tmp_path, monkeypatch):
    wd = tmp_path / "work"; wd.mkdir()
    # OpenAI TTS
    local_ai.upsert_service({
        "id": "kokoro", "name": "Kokoro", "kind": "tts", "protocol": "openai_tts",
        "base_url": "http://127.0.0.1:8880/v1", "model": "kokoro", "voice": "af_heart",
    })
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=None: _Resp(b"MP3DATA", "audio/mpeg"))
    rt = local_ai.invoke_service(kind="tts", service_ref="kokoro", workdir=str(wd),
                                 text="Hello Mingbird", output_path="outputs/hello.mp3")
    assert (wd / rt["output_path"]).read_bytes() == b"MP3DATA"

    # REST TTS (template)
    local_ai.upsert_service({
        "id": "gsv", "name": "GPT-SoVITS", "kind": "tts", "protocol": "rest_tts",
        "base_url": "http://127.0.0.1:9880",
        "extra": {"endpoint": "/tts", "method": "POST", "body_template": '{"text": "{{text}}", "voice": "{{voice}}"}'},
    })
    def fake_rest_tts(req, timeout=None):
        b = json.loads(req.data.decode())
        assert b == {"text": "你好", "voice": "narrator"}
        return _Resp(b"RIFFWAV", "audio/wav")
    monkeypatch.setattr("urllib.request.urlopen", fake_rest_tts)
    rt2 = local_ai.invoke_service(kind="tts", service_ref="gsv", workdir=str(wd),
                                  text="你好", voice="narrator", format="wav", output_path="outputs/n.wav")
    assert (wd / rt2["output_path"]).read_bytes() == b"RIFFWAV"

    # OpenAI STT (multipart)
    local_ai.upsert_service({
        "id": "speaches", "name": "Speaches", "kind": "stt", "protocol": "openai_stt",
        "base_url": "http://127.0.0.1:8000/v1", "model": "whisper-small",
    })
    def fake_stt(req, timeout=None):
        assert "multipart/form-data" in req.headers.get("Content-type", "")
        assert b"RIFFWAV" in req.data
        return _Resp({"text": "你好世界"})
    monkeypatch.setattr("urllib.request.urlopen", fake_stt)
    rstt = local_ai.invoke_service(kind="stt", service_ref="speaches", workdir=str(wd),
                                   audio_path="outputs/n.wav", language="zh")
    assert rstt["text"] == "你好世界"

    # Translate: Ollama translation strips <think>
    local_ai.upsert_service({
        "id": "tr-ol", "name": "Ollama Translate", "kind": "translate", "protocol": "ollama_translate",
        "base_url": "http://127.0.0.1:11434", "model": "qwen3.5:4b",
    })
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=None: _Resp({
        "message": {"content": "<think>internal</think>Good morning"}
    }))
    rtr = local_ai.invoke_service(kind="translate", service_ref="tr-ol", workdir=str(wd),
                                  text="早上好", target_lang="English", output_path="outputs/tr.txt")
    assert rtr["text"] == "Good morning"
    assert (wd / "outputs/tr.txt").read_text(encoding="utf-8") == "Good morning"

    # Custom HTTP (JSON text)
    local_ai.upsert_service({
        "id": "ocr-local", "name": "Local OCR", "kind": "custom", "protocol": "custom_http",
        "base_url": "http://127.0.0.1:9001", "extra": {"endpoint": "/ocr", "method": "POST"},
    })
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=None: _Resp({"text": "OCR RESULT 42"}))
    rc = local_ai.invoke_service(service_ref="ocr-local", workdir=str(wd), prompt="read")
    assert rc["text"] == "OCR RESULT 42"


def test_probe_service_protocols(isolated_cfg, monkeypatch):
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=None: _Resp({"system": {"comfyui_version": "0.3.1"}}))
    r = local_ai.probe_service({"kind": "image", "protocol": "comfyui_image", "base_url": "http://127.0.0.1:8188"})
    assert r["ok"] is True and "0.3.1" in r["detail"]

    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=None: _Resp({"data": [{"id": "kokoro"}]}))
    r2 = local_ai.probe_service({"kind": "tts", "protocol": "openai_tts", "base_url": "http://127.0.0.1:8880/v1"})
    assert r2["ok"] is True and "kokoro" in r2["models"]


# ==================== 3. 文本 AI 大脑编排完整工作流回放 ====================

def test_brain_prompt_and_routing_zero_impact_when_unconfigured(isolated_cfg):
    import platform_profile as pp
    assert local_ai.configured_summary() == ""
    assert A.system_prompt() == A.SYSTEM + "\n" + pp.prompt_block()
    assert "多模态" not in A.route_categories("帮我画一张海报并配音")


def test_brain_orchestrates_multimodal_workflow_end_to_end(isolated_cfg, tmp_path, monkeypatch):
    """整链回放:文本大脑依次调度 list_ai_services → translate_text → generate_image → text_to_speech → finish,
    并验证可在同一任务内按 id 自由切换不同生图引擎。"""
    wd = tmp_path / "wf"; wd.mkdir()
    local_ai.upsert_service({
        "id": "tr-lt", "name": "LibreTranslate", "kind": "translate", "protocol": "libretranslate",
        "base_url": "http://127.0.0.1:5000",
    })
    local_ai.upsert_service({
        "id": "img-fast", "name": "SD Fast", "kind": "image", "protocol": "openai_image",
        "base_url": "http://127.0.0.1:8080/v1", "model": "sd",
    })
    local_ai.upsert_service({
        "id": "img-hq", "name": "Comfy HQ", "kind": "image", "protocol": "openai_image",
        "base_url": "http://127.0.0.1:8081/v1", "model": "flux",
    })
    local_ai.upsert_service({
        "id": "tts-kokoro", "name": "Kokoro", "kind": "tts", "protocol": "openai_tts",
        "base_url": "http://127.0.0.1:8880/v1", "model": "kokoro", "voice": "af_heart",
    })

    # 动态提示出现多模态能力声明,且路由包含"多模态"
    assert "本地多模态AI能力" in A.system_prompt()
    assert "多模态" in A.route_categories("帮我把文案翻译成英文，画一张插画，并配音")

    seen_ports = []
    def fake_http(req, timeout=None):
        u = req.full_url
        seen_ports.append(u)
        if ":5000/translate" in u:
            return _Resp({"translatedText": "A little bird flying over mountains"})
        if ":8081/" in u:
            return _Resp({"data": [{"b64_json": base64.b64encode(PNG_1X1).decode()}]})
        if ":8880/" in u:
            return _Resp(b"AUDIO_MP3", "audio/mpeg")
        raise AssertionError(u)

    monkeypatch.setattr("urllib.request.urlopen", fake_http)
    monkeypatch.setattr(A, "mcp_manifest", lambda *a, **k: {})
    monkeypatch.setattr(A, "_TASK_WORKDIR", str(wd))

    script = [
        ("list_ai_services", {}),
        ("translate_text", {"text": "一只小鸟飞越群山", "target_lang": "en"}),
        ("generate_image", {"prompt": "A little bird flying over mountains",
                            "service": "img-hq", "output_path": "outputs/scene.png"}),
        ("text_to_speech", {"text": "A little bird flying over mountains",
                            "output_path": "outputs/narration.mp3"}),
        ("finish", {"summary": "已完成翻译、生图 outputs/scene.png 和配音 outputs/narration.mp3"}),
    ]
    step = {"i": 0}
    def fake_chat(model, messages, **kw):
        idx = step["i"]
        step["i"] += 1
        if idx < len(script):
            n, a = script[idx]
            return {"message": {"role": "assistant", "content": "", "tool_calls": [
                {"id": f"c{idx}", "type": "function", "function": {"name": n, "arguments": a}}
            ]}}
        return {"message": {"role": "assistant", "content": "done"}}

    monkeypatch.setattr(A, "call_chat", fake_chat)
    msgs = [{"role": "system", "content": A.system_prompt()},
            {"role": "user", "content": "帮我把文案翻译成英文，画一张插画，并配音"}]
    A.agent_loop("qwen3.5:9b", msgs, str(wd), "sess_mm_wf")

    assert (wd / "outputs" / "scene.png").read_bytes() == PNG_1X1
    assert (wd / "outputs" / "narration.mp3").read_bytes() == b"AUDIO_MP3"
    assert any(":8081/" in u for u in seen_ports)   # 明确切换到了非默认的 img-hq


# ==================== 4. WebUI API 实测与 GUI/Skill 接线钉 ====================

def test_webui_ai_services_endpoints_live_server(isolated_cfg, tmp_path, monkeypatch):
    import webui.server as S
    wd = tmp_path / "webwd"; wd.mkdir()
    monkeypatch.setattr(S, "_workdir", lambda: str(wd))
    monkeypatch.setattr(local_ai, "_http_request", lambda url, **kw: (200, "audio/mpeg", b"WEB_MP3"))

    srv = ThreadingHTTPServer(("127.0.0.1", 0), S.Handler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        base = f"http://127.0.0.1:{port}"
        # 1. POST upsert
        req = urllib.request.Request(
            base + "/api/ai_services",
            data=json.dumps({"action": "upsert", "service": {
                "id": "w-tts", "name": "Web Kokoro", "kind": "tts", "protocol": "openai_tts",
                "base_url": "http://127.0.0.1:8880/v1", "api_key": "top-secret",
            }}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        d1 = json.loads(urllib.request.urlopen(req, timeout=5).read())
        assert d1["ok"] is True and d1["services"][0]["has_key"] is True
        assert "top-secret" not in json.dumps(d1)

        # 2. POST run
        req2 = urllib.request.Request(
            base + "/api/ai_services/run",
            data=json.dumps({"kind": "tts", "service": "w-tts", "text": "hello",
                             "output_path": "outputs/demo.mp3"}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        d2 = json.loads(urllib.request.urlopen(req2, timeout=5).read())
        assert d2["ok"] is True and d2["output_path"].endswith("demo.mp3")
        assert d2["preview_url"].startswith("/api/workspace_file?path=")

        # 3. GET workspace_file serves file & blocks traversal
        got = urllib.request.urlopen(base + d2["preview_url"], timeout=5).read()
        assert got == b"WEB_MP3"
        with pytest.raises(urllib.error.HTTPError) as ei:
            urllib.request.urlopen(base + "/api/workspace_file?path=../secret.txt", timeout=5)
        assert ei.value.code == 404
    finally:
        srv.shutdown()
        srv.server_close()


def test_gui_webui_and_skill_wiring_pins(tmp_path):
    gui = open(os.path.join(_HERE, "agent_gui.py"), encoding="utf-8").read()
    html = open(os.path.join(_HERE, "webui", "static", "index.html"), encoding="utf-8").read()
    assert "def open_ai_studio(" in gui and "self.studio_btn" in gui
    assert 'id="studiodlg"' in html and "/api/ai_services/run" in html
    assert "multimodal_workflow" in A.list_skills(str(tmp_path))
