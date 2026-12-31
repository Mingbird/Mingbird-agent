# -*- coding: utf-8 -*-
"""v3.4.1 多模态本地 AI 服务注册表与统一调用引擎。

支持在本地自由切换、直接调用，或由文本大模型（大脑）通过工具编排协同完成复杂工作流：
- image    (生图):   OpenAI 兼容 (/v1/images/generations, sd-server/LocalAI)、
                    ComfyUI (/prompt -> /history -> /view)、
                    SD WebUI / Forge / A1111 (/sdapi/v1/txt2img & img2img)
- video    (生视频): ComfyUI 视频工作流 (Wan2.2 / LTX-Video / HunyuanVideo, 含图生视频)、
                    OpenAI / REST 兼容视频端点 (/v1/videos/generations, 同步/异步轮询)
- tts      (TTS音频): OpenAI 兼容 (/v1/audio/speech: Kokoro-FastAPI/Speaches/CosyVoice/Fish-Speech)、
                    通用 REST JSON TTS (CosyVoice/GPT-SoVITS/IndexTTS 等)
- stt      (STT转写): OpenAI 兼容 (/v1/audio/transcriptions: Speaches/faster-whisper/whisper.cpp)、
                    鸣鸟内置 Sherpa-ONNX (免额外部署, 离线转写 WAV)
- translate(翻译):   LibreTranslate (/translate)、DeepLX (/translate)、
                    本地专用翻译模型 (Ollama / OpenAI 兼容: TranslateGemma/Qwen-MT/HY-MT 等)
- custom   (自定义): 任意本地 HTTP/JSON 或 ComfyUI 自定义工作流 (音乐/OCR/3D/嵌入等)

隐私与网络纪律:
- 所有 HTTP 请求一律经 appconfig.local_open 发送(回环地址自动绕过系统代理)。
- 一键断网模式(offline_mode=True)下:回环本地服务(127.0.0.1/localhost/::1)与内置引擎照常可用,
  非回环远程服务一律拒绝(零出站红线)。
- 绝不向 WebUI 或模型上下文泄漏 api_key。
"""
import base64
import copy
import json
import mimetypes
import os
import random
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

import appconfig

SERVICE_KINDS = ("image", "video", "tts", "stt", "translate", "custom")

KIND_LABELS = {
    "image":     ("生图", "Image"),
    "video":     ("生视频", "Video"),
    "tts":       ("TTS 音频", "TTS Audio"),
    "stt":       ("STT 语音转写", "STT Audio"),
    "translate": ("翻译", "Translate"),
    "custom":    ("自定义 AI", "Custom AI"),
}

PROTOCOL_LABELS = {
    "comfyui_image":    ("ComfyUI 生图", "ComfyUI Image"),
    "openai_image":     ("OpenAI 兼容生图", "OpenAI-compat Image"),
    "a1111_image":      ("SD WebUI / Forge", "SD WebUI / Forge"),
    "comfyui_video":    ("ComfyUI 生视频", "ComfyUI Video"),
    "openai_video":     ("OpenAI 兼容视频", "OpenAI-compat Video"),
    "openai_tts":       ("OpenAI 兼容 TTS", "OpenAI-compat TTS"),
    "rest_tts":         ("自定义 REST TTS", "Custom REST TTS"),
    "openai_stt":       ("OpenAI 兼容 STT", "OpenAI-compat STT"),
    "builtin_sherpa":   ("内置 Sherpa-ONNX", "Built-in Sherpa-ONNX"),
    "libretranslate":   ("LibreTranslate", "LibreTranslate"),
    "deeplx":           ("DeepLX", "DeepLX"),
    "ollama_translate": ("Ollama 翻译模型", "Ollama Translation Model"),
    "openai_translate": ("OpenAI 兼容翻译模型", "OpenAI-compat Translation Model"),
    "custom_http":      ("通用 REST / JSON", "Generic REST / JSON"),
    "comfyui_custom":   ("ComfyUI 自定义工作流", "ComfyUI Custom Workflow"),
}

PROTOCOLS_BY_KIND = {
    "image":     ("comfyui_image", "openai_image", "a1111_image"),
    "video":     ("comfyui_video", "openai_video"),
    "tts":       ("openai_tts", "rest_tts"),
    "stt":       ("openai_stt", "builtin_sherpa"),
    "translate": ("libretranslate", "deeplx", "ollama_translate", "openai_translate"),
    "custom":    ("custom_http", "comfyui_custom"),
}

# 一键预设:覆盖 2026 本地部署生态高频服务端点与协议
SERVICE_PRESETS = [
    # ---- Image ----
    {"preset": "ComfyUI 生图 (8188)", "kind": "image", "protocol": "comfyui_image",
     "name": "ComfyUI Image", "base_url": "http://127.0.0.1:8188",
     "model": "", "timeout": 300},
    {"preset": "sd.cpp sd-server (8080)", "kind": "image", "protocol": "openai_image",
     "name": "sd-server", "base_url": "http://127.0.0.1:8080/v1",
     "model": "sd", "timeout": 300},
    {"preset": "SD WebUI / Forge (7860)", "kind": "image", "protocol": "a1111_image",
     "name": "SD Forge", "base_url": "http://127.0.0.1:7860",
     "model": "", "timeout": 300},
    {"preset": "OpenAI 兼容生图", "kind": "image", "protocol": "openai_image",
     "name": "OpenAI Image", "base_url": "http://127.0.0.1:8000/v1",
     "model": "flux", "timeout": 300},
    # ---- Video ----
    {"preset": "ComfyUI 视频 Wan2.2/LTX/Hunyuan (8188)", "kind": "video", "protocol": "comfyui_video",
     "name": "ComfyUI Video", "base_url": "http://127.0.0.1:8188",
     "model": "", "timeout": 900},
    {"preset": "OpenAI 兼容视频 (/v1/videos)", "kind": "video", "protocol": "openai_video",
     "name": "Local Video API", "base_url": "http://127.0.0.1:8000/v1",
     "model": "wan2.2", "timeout": 900},
    # ---- TTS ----
    {"preset": "Kokoro-FastAPI TTS (8880)", "kind": "tts", "protocol": "openai_tts",
     "name": "Kokoro TTS", "base_url": "http://127.0.0.1:8880/v1",
     "model": "kokoro", "voice": "af_heart", "timeout": 180},
    {"preset": "Speaches TTS (8000)", "kind": "tts", "protocol": "openai_tts",
     "name": "Speaches TTS", "base_url": "http://127.0.0.1:8000/v1",
     "model": "speaches-ai/Kokoro-82M-v1.0-ONNX", "voice": "af_heart", "timeout": 180},
    {"preset": "CosyVoice / Fish-Speech (OpenAI 兼容)", "kind": "tts", "protocol": "openai_tts",
     "name": "CosyVoice TTS", "base_url": "http://127.0.0.1:9880/v1",
     "model": "cosyvoice", "voice": "default", "timeout": 240},
    {"preset": "GPT-SoVITS / 通用 REST TTS", "kind": "tts", "protocol": "rest_tts",
     "name": "Local REST TTS", "base_url": "http://127.0.0.1:9880",
     "model": "", "voice": "default", "timeout": 240,
     "extra": {"endpoint": "/tts", "method": "POST",
               "body_template": '{"text": "{{text}}", "voice": "{{voice}}", "speed": {{speed}}}'}},
    # ---- STT ----
    {"preset": "Speaches / faster-whisper STT (8000)", "kind": "stt", "protocol": "openai_stt",
     "name": "Speaches STT", "base_url": "http://127.0.0.1:8000/v1",
     "model": "Systran/faster-whisper-small", "timeout": 240},
    {"preset": "Whisper.cpp Server (8080)", "kind": "stt", "protocol": "openai_stt",
     "name": "Whisper.cpp", "base_url": "http://127.0.0.1:8080/v1",
     "model": "whisper-1", "timeout": 240},
    {"preset": "鸣鸟内置 Sherpa-ONNX (免服务离线)", "kind": "stt", "protocol": "builtin_sherpa",
     "name": "Built-in Sherpa STT", "base_url": "", "model": "zh", "timeout": 120},
    # ---- Translate ----
    {"preset": "LibreTranslate (5000)", "kind": "translate", "protocol": "libretranslate",
     "name": "LibreTranslate", "base_url": "http://127.0.0.1:5000",
     "model": "", "timeout": 120},
    {"preset": "DeepLX (1188)", "kind": "translate", "protocol": "deeplx",
     "name": "DeepLX", "base_url": "http://127.0.0.1:1188",
     "model": "", "timeout": 120},
    {"preset": "本地翻译模型 (Ollama)", "kind": "translate", "protocol": "ollama_translate",
     "name": "Ollama Translate", "base_url": "http://127.0.0.1:11434",
     "model": "qwen3.5:4b", "timeout": 180},
    {"preset": "本地翻译模型 (OpenAI 兼容)", "kind": "translate", "protocol": "openai_translate",
     "name": "OpenAI Translate", "base_url": "http://127.0.0.1:8080/v1",
     "model": "translategemma", "timeout": 180},
    # ---- Custom ----
    {"preset": "自定义本地 REST / JSON 服务", "kind": "custom", "protocol": "custom_http",
     "name": "Custom Local AI", "base_url": "http://127.0.0.1:8000",
     "model": "", "timeout": 300,
     "extra": {"endpoint": "/generate", "method": "POST",
               "body_template": '{"prompt": "{{prompt}}", "input": "{{input}}"}'}},
    {"preset": "ComfyUI 自定义工作流", "kind": "custom", "protocol": "comfyui_custom",
     "name": "ComfyUI Custom", "base_url": "http://127.0.0.1:8188",
     "model": "", "timeout": 600},
]


class LocalAIError(RuntimeError):
    """本地 AI 服务调用错误(供工具与 UI 展示可读原因)。"""


class OfflineBlockedError(LocalAIError):
    """一键断网模式下阻止访问非回环远程服务。"""


# ==================== 配置归一化与 CRUD ====================

def _slug(text):
    s = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(text or "").strip().lower()).strip("-")
    return s[:36] or ("svc-" + uuid.uuid4().hex[:6])


def normalize_service(raw):
    """把任意输入 dict 归一为标准服务定义;非法返回 None。"""
    if not isinstance(raw, dict):
        return None
    kind = str(raw.get("kind") or "").strip().lower()
    if kind not in SERVICE_KINDS:
        return None
    protos = PROTOCOLS_BY_KIND[kind]
    proto = str(raw.get("protocol") or "").strip().lower()
    if proto not in protos:
        proto = protos[0]
    name = str(raw.get("name") or "").strip() or PROTOCOL_LABELS[proto][0]
    sid = str(raw.get("id") or "").strip() or _slug(f"{kind}-{name}")
    base_url = str(raw.get("base_url") or "").strip().rstrip("/")
    try:
        timeout = max(5, min(int(raw.get("timeout") or 300), 3600))
    except Exception:
        timeout = 300
    extra = raw.get("extra")
    if not isinstance(extra, dict):
        extra = {}
    return {
        "id": sid,
        "name": name,
        "kind": kind,
        "protocol": proto,
        "base_url": base_url,
        "api_key": str(raw.get("api_key") or ""),
        "model": str(raw.get("model") or "").strip(),
        "voice": str(raw.get("voice") or "").strip(),
        "enabled": bool(raw.get("enabled", True)),
        "is_default": bool(raw.get("is_default", False)),
        "timeout": timeout,
        "workflow_path": str(raw.get("workflow_path") or "").strip(),
        "extra": dict(extra),
    }


def list_services(kind=None, enabled_only=False):
    raw = appconfig.load_config().get("ai_services") or []
    out = []
    seen = set()
    for item in raw:
        svc = normalize_service(item)
        if not svc or svc["id"] in seen:
            continue
        seen.add(svc["id"])
        if kind and svc["kind"] != kind:
            continue
        if enabled_only and not svc["enabled"]:
            continue
        out.append(svc)
    return out


def public_service(svc):
    """对外/WebUI/模型安全视图:绝不暴露 api_key 明文。"""
    d = dict(svc)
    d["has_key"] = bool(d.pop("api_key", ""))
    return d


def public_services(kind=None, enabled_only=False):
    return [public_service(s) for s in list_services(kind=kind, enabled_only=enabled_only)]


def save_services(services):
    norm = []
    seen = set()
    for s in services:
        ns = normalize_service(s)
        if ns and ns["id"] not in seen:
            seen.add(ns["id"])
            norm.append(ns)
    # 每个 kind 至多一个 is_default=True;若该 kind 有启用项但无 default,保留用户选择
    default_seen = set()
    for ns in norm:
        if ns["is_default"]:
            if ns["kind"] in default_seen:
                ns["is_default"] = False
            else:
                default_seen.add(ns["kind"])
    cfg = dict(appconfig.load_config())
    cfg["ai_services"] = norm
    appconfig.save_config(cfg)
    return norm


def upsert_service(raw, preserve_key_if_empty=True):
    """新增或按 id 更新一条服务配置;更新时 api_key 留空默认保留原密钥。"""
    svc = normalize_service(raw)
    if not svc:
        raise LocalAIError("无效的 AI 服务配置(kind 必须为 image/video/tts/stt/translate/custom)")
    cur = list_services()
    replaced = False
    out = []
    for old in cur:
        if old["id"] == svc["id"]:
            if preserve_key_if_empty and not svc["api_key"] and old.get("api_key"):
                svc["api_key"] = old["api_key"]
            out.append(svc)
            replaced = True
        else:
            if svc["is_default"] and old["kind"] == svc["kind"]:
                old = dict(old)
                old["is_default"] = False
            out.append(old)
    if not replaced:
        # 该类型尚无任何默认服务时自动设为默认
        if not any(s["kind"] == svc["kind"] and s["is_default"] for s in out):
            svc["is_default"] = True
        out.append(svc)
    save_services(out)
    return svc


def delete_service(svc_id):
    cur = list_services()
    out = [s for s in cur if s["id"] != svc_id]
    changed = len(out) != len(cur)
    if changed:
        save_services(out)
    return changed


def set_default_service(svc_id):
    cur = list_services()
    target = next((s for s in cur if s["id"] == svc_id), None)
    if not target:
        return False
    out = []
    for s in cur:
        ns = dict(s)
        if ns["kind"] == target["kind"]:
            ns["is_default"] = (ns["id"] == svc_id)
        out.append(ns)
    save_services(out)
    return True


def has_any_service(enabled_only=True):
    return bool(list_services(enabled_only=enabled_only))


def is_service_allowed_offline(svc):
    """离线模式下:内置引擎与回环本地服务(127.0.0.1/localhost/::1)允许;远程服务拒绝。"""
    if not appconfig.offline_mode():
        return True
    if svc.get("protocol") == "builtin_sherpa":
        return True
    url = svc.get("base_url") or ""
    return bool(url) and appconfig.is_loopback_url(url)


def configured_summary():
    """供文本大脑动态系统提示使用的单行摘要。无可用服务时返回空串(保证出厂 prefill 零增量)。"""
    svcs = [s for s in list_services(enabled_only=True) if is_service_allowed_offline(s)]
    if not svcs:
        return ""
    by_kind = {}
    for s in svcs:
        tag = s["id"] + ("*" if s["is_default"] else "")
        by_kind.setdefault(s["kind"], []).append(tag)
    parts = [f"{k}=[{','.join(v)}]" for k, v in by_kind.items()]
    return (
        "[本地多模态AI能力(你作为大脑可自主调度协同工作流)] "
        + "; ".join(parts)
        + " — 可调用 list_ai_services / generate_image / generate_video / "
          "text_to_speech / speech_to_text / translate_text / call_ai_service，"
          "并用 run_python/run_bash 串接多步产物。"
    )


def resolve_service(kind=None, service_ref=None):
    """按 service_ref(id 或 name)或 kind 默认项解析可用服务。"""
    svcs = list_services(enabled_only=True)
    if service_ref:
        ref = str(service_ref).strip()
        ref_l = ref.lower()
        for s in svcs:
            if s["id"] == ref or s["id"].lower() == ref_l or s["name"].lower() == ref_l:
                if kind and s["kind"] != kind and s["kind"] != "custom":
                    raise LocalAIError(
                        f"服务 '{s['name']}'({s['id']}) 的类型是 {s['kind']}，不匹配请求的 {kind}")
                return s
        # 显式指定内置 Sherpa STT
        if ref_l in ("builtin_sherpa", "sherpa", "builtin") and kind in (None, "stt"):
            return normalize_service({
                "id": "builtin_sherpa", "name": "Built-in Sherpa STT",
                "kind": "stt", "protocol": "builtin_sherpa", "base_url": "",
                "model": "zh", "enabled": True, "is_default": True,
            })
        avail = ", ".join(f"{s['id']}({s['kind']})" for s in svcs) or "无"
        raise LocalAIError(f"未找到已启用的 AI 服务 '{ref}'。当前已配置: {avail}")
    if not kind:
        raise LocalAIError("请指定 service 或 kind")
    cands = [s for s in svcs if s["kind"] == kind]
    if not cands:
        if kind == "stt":
            return normalize_service({
                "id": "builtin_sherpa", "name": "Built-in Sherpa STT",
                "kind": "stt", "protocol": "builtin_sherpa", "base_url": "",
                "model": "zh", "enabled": True, "is_default": True,
            })
        raise LocalAIError(
            f"尚未配置可用的 {KIND_LABELS[kind][0]}({kind}) 本地 AI 服务。"
            f"请在桌面界面「AI 工坊 → 服务管理」或 config.json 的 ai_services 中添加。")
    for s in cands:
        if s["is_default"]:
            return s
    return cands[0]


# ==================== HTTP 与安全工具 ====================

def _check_egress(svc):
    if not is_service_allowed_offline(svc):
        raise OfflineBlockedError(
            f"断网模式下禁止访问非本机回环 AI 服务: {svc['name']} ({svc['base_url']})"
            "——仅允许 127.0.0.1/localhost/::1 本地服务或内置引擎。")
    if svc["protocol"] != "builtin_sherpa" and not svc.get("base_url"):
        raise LocalAIError(f"服务 '{svc['name']}' 缺少 base_url 地址")


def _headers(svc, content_type="application/json"):
    h = {}
    if content_type:
        h["Content-Type"] = content_type
    if svc.get("api_key"):
        h["Authorization"] = "Bearer " + svc["api_key"]
    extra_h = (svc.get("extra") or {}).get("headers")
    if isinstance(extra_h, dict):
        for k, v in extra_h.items():
            h[str(k)] = str(v)
    return h


def _join_v1(base_url, suffix):
    """兼容 base_url 带或不带 /v1 后缀，拼出规范 OpenAI 路径。"""
    b = base_url.rstrip("/")
    suf = suffix.lstrip("/")
    if suf.startswith("v1/") and (b.endswith("/v1") or "/v1/" in b):
        suf = suf[3:]
    elif not suf.startswith("v1/") and not b.endswith("/v1"):
        suf = "v1/" + suf
    return b + "/" + suf


def _http_request(url, data=None, headers=None, method=None, timeout=120):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with appconfig.local_open(req, timeout=timeout) as resp:
            ctype = str(resp.headers.get("Content-Type", "") or "")
            raw = resp.read()
            return getattr(resp, "status", 200), ctype, raw
    except urllib.error.HTTPError as e:
        err_body = ""
        try:
            err_body = e.read().decode("utf-8", "replace")[:400]
        except Exception:
            pass
        raise LocalAIError(f"HTTP {e.code} ({url}): {err_body or e.reason}")
    except urllib.error.URLError as e:
        raise LocalAIError(f"无法连接本地 AI 服务 ({url}): {e.reason}")
    except Exception as e:
        raise LocalAIError(f"请求失败 ({url}): {type(e).__name__}: {e}")


def _encode_multipart(fields, files):
    """纯 stdlib 构造 multipart/form-data (用于 STT 音频上传与 ComfyUI 图片上传)。"""
    boundary = "----MingbirdForm" + uuid.uuid4().hex
    parts = []
    for k, v in (fields or {}).items():
        if v is None or v == "":
            continue
        parts.append(f"--{boundary}\r\n".encode("ascii"))
        parts.append(f'Content-Disposition: form-data; name="{k}"\r\n\r\n'.encode("utf-8"))
        parts.append(str(v).encode("utf-8") + b"\r\n")
    for field_name, filename, content_bytes, mime in (files or []):
        mime = mime or mimetypes.guess_type(filename)[0] or "application/octet-stream"
        parts.append(f"--{boundary}\r\n".encode("ascii"))
        parts.append((
            f'Content-Disposition: form-data; name="{field_name}"; '
            f'filename="{os.path.basename(filename)}"\r\n'
            f"Content-Type: {mime}\r\n\r\n"
        ).encode("utf-8"))
        parts.append(content_bytes + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode("ascii"))
    return f"multipart/form-data; boundary={boundary}", b"".join(parts)


def _resolve_output_path(workdir, output_path, default_prefix, default_ext):
    """把输出路径落到工作目录内,返回 (abs_path, rel_path)。防止目录逃逸。"""
    wd = os.path.abspath(workdir or os.getcwd())
    if not output_path:
        ts = time.strftime("%Y%m%d_%H%M%S")
        output_path = os.path.join("outputs", f"{default_prefix}_{ts}_{uuid.uuid4().hex[:4]}{default_ext}")
    if os.path.isabs(output_path):
        abs_p = os.path.abspath(output_path)
    else:
        abs_p = os.path.abspath(os.path.join(wd, output_path))
    wd_n = os.path.normcase(wd)
    ap_n = os.path.normcase(abs_p)
    if ap_n != wd_n and not ap_n.startswith(wd_n + os.sep):
        raise LocalAIError(f"输出路径必须位于工作目录内: {output_path} (工作目录: {wd})")
    os.makedirs(os.path.dirname(abs_p), exist_ok=True)
    return abs_p, os.path.relpath(abs_p, wd)


def _resolve_input_file(workdir, path):
    if not path:
        return None
    if os.path.isabs(path) and os.path.isfile(path):
        return path
    p = os.path.join(os.path.abspath(workdir or os.getcwd()), path)
    if os.path.isfile(p):
        return p
    raise LocalAIError(f"找不到输入文件: {path}")


def _save_b64_or_url(item, abs_out, svc, timeout=120):
    """兼容 base64 字符串(含可选 data: URI)或 URL 下载落盘。"""
    if isinstance(item, dict):
        if item.get("b64_json"):
            raw = base64.b64decode(item["b64_json"])
            open(abs_out, "wb").write(raw)
            return len(raw)
        if item.get("url"):
            u = str(item["url"])
            if u.startswith("/"):
                # 相对路径按服务根补齐
                parsed = urllib.parse.urlsplit(svc["base_url"])
                u = f"{parsed.scheme}://{parsed.netloc}{u}"
            if appconfig.offline_mode() and not appconfig.is_loopback_url(u):
                raise OfflineBlockedError(f"断网模式拒绝下载非本机媒体 URL: {u}")
            _, _, raw = _http_request(u, headers=_headers(svc, content_type=None), timeout=timeout)
            open(abs_out, "wb").write(raw)
            return len(raw)
    if isinstance(item, str):
        s = item.strip()
        if s.startswith("data:") and "," in s:
            s = s.split(",", 1)[1]
        raw = base64.b64decode(s)
        open(abs_out, "wb").write(raw)
        return len(raw)
    raise LocalAIError("服务端未返回可保存的媒体内容(缺少 b64_json 或 url)")


# ==================== 连通性探测 ====================

def probe_service(svc_or_id, timeout=4):
    """探测本地 AI 服务是否在线。返回 {"ok", "status", "detail", "models"}。"""
    if isinstance(svc_or_id, str):
        try:
            svc = resolve_service(service_ref=svc_or_id)
        except LocalAIError as e:
            return {"ok": False, "status": "missing", "detail": str(e), "models": []}
    else:
        svc = normalize_service(svc_or_id)
        if not svc:
            return {"ok": False, "status": "invalid", "detail": "无效配置", "models": []}

    proto = svc["protocol"]
    if proto == "builtin_sherpa":
        try:
            import voice_input as V
            found = [lang for lang in ("zh", "en") if V._stt_model_dir(lang)]
            if found:
                return {"ok": True, "status": "online",
                        "detail": f"内置 Sherpa-ONNX 可用 ({'/'.join(found)})",
                        "models": found}
            return {"ok": False, "status": "no_model",
                    "detail": "未找到内置 stt 模型目录", "models": []}
        except Exception as e:
            return {"ok": False, "status": "error", "detail": str(e), "models": []}

    try:
        _check_egress(svc)
    except LocalAIError as e:
        return {"ok": False, "status": "blocked", "detail": str(e), "models": []}

    base = svc["base_url"]
    hdrs = _headers(svc, content_type=None)
    try:
        if proto.startswith("comfyui_"):
            _, _, raw = _http_request(base + "/system_stats", headers=hdrs, timeout=timeout)
            d = json.loads(raw.decode("utf-8", "replace"))
            ver = (d.get("system") or {}).get("comfyui_version") or "ready"
            return {"ok": True, "status": "online", "detail": f"ComfyUI {ver}", "models": []}
        if proto == "a1111_image":
            _, _, raw = _http_request(base + "/sdapi/v1/sd-models", headers=hdrs, timeout=timeout)
            arr = json.loads(raw.decode("utf-8", "replace"))
            models = [x.get("title") or x.get("model_name") for x in (arr or []) if isinstance(x, dict)]
            return {"ok": True, "status": "online",
                    "detail": f"SD WebUI/Forge ({len(models)} 模型)", "models": models[:30]}
        if proto in ("openai_image", "openai_video", "openai_tts", "openai_stt", "openai_translate"):
            _, _, raw = _http_request(_join_v1(base, "models"), headers=hdrs, timeout=timeout)
            d = json.loads(raw.decode("utf-8", "replace"))
            models = [x.get("id") for x in (d.get("data") or []) if isinstance(x, dict) and x.get("id")]
            return {"ok": True, "status": "online",
                    "detail": f"OpenAI 兼容就绪 ({len(models)} 模型)", "models": models[:30]}
        if proto == "libretranslate":
            _, _, raw = _http_request(base + "/languages", headers=hdrs, timeout=timeout)
            arr = json.loads(raw.decode("utf-8", "replace"))
            langs = [x.get("code") for x in (arr or []) if isinstance(x, dict) and x.get("code")]
            return {"ok": True, "status": "online",
                    "detail": f"LibreTranslate ({len(langs)} 语种)", "models": langs[:30]}
        if proto == "ollama_translate":
            _, _, raw = _http_request(base + "/api/tags", headers=hdrs, timeout=timeout)
            d = json.loads(raw.decode("utf-8", "replace"))
            models = [x.get("name") for x in (d.get("models") or []) if isinstance(x, dict) and x.get("name")]
            return {"ok": True, "status": "online",
                    "detail": f"Ollama 就绪 ({len(models)} 模型)", "models": models[:30]}
        # deeplx / rest_tts / custom_http: 探测根路径, 收到 HTTP 响应即表明端口存活
        req = urllib.request.Request(base + "/", headers=hdrs, method="GET")
        try:
            with appconfig.local_open(req, timeout=timeout) as resp:
                return {"ok": True, "status": "online",
                        "detail": f"HTTP {getattr(resp, 'status', 200)} 可达", "models": []}
        except urllib.error.HTTPError as he:
            if he.code < 500:
                return {"ok": True, "status": "online",
                        "detail": f"端口可达 (HTTP {he.code})", "models": []}
            return {"ok": False, "status": "error", "detail": f"HTTP {he.code}", "models": []}
    except Exception as e:
        return {"ok": False, "status": "offline", "detail": str(e)[:180], "models": []}


# ==================== ComfyUI 工作流模板与执行器 ====================

def _default_comfyui_image_workflow(prompt, negative_prompt, width, height, steps, seed, model):
    """未指定自定义工作流时的内置最小标准 ComfyUI txt2img API 图(SD1.5/SDXL 通用骨架)。"""
    return {
        "3": {
            "class_type": "KSampler",
            "inputs": {
                "seed": seed, "steps": steps, "cfg": 7.0,
                "sampler_name": "euler", "scheduler": "normal", "denoise": 1.0,
                "model": ["4", 0], "positive": ["6", 0], "negative": ["7", 0],
                "latent_image": ["5", 0],
            },
        },
        "4": {
            "class_type": "CheckpointLoaderSimple",
            "inputs": {"ckpt_name": model or "v1-5-pruned-emaonly.safetensors"},
        },
        "5": {
            "class_type": "EmptyLatentImage",
            "inputs": {"width": width, "height": height, "batch_size": 1},
        },
        "6": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": prompt, "clip": ["4", 1]},
        },
        "7": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": negative_prompt or "", "clip": ["4", 1]},
        },
        "8": {
            "class_type": "VAEDecode",
            "inputs": {"samples": ["3", 0], "vae": ["4", 2]},
        },
        "9": {
            "class_type": "SaveImage",
            "inputs": {"filename_prefix": "mingbird", "images": ["8", 0]},
        },
    }


def _replace_placeholders(obj, mapping):
    """递归替换 JSON 结构中的 {{key}} 占位符(整数占位符整体命中时保持数值类型)。"""
    if isinstance(obj, str):
        for k, v in mapping.items():
            tok = "{{" + k + "}}"
            if obj == tok and isinstance(v, (int, float, bool)):
                return v
            if tok in obj:
                obj = obj.replace(tok, "" if v is None else str(v))
        return obj
    if isinstance(obj, list):
        return [_replace_placeholders(x, mapping) for x in obj]
    if isinstance(obj, dict):
        return {k: _replace_placeholders(v, mapping) for k, v in obj.items()}
    return obj


def _comfyui_auto_inject(wf, prompt, negative_prompt, width, height, steps, seed,
                         uploaded_image=None, frames=None, fps=None):
    """用户直接导出 ComfyUI API JSON(无 {{prompt}} 占位符)时,按节点类型智能注入参数。"""
    wf = copy.deepcopy(wf)
    raw_dump = json.dumps(wf, ensure_ascii=False)
    has_placeholder = "{{" in raw_dump
    mapping = {
        "prompt": prompt or "",
        "negative_prompt": negative_prompt or "",
        "width": width,
        "height": height,
        "steps": steps,
        "seed": seed,
        "image": uploaded_image or "",
        "frames": frames or 49,
        "fps": fps or 16,
    }
    if has_placeholder:
        return _replace_placeholders(wf, mapping)

    # 启发式找正/负提示词节点(通过 KSampler 等节点的 positive/negative 引用定位)
    pos_ids, neg_ids = set(), set()
    for nid, node in wf.items():
        if not isinstance(node, dict):
            continue
        inp = node.get("inputs") or {}
        if isinstance(inp.get("positive"), list) and inp["positive"]:
            pos_ids.add(str(inp["positive"][0]))
        if isinstance(inp.get("negative"), list) and inp["negative"]:
            neg_ids.add(str(inp["negative"][0]))

    text_nodes = [
        nid for nid, node in wf.items()
        if isinstance(node, dict) and "CLIPTextEncode" in str(node.get("class_type", ""))
    ]
    if not pos_ids and text_nodes:
        pos_ids.add(text_nodes[0])
    if not neg_ids and len(text_nodes) >= 2:
        neg_ids.add(text_nodes[1])

    for nid, node in wf.items():
        if not isinstance(node, dict):
            continue
        ctype = str(node.get("class_type", ""))
        inp = node.get("inputs")
        if not isinstance(inp, dict):
            continue
        if prompt is not None and str(nid) in pos_ids and "text" in inp:
            inp["text"] = prompt
        elif negative_prompt and str(nid) in neg_ids and "text" in inp:
            inp["text"] = negative_prompt
        if "Sampler" in ctype:
            if "seed" in inp and seed is not None:
                inp["seed"] = seed
            if "noise_seed" in inp and seed is not None:
                inp["noise_seed"] = seed
            if "steps" in inp and steps:
                inp["steps"] = steps
        if ("Latent" in ctype or "Video" in ctype) and ("width" in inp or "height" in inp):
            if width and "width" in inp:
                inp["width"] = width
            if height and "height" in inp:
                inp["height"] = height
            if frames and "length" in inp:
                inp["length"] = frames
        if uploaded_image and ctype == "LoadImage" and "image" in inp:
            inp["image"] = uploaded_image
        if fps and "frame_rate" in inp:
            inp["frame_rate"] = fps
    return wf


def _comfyui_upload_image(svc, local_path):
    data = open(local_path, "rb").read()
    ctype, body = _encode_multipart(
        {"overwrite": "true"},
        [("image", os.path.basename(local_path), data, None)],
    )
    hdrs = _headers(svc, content_type=ctype)
    _, _, raw = _http_request(svc["base_url"] + "/upload/image", data=body,
                              headers=hdrs, method="POST", timeout=60)
    d = json.loads(raw.decode("utf-8", "replace"))
    return d.get("name") or os.path.basename(local_path)


def _exec_comfyui(svc, workdir, params):
    prompt = str(params.get("prompt") or params.get("input_text") or "").strip()
    negative_prompt = str(params.get("negative_prompt") or "")
    width = int(params.get("width") or (832 if svc["kind"] == "video" else 1024))
    height = int(params.get("height") or (480 if svc["kind"] == "video" else 1024))
    steps = int(params.get("steps") or 20)
    seed = int(params["seed"]) if params.get("seed") is not None else random.randint(1, 2**31 - 1)
    frames = int(params["frames"]) if params.get("frames") else None
    fps = int(params["fps"]) if params.get("fps") else None

    wf_src = None
    wf_path = params.get("workflow_path") or svc.get("workflow_path")
    if wf_path:
        if not os.path.isfile(wf_path):
            raise LocalAIError(f"找不到 ComfyUI 工作流 JSON 文件: {wf_path}")
        wf_src = json.load(open(wf_path, encoding="utf-8"))
    elif isinstance((svc.get("extra") or {}).get("workflow"), dict):
        wf_src = svc["extra"]["workflow"]
    elif svc["kind"] == "image":
        wf_src = _default_comfyui_image_workflow(
            prompt, negative_prompt, width, height, steps, seed, svc.get("model") or "")
    else:
        raise LocalAIError(
            f"ComfyUI {svc['kind']} 服务 '{svc['name']}' 需要导入 ComfyUI API 格式工作流 JSON"
            "（在 ComfyUI 开启 Dev mode → Save (API Format)，然后在服务管理中指定工作流路径）。"
        )

    uploaded = None
    in_img = params.get("image_path") or params.get("input_file")
    if in_img:
        real_in = _resolve_input_file(workdir, in_img)
        uploaded = _comfyui_upload_image(svc, real_in)

    wf = _comfyui_auto_inject(
        wf_src, prompt, negative_prompt, width, height, steps, seed,
        uploaded_image=uploaded, frames=frames, fps=fps)

    client_id = "mingbird-" + uuid.uuid4().hex[:8]
    payload = json.dumps({"prompt": wf, "client_id": client_id}, ensure_ascii=False).encode("utf-8")
    _, _, raw = _http_request(
        svc["base_url"] + "/prompt", data=payload,
        headers=_headers(svc), method="POST", timeout=60)
    queued = json.loads(raw.decode("utf-8", "replace"))
    prompt_id = queued.get("prompt_id")
    if not prompt_id:
        raise LocalAIError(f"ComfyUI 队列提交失败: {queued}")

    # 轮询 /history/{prompt_id}
    timeout = int(params.get("timeout") or svc.get("timeout") or 300)
    poll_interval = float((svc.get("extra") or {}).get("poll_interval") or 1.0)
    deadline = time.time() + timeout
    entry = None
    while time.time() < deadline:
        _, _, hraw = _http_request(
            svc["base_url"] + "/history/" + urllib.parse.quote(str(prompt_id)),
            headers=_headers(svc, content_type=None), timeout=30)
        hist = json.loads(hraw.decode("utf-8", "replace"))
        if prompt_id in hist:
            entry = hist[prompt_id]
            st = entry.get("status") or {}
            if st.get("status_str") == "error":
                raise LocalAIError(f"ComfyUI 执行报错: {json.dumps(st, ensure_ascii=False)[:300]}")
            if st.get("completed", True) or entry.get("outputs"):
                break
        time.sleep(poll_interval)
    if not entry:
        raise LocalAIError(f"ComfyUI 任务超时 ({timeout}s), prompt_id={prompt_id}")

    # 提取全部输出文件(优先 videos/gifs/images/audio)
    outputs = entry.get("outputs") or {}
    artifacts = []
    for _nid, node_out in outputs.items():
        if not isinstance(node_out, dict):
            continue
        for key in ("videos", "gifs", "images", "audio"):
            for item in (node_out.get(key) or []):
                if isinstance(item, dict) and item.get("filename"):
                    artifacts.append(item)
    if not artifacts:
        raise LocalAIError(f"ComfyUI 任务完成但未产生媒体输出 (prompt_id={prompt_id})")

    first = artifacts[0]
    ext = os.path.splitext(first["filename"])[1] or (".mp4" if svc["kind"] == "video" else ".png")
    abs_out, rel_out = _resolve_output_path(
        workdir, params.get("output_path"), f"comfy_{svc['kind']}", ext)
    saved_files = []
    for idx, art in enumerate(artifacts):
        q = urllib.parse.urlencode({
            "filename": art["filename"],
            "subfolder": art.get("subfolder", ""),
            "type": art.get("type", "output"),
        })
        _, _, fbytes = _http_request(
            svc["base_url"] + "/view?" + q,
            headers=_headers(svc, content_type=None), timeout=120)
        if idx == 0:
            dst_abs, dst_rel = abs_out, rel_out
        else:
            stem, _e = os.path.splitext(abs_out)
            aext = os.path.splitext(art["filename"])[1] or ext
            dst_abs = f"{stem}_{idx + 1}{aext}"
            dst_rel = os.path.relpath(dst_abs, os.path.abspath(workdir or os.getcwd()))
        open(dst_abs, "wb").write(fbytes)
        saved_files.append(dst_rel)

    return {
        "ok": True, "kind": svc["kind"],
        "service_id": svc["id"], "service_name": svc["name"],
        "output_path": saved_files[0], "files": saved_files,
        "text": "", "meta": {"prompt_id": prompt_id, "seed": seed, "count": len(saved_files)},
    }


# ==================== Image: OpenAI & A1111/Forge ====================

def _exec_openai_image(svc, workdir, params):
    prompt = str(params.get("prompt") or "").strip()
    if not prompt:
        raise LocalAIError("生图需要非空 prompt")
    w = int(params.get("width") or 1024)
    h = int(params.get("height") or 1024)
    body = {
        "prompt": prompt,
        "n": int(params.get("n") or 1),
        "size": str(params.get("size") or f"{w}x{h}"),
        "response_format": "b64_json",
    }
    model = params.get("model") or svc.get("model")
    if model:
        body["model"] = model
    if params.get("negative_prompt"):
        body["negative_prompt"] = str(params["negative_prompt"])
    if params.get("steps"):
        body["steps"] = int(params["steps"])
    if params.get("seed") is not None:
        body["seed"] = int(params["seed"])
    url = _join_v1(svc["base_url"], "images/generations")
    _, _, raw = _http_request(
        url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers=_headers(svc), method="POST",
        timeout=int(params.get("timeout") or svc.get("timeout") or 300))
    d = json.loads(raw.decode("utf-8", "replace"))
    items = d.get("data") or []
    if not items:
        raise LocalAIError(f"生图接口未返回 data: {str(d)[:200]}")
    abs_out, rel_out = _resolve_output_path(workdir, params.get("output_path"), "image", ".png")
    saved = []
    for idx, it in enumerate(items):
        if idx == 0:
            da, dr = abs_out, rel_out
        else:
            stem, ext = os.path.splitext(abs_out)
            da = f"{stem}_{idx + 1}{ext or '.png'}"
            dr = os.path.relpath(da, os.path.abspath(workdir or os.getcwd()))
        _save_b64_or_url(it, da, svc, timeout=120)
        saved.append(dr)
    return {
        "ok": True, "kind": "image",
        "service_id": svc["id"], "service_name": svc["name"],
        "output_path": saved[0], "files": saved,
        "text": str(items[0].get("revised_prompt") or ""),
        "meta": {"size": body["size"], "count": len(saved)},
    }


def _exec_a1111_image(svc, workdir, params):
    prompt = str(params.get("prompt") or "").strip()
    if not prompt:
        raise LocalAIError("生图需要非空 prompt")
    body = {
        "prompt": prompt,
        "negative_prompt": str(params.get("negative_prompt") or ""),
        "width": int(params.get("width") or 1024),
        "height": int(params.get("height") or 1024),
        "steps": int(params.get("steps") or 20),
        "cfg_scale": float(params.get("cfg_scale") or 7.0),
        "seed": int(params["seed"]) if params.get("seed") is not None else -1,
    }
    endpoint = "/sdapi/v1/txt2img"
    in_img = params.get("image_path") or params.get("input_file")
    if in_img:
        real_in = _resolve_input_file(workdir, in_img)
        body["init_images"] = [base64.b64encode(open(real_in, "rb").read()).decode("ascii")]
        body["denoising_strength"] = float(params.get("denoising_strength") or 0.65)
        endpoint = "/sdapi/v1/img2img"
    _, _, raw = _http_request(
        svc["base_url"] + endpoint,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers=_headers(svc), method="POST",
        timeout=int(params.get("timeout") or svc.get("timeout") or 300))
    d = json.loads(raw.decode("utf-8", "replace"))
    imgs = d.get("images") or []
    if not imgs:
        raise LocalAIError(f"SD WebUI/Forge 未返回图片: {str(d)[:200]}")
    abs_out, rel_out = _resolve_output_path(workdir, params.get("output_path"), "image", ".png")
    _save_b64_or_url(imgs[0], abs_out, svc)
    return {
        "ok": True, "kind": "image",
        "service_id": svc["id"], "service_name": svc["name"],
        "output_path": rel_out, "files": [rel_out],
        "text": "", "meta": {"width": body["width"], "height": body["height"], "steps": body["steps"]},
    }


# ==================== Video: OpenAI / REST ====================

def _exec_openai_video(svc, workdir, params):
    prompt = str(params.get("prompt") or "").strip()
    if not prompt:
        raise LocalAIError("生视频需要非空 prompt")
    body = {"prompt": prompt}
    model = params.get("model") or svc.get("model")
    if model:
        body["model"] = model
    if params.get("duration"):
        body["duration"] = int(params["duration"])
    if params.get("width") and params.get("height"):
        body["size"] = f"{int(params['width'])}x{int(params['height'])}"
    if params.get("fps"):
        body["fps"] = int(params["fps"])
    if params.get("seed") is not None:
        body["seed"] = int(params["seed"])
    in_img = params.get("image_path") or params.get("input_file")
    if in_img:
        real_in = _resolve_input_file(workdir, in_img)
        body["image_b64"] = base64.b64encode(open(real_in, "rb").read()).decode("ascii")
    ep = (svc.get("extra") or {}).get("endpoint") or "videos/generations"
    url = (svc["base_url"] + ep) if ep.startswith("/") else _join_v1(svc["base_url"], ep)
    timeout = int(params.get("timeout") or svc.get("timeout") or 900)
    _, ctype, raw = _http_request(
        url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers=_headers(svc), method="POST", timeout=timeout)
    abs_out, rel_out = _resolve_output_path(workdir, params.get("output_path"), "video", ".mp4")
    if "video/" in ctype.lower() or "octet-stream" in ctype.lower():
        open(abs_out, "wb").write(raw)
        return {
            "ok": True, "kind": "video",
            "service_id": svc["id"], "service_name": svc["name"],
            "output_path": rel_out, "files": [rel_out],
            "text": "", "meta": {"bytes": len(raw)},
        }
    d = json.loads(raw.decode("utf-8", "replace"))
    # 同步 data 形态
    if d.get("data"):
        _save_b64_or_url(d["data"][0], abs_out, svc, timeout=timeout)
        return {
            "ok": True, "kind": "video",
            "service_id": svc["id"], "service_name": svc["name"],
            "output_path": rel_out, "files": [rel_out],
            "text": "", "meta": {},
        }
    if d.get("url") or d.get("b64_json"):
        _save_b64_or_url(d, abs_out, svc, timeout=timeout)
        return {
            "ok": True, "kind": "video",
            "service_id": svc["id"], "service_name": svc["name"],
            "output_path": rel_out, "files": [rel_out],
            "text": "", "meta": {},
        }
    # 异步任务轮询形态(OpenAI Videos API: id -> GET /v1/videos/{id})
    job_id = d.get("id") or d.get("task_id")
    if not job_id:
        raise LocalAIError(f"视频生成接口返回未识别格式: {str(d)[:240]}")
    poll_interval = float((svc.get("extra") or {}).get("poll_interval") or 2.0)
    status_base = _join_v1(svc["base_url"], f"videos/{job_id}")
    deadline = time.time() + timeout
    cur = d
    while time.time() < deadline:
        st = str(cur.get("status") or "").lower()
        if st in ("completed", "succeeded", "done"):
            break
        if st in ("failed", "error", "cancelled"):
            raise LocalAIError(f"视频生成任务失败: {cur.get('error') or cur}")
        time.sleep(poll_interval)
        _, _, sraw = _http_request(status_base, headers=_headers(svc, content_type=None), timeout=60)
        cur = json.loads(sraw.decode("utf-8", "replace"))
    if cur.get("data"):
        _save_b64_or_url(cur["data"][0], abs_out, svc, timeout=timeout)
    elif cur.get("url") or cur.get("b64_json"):
        _save_b64_or_url(cur, abs_out, svc, timeout=timeout)
    else:
        # OpenAI /v1/videos/{id}/content 二进制拉取
        _, _, vbytes = _http_request(
            status_base + "/content", headers=_headers(svc, content_type=None), timeout=timeout)
        open(abs_out, "wb").write(vbytes)
    return {
        "ok": True, "kind": "video",
        "service_id": svc["id"], "service_name": svc["name"],
        "output_path": rel_out, "files": [rel_out],
        "text": "", "meta": {"job_id": job_id},
    }


# ==================== TTS: OpenAI & Custom REST ====================

def _exec_openai_tts(svc, workdir, params):
    text = str(params.get("text") or params.get("input") or params.get("prompt") or "").strip()
    if not text:
        raise LocalAIError("TTS 合成需要非空 text")
    fmt = str(params.get("format") or params.get("response_format") or "mp3").strip().lower().lstrip(".")
    if fmt not in ("mp3", "wav", "opus", "flac", "aac", "pcm"):
        fmt = "mp3"
    body = {
        "model": params.get("model") or svc.get("model") or "tts-1",
        "input": text,
        "voice": params.get("voice") or svc.get("voice") or "alloy",
        "response_format": fmt,
    }
    if params.get("speed") is not None:
        body["speed"] = float(params["speed"])
    url = _join_v1(svc["base_url"], "audio/speech")
    _, _, raw = _http_request(
        url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers=_headers(svc), method="POST",
        timeout=int(params.get("timeout") or svc.get("timeout") or 180))
    if not raw:
        raise LocalAIError("TTS 服务返回空音频")
    abs_out, rel_out = _resolve_output_path(workdir, params.get("output_path"), "speech", f".{fmt}")
    open(abs_out, "wb").write(raw)
    return {
        "ok": True, "kind": "tts",
        "service_id": svc["id"], "service_name": svc["name"],
        "output_path": rel_out, "files": [rel_out],
        "text": "", "meta": {"bytes": len(raw), "voice": body["voice"], "format": fmt},
    }


def _exec_rest_tts(svc, workdir, params):
    text = str(params.get("text") or params.get("input") or params.get("prompt") or "").strip()
    if not text:
        raise LocalAIError("TTS 合成需要非空 text")
    extra = svc.get("extra") or {}
    ep = str(extra.get("endpoint") or "/tts")
    method = str(extra.get("method") or "POST").upper()
    fmt = str(params.get("format") or "wav").strip().lower().lstrip(".")
    voice = str(params.get("voice") or svc.get("voice") or "default")
    speed = float(params.get("speed") or 1.0)
    tpl_raw = extra.get("body_template")
    if isinstance(tpl_raw, str) and tpl_raw.strip():
        try:
            body_obj = _replace_placeholders(json.loads(tpl_raw), {
                "text": text, "input": text, "voice": voice, "speed": speed,
                "format": fmt, "model": params.get("model") or svc.get("model") or "",
            })
        except Exception:
            body_obj = {"text": text, "voice": voice, "speed": speed, "format": fmt}
    else:
        body_obj = {"text": text, "voice": voice, "speed": speed, "format": fmt}
    url = svc["base_url"] + (ep if ep.startswith("/") else "/" + ep)
    data = json.dumps(body_obj, ensure_ascii=False).encode("utf-8") if method != "GET" else None
    if method == "GET":
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(body_obj)
    _, ctype, raw = _http_request(
        url, data=data, headers=_headers(svc, "application/json" if data else None),
        method=method, timeout=int(params.get("timeout") or svc.get("timeout") or 240))
    abs_out, rel_out = _resolve_output_path(workdir, params.get("output_path"), "speech", f".{fmt}")
    if "json" in ctype.lower():
        d = json.loads(raw.decode("utf-8", "replace"))
        _save_b64_or_url(d.get("audio") or d, abs_out, svc)
    else:
        open(abs_out, "wb").write(raw)
    return {
        "ok": True, "kind": "tts",
        "service_id": svc["id"], "service_name": svc["name"],
        "output_path": rel_out, "files": [rel_out],
        "text": "", "meta": {"bytes": os.path.getsize(abs_out), "voice": voice, "format": fmt},
    }


# ==================== STT: OpenAI & Built-in Sherpa ====================

def _exec_openai_stt(svc, workdir, params):
    ap = params.get("audio_path") or params.get("input_file") or params.get("path")
    real = _resolve_input_file(workdir, ap)
    audio_bytes = open(real, "rb").read()
    fields = {
        "model": params.get("model") or svc.get("model") or "whisper-1",
        "response_format": "json",
    }
    if params.get("language"):
        fields["language"] = str(params["language"])
    if params.get("prompt"):
        fields["prompt"] = str(params["prompt"])
    ctype, body = _encode_multipart(fields, [("file", os.path.basename(real), audio_bytes, None)])
    url = _join_v1(svc["base_url"], "audio/transcriptions")
    _, rctype, raw = _http_request(
        url, data=body, headers=_headers(svc, content_type=ctype),
        method="POST", timeout=int(params.get("timeout") or svc.get("timeout") or 240))
    if "json" in rctype.lower():
        d = json.loads(raw.decode("utf-8", "replace"))
        txt = str(d.get("text") or "")
    else:
        txt = raw.decode("utf-8", "replace").strip()
    return {
        "ok": True, "kind": "stt",
        "service_id": svc["id"], "service_name": svc["name"],
        "output_path": "", "files": [],
        "text": txt, "meta": {"audio_path": ap},
    }


def _exec_builtin_sherpa(svc, workdir, params):
    ap = params.get("audio_path") or params.get("input_file") or params.get("path")
    real = _resolve_input_file(workdir, ap)
    lang = str(params.get("language") or svc.get("model") or "zh").strip().lower()
    if lang.startswith("en"):
        lang = "en"
    else:
        lang = "zh"
    try:
        import voice_input as V
        import sherpa_onnx
        import soundfile as sf
        import numpy as np
    except Exception as e:
        raise LocalAIError(f"内置 Sherpa-ONNX 依赖不可用: {e}")
    mdir = V._stt_model_dir(lang) or V._stt_model_dir("zh") or V._stt_model_dir("en")
    if not mdir:
        raise LocalAIError("未找到内置 Sherpa-ONNX 语音模型目录(stt/)")
    files = V._stt_files(mdir)
    if not files:
        raise LocalAIError(f"内置语音模型文件不完整: {mdir}")
    try:
        samples, sr = sf.read(real, dtype="float32")
    except Exception as e:
        raise LocalAIError(f"内置 Sherpa-ONNX 读取音频失败(请提供 WAV/FLAC 或配置 Whisper 服务): {e}")
    if samples.ndim > 1:
        samples = samples.mean(axis=1)
    if sr != 16000 and len(samples) > 0:
        n_new = int(round(len(samples) * 16000.0 / sr))
        samples = np.interp(
            np.linspace(0, len(samples) - 1, n_new),
            np.arange(len(samples)), samples
        ).astype("float32")
        sr = 16000
    rec = sherpa_onnx.OnlineRecognizer.from_transducer(
        tokens=files["tokens"], encoder=files["encoder"],
        decoder=files["decoder"], joiner=files["joiner"],
        num_threads=2, sample_rate=16000, feature_dim=80,
    )
    stream = rec.create_stream()
    stream.accept_waveform(sr, samples)
    tail = np.zeros(int(sr * 0.5), dtype="float32")
    stream.accept_waveform(sr, tail)
    stream.input_finished()
    while rec.is_ready(stream):
        rec.decode_stream(stream)
    txt = rec.get_result(stream).strip()
    return {
        "ok": True, "kind": "stt",
        "service_id": svc["id"], "service_name": svc["name"],
        "output_path": "", "files": [],
        "text": txt, "meta": {"engine": "sherpa-onnx", "language": lang},
    }


# ==================== Translate ====================

def _exec_libretranslate(svc, workdir, params):
    text = str(params.get("text") or params.get("input_text") or params.get("prompt") or "").strip()
    target = str(params.get("target_lang") or params.get("target") or "en").strip()
    source = str(params.get("source_lang") or params.get("source") or "auto").strip()
    if not text:
        raise LocalAIError("翻译需要非空 text")
    body = {"q": text, "source": source, "target": target, "format": "text"}
    if svc.get("api_key"):
        body["api_key"] = svc["api_key"]
    _, _, raw = _http_request(
        svc["base_url"] + "/translate",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers=_headers(svc), method="POST",
        timeout=int(params.get("timeout") or svc.get("timeout") or 120))
    d = json.loads(raw.decode("utf-8", "replace"))
    out_txt = str(d.get("translatedText") or "")
    return {
        "ok": True, "kind": "translate",
        "service_id": svc["id"], "service_name": svc["name"],
        "output_path": "", "files": [],
        "text": out_txt, "meta": {"source": source, "target": target},
    }


def _exec_deeplx(svc, workdir, params):
    text = str(params.get("text") or params.get("input_text") or params.get("prompt") or "").strip()
    target = str(params.get("target_lang") or params.get("target") or "EN").strip().upper()
    source = str(params.get("source_lang") or params.get("source") or "auto").strip().upper()
    if not text:
        raise LocalAIError("翻译需要非空 text")
    body = {"text": text, "source_lang": source, "target_lang": target}
    ep = (svc.get("extra") or {}).get("endpoint") or "/translate"
    _, _, raw = _http_request(
        svc["base_url"] + (ep if ep.startswith("/") else "/" + ep),
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers=_headers(svc), method="POST",
        timeout=int(params.get("timeout") or svc.get("timeout") or 120))
    d = json.loads(raw.decode("utf-8", "replace"))
    out_txt = str(d.get("data") or d.get("translatedText") or "")
    return {
        "ok": True, "kind": "translate",
        "service_id": svc["id"], "service_name": svc["name"],
        "output_path": "", "files": [],
        "text": out_txt, "meta": {"source": source, "target": target},
    }


def _exec_llm_translate(svc, workdir, params):
    text = str(params.get("text") or params.get("input_text") or params.get("prompt") or "").strip()
    target = str(params.get("target_lang") or params.get("target") or "English").strip()
    source = str(params.get("source_lang") or params.get("source") or "auto").strip()
    if not text:
        raise LocalAIError("翻译需要非空 text")
    model = params.get("model") or svc.get("model")
    if not model:
        raise LocalAIError(f"翻译服务 '{svc['name']}' 必须填写模型名")
    src_hint = f" from {source}" if source and source.lower() != "auto" else ""
    sys_msg = (
        f"You are a professional translator. Translate the user text{src_hint} into {target}. "
        "Output ONLY the translated text without explanations, quotes, or commentary."
    )
    msgs = [{"role": "system", "content": sys_msg}, {"role": "user", "content": text}]
    timeout = int(params.get("timeout") or svc.get("timeout") or 180)
    if svc["protocol"] == "ollama_translate":
        body = {"model": model, "messages": msgs, "stream": False, "think": False,
                "options": {"temperature": 0.1}}
        try:
            _, _, raw = _http_request(
                svc["base_url"] + "/api/chat",
                data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                headers=_headers(svc), method="POST", timeout=timeout)
        except LocalAIError:
            body.pop("think", None)
            _, _, raw = _http_request(
                svc["base_url"] + "/api/chat",
                data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                headers=_headers(svc), method="POST", timeout=timeout)
        d = json.loads(raw.decode("utf-8", "replace"))
        out_txt = str((d.get("message") or {}).get("content") or "").strip()
    else:
        body = {"model": model, "messages": msgs, "stream": False, "temperature": 0.1}
        url = _join_v1(svc["base_url"], "chat/completions")
        _, _, raw = _http_request(
            url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers=_headers(svc), method="POST", timeout=timeout)
        d = json.loads(raw.decode("utf-8", "replace"))
        out_txt = str(((d.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
    out_txt = re.sub(r"<think>.*?</think>", "", out_txt, flags=re.S).strip()
    return {
        "ok": True, "kind": "translate",
        "service_id": svc["id"], "service_name": svc["name"],
        "output_path": "", "files": [],
        "text": out_txt, "meta": {"model": model, "source": source, "target": target},
    }


# ==================== Custom HTTP ====================

def _exec_custom_http(svc, workdir, params):
    extra = svc.get("extra") or {}
    ep = str(params.get("endpoint") or extra.get("endpoint") or "/")
    method = str(params.get("method") or extra.get("method") or "POST").upper()
    prompt = str(params.get("prompt") or "")
    inp_txt = str(params.get("input_text") or params.get("text") or prompt)
    file_b64 = ""
    if params.get("input_file"):
        real_in = _resolve_input_file(workdir, params["input_file"])
        file_b64 = base64.b64encode(open(real_in, "rb").read()).decode("ascii")
    mapping = {
        "prompt": prompt, "input": inp_txt, "text": inp_txt,
        "model": params.get("model") or svc.get("model") or "",
        "voice": params.get("voice") or svc.get("voice") or "",
        "file_b64": file_b64,
    }
    for k, v in params.items():
        if k not in mapping and isinstance(v, (str, int, float, bool)):
            mapping[k] = v
    tpl_raw = extra.get("body_template")
    if isinstance(params.get("body"), dict):
        body_obj = params["body"]
    elif isinstance(tpl_raw, str) and tpl_raw.strip():
        body_obj = _replace_placeholders(json.loads(tpl_raw), mapping)
    else:
        body_obj = {"prompt": prompt, "input": inp_txt}
        if mapping["model"]:
            body_obj["model"] = mapping["model"]
        if file_b64:
            body_obj["file_b64"] = file_b64
    url = svc["base_url"] + (ep if ep.startswith("/") else "/" + ep)
    data = json.dumps(body_obj, ensure_ascii=False).encode("utf-8") if method != "GET" else None
    _, ctype, raw = _http_request(
        url, data=data, headers=_headers(svc, "application/json" if data else None),
        method=method, timeout=int(params.get("timeout") or svc.get("timeout") or 300))
    clow = ctype.lower()
    if any(t in clow for t in ("image/", "audio/", "video/", "octet-stream")):
        ext = mimetypes.guess_extension(clow.split(";")[0].strip()) or ".bin"
        abs_out, rel_out = _resolve_output_path(workdir, params.get("output_path"), "custom", ext)
        open(abs_out, "wb").write(raw)
        return {
            "ok": True, "kind": svc["kind"],
            "service_id": svc["id"], "service_name": svc["name"],
            "output_path": rel_out, "files": [rel_out],
            "text": "", "meta": {"content_type": ctype, "bytes": len(raw)},
        }
    if "json" in clow:
        d = json.loads(raw.decode("utf-8", "replace"))
        if isinstance(d, dict) and (d.get("b64_json") or d.get("image") or d.get("audio")):
            ext = ".bin"
            if d.get("image"): ext = ".png"
            elif d.get("audio"): ext = ".wav"
            abs_out, rel_out = _resolve_output_path(workdir, params.get("output_path"), "custom", ext)
            _save_b64_or_url(d.get("image") or d.get("audio") or d, abs_out, svc)
            return {
                "ok": True, "kind": svc["kind"],
                "service_id": svc["id"], "service_name": svc["name"],
                "output_path": rel_out, "files": [rel_out],
                "text": str(d.get("text") or ""), "meta": {},
            }
        txt = (str(d.get("text") or d.get("output") or d.get("result") or "")
               if isinstance(d, dict) else "") or json.dumps(d, ensure_ascii=False, indent=2)
        return {
            "ok": True, "kind": svc["kind"],
            "service_id": svc["id"], "service_name": svc["name"],
            "output_path": "", "files": [],
            "text": txt, "meta": {},
        }
    return {
        "ok": True, "kind": svc["kind"],
        "service_id": svc["id"], "service_name": svc["name"],
        "output_path": "", "files": [],
        "text": raw.decode("utf-8", "replace"), "meta": {},
    }


_PROTOCOL_EXECUTORS = {
    "openai_image":     _exec_openai_image,
    "a1111_image":      _exec_a1111_image,
    "comfyui_image":    _exec_comfyui,
    "comfyui_video":    _exec_comfyui,
    "openai_video":     _exec_openai_video,
    "openai_tts":       _exec_openai_tts,
    "rest_tts":         _exec_rest_tts,
    "openai_stt":       _exec_openai_stt,
    "builtin_sherpa":   _exec_builtin_sherpa,
    "libretranslate":   _exec_libretranslate,
    "deeplx":           _exec_deeplx,
    "ollama_translate": _exec_llm_translate,
    "openai_translate": _exec_llm_translate,
    "custom_http":      _exec_custom_http,
    "comfyui_custom":   _exec_comfyui,
}


# ==================== 统一调度入口 ====================

def invoke_service(kind=None, service_ref=None, workdir=".", **params):
    """统一执行入口:桌面 AI 工坊、WebUI 直调、文本大脑工具编排全部收敛于此。"""
    svc = resolve_service(kind=kind, service_ref=service_ref)
    _check_egress(svc)
    fn = _PROTOCOL_EXECUTORS.get(svc["protocol"])
    if not fn:
        raise LocalAIError(f"不支持的协议类型: {svc['protocol']}")
    t0 = time.time()
    res = fn(svc, workdir or os.getcwd(), params)
    res.setdefault("meta", {})["elapsed_sec"] = round(time.time() - t0, 2)
    # 若指定了 output_path 但该服务只返回文本(如翻译/STT),同步落盘方便后续流水线复用
    if not res.get("output_path") and params.get("output_path") and res.get("text"):
        abs_out, rel_out = _resolve_output_path(workdir, params["output_path"], svc["kind"], ".txt")
        open(abs_out, "w", encoding="utf-8").write(res["text"])
        res["output_path"] = rel_out
        res["files"] = [rel_out]
    return res


def format_result_for_agent(res):
    """把执行结果格式化为简洁、结构化的工具回执(供小模型直接继续下一步编排)。"""
    parts = [f"[AI服务完成: {res['service_name']} ({res['service_id']}, {res['kind']})]"]
    if res.get("output_path"):
        parts.append(f"output_path: {res['output_path']}")
    if len(res.get("files") or []) > 1:
        parts.append("files: " + ", ".join(res["files"]))
    if res.get("text"):
        parts.append("text:\n" + res["text"])
    meta = res.get("meta") or {}
    if meta:
        parts.append("meta: " + json.dumps(meta, ensure_ascii=False))
    return "\n".join(parts)
