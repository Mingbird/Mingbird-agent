# -*- coding: utf-8 -*-
"""统一配置层:所有机器相关、环境相关的设置都从这里读取。
用户配置放在 ~/.ollama_agent/config.json;环境变量可覆盖。绝不硬编码个人/本机信息。
隔离/便携模式:设 MINGBIRD_HOME 环境变量可将配置/技能/会话整体搬到独立目录
(多实例、基准评测隔离、便携安装),互不影响。
"""
import json, os

# 数据目录保持 ~/.ollama_agent 不变。
AGENT_HOME = (os.environ.get("MINGBIRD_HOME") or os.environ.get("HUMMINGBIRD_HOME")
              or os.path.expanduser("~/.ollama_agent"))
CONFIG_FILE = os.path.join(AGENT_HOME, "config.json")

# 默认值:只含通用默认,不含任何个人/机器特定内容
DEFAULTS = {
    "ollama_host": "http://127.0.0.1:11434",  # Ollama API 地址
    "ollama_exe": "",                          # ollama.exe 路径(留空=自动检测)
    "ollama_env": {},                          # 启动 ollama 时的额外环境变量(如 GPU 加速设置)
    "models": {},                              # 模型显示名→tag 映射(可选,便于给模型起友好名)
    "offline_mode": False,                     # v1.8.0 一键断网:仅本地模型+禁联网工具
    "cloud": {},                               # v1.8.0 云端 provider(OpenAI 兼容):
                                               # {"base_url","api_key","model","enabled"}
    "local_backend": {},                       # v2.1.1 本地推理引擎:{} 或 {"type":"ollama"}
                                               # = Ollama(默认,自动拉起/keep_alive/思考三态);
                                               # {"type":"openai","base_url":...,"api_key":...}
                                               # = OpenAI 兼容本地服务(LM Studio :1234/v1、
                                               #   llama.app :9931/v1、llama-server :8080/v1、
                                               #   Jan/vLLM 等),api_key 可空
    "slim_output": "auto",                     # 命令输出精简三态:auto/on/off。
                                               # auto=上下文档位 ≤32K 自动开;on/off
                                               # 强制开关(基准复现/用户偏好)。超长
                                               # 输出只留末尾(run_bash/run_python)
    "parallel": {},                            # 并行子agent派发配置段,parallel_config
                                               # 深合并读此段。load_config 只拷本表已知
                                               # 键——缺此键时 config.json 里的 parallel
                                               # 段会被静默丢弃(整条链路打不开)
    "ai_services": [],                         # v3.4.1 本地/扩展多模态 AI 服务列表:
                                               # 生图/生视频/TTS音频/STT转写/翻译/自定义。
                                               # 自由直调与文本 AI 大脑编排共用同一份配置。
}

# ---- issue #7(2026-11-17):回环直连打开器 ----
# urllib 默认尊重系统代理/代理环境变量,且 proxy_bypass("127.0.0.1")=False
# (CPython 的 "<local>" 豁免只匹配不带点的主机名)——开着系统代理(Clash/v2rayN 等)
# 时,对 127.0.0.1:11434 的探测/模型列表/对话请求全被代理拦下:Ollama 明明在跑
# 仍被误报"未能自动启动",本地引擎整条链路断。本地服务必须直连;非回环 URL
# (云端/自定义远程端点)保持 urllib 默认行为(该走代理走代理)。
import urllib.parse as _uparse
import urllib.request as _ureq

_NO_PROXY_OPENER = None

def is_loopback_url(url):
    """URL 的主机部分是否回环(127.0.0.1/localhost/::1)。解析失败按非回环。"""
    try:
        host = _uparse.urlsplit(str(url)).hostname or ""
    except Exception:
        return False
    return host.lower() in ("127.0.0.1", "localhost", "::1")

def _proxies_active():
    """当前是否存在任何代理来源(环境变量或系统注册表)。无代理时 urlopen 与
    直连行为完全一致,没必要换通道——保持 urlopen 也让测试桩/常规路径不变。"""
    if os.environ.get("http_proxy") or os.environ.get("https_proxy")             or os.environ.get("HTTP_PROXY") or os.environ.get("HTTPS_PROXY"):
        return True
    try:
        return bool(_ureq.getproxies())
    except Exception:
        return False

def local_open(req, timeout=None):
    """urlopen 的回环感知版:存在代理且目标是回环主机 → 绕过一切代理直连;
    其余情形(无代理环境,或云端/自定义远程端点)→ 走 urllib 默认。
    返回值与 urllib.request.urlopen 相同,调用处的 with/解包不变。"""
    global _NO_PROXY_OPENER
    u = req.full_url if isinstance(req, _ureq.Request) else req
    if is_loopback_url(u) and _proxies_active():
        if _NO_PROXY_OPENER is None:
            _NO_PROXY_OPENER = _ureq.build_opener(_ureq.ProxyHandler({}))
        return (_NO_PROXY_OPENER.open(req, timeout=timeout)
                if timeout is not None else _NO_PROXY_OPENER.open(req))
    return (_ureq.urlopen(req, timeout=timeout)
            if timeout is not None else _ureq.urlopen(req))

_cache = None

def load_config():
    """读取配置(config.json + 环境变量覆盖),带缓存。"""
    global _cache
    if _cache is None:
        cfg = dict(DEFAULTS)
        try:
            if os.path.exists(CONFIG_FILE):
                d = json.load(open(CONFIG_FILE, encoding="utf-8"))
                for k in DEFAULTS:
                    if k in d:
                        cfg[k] = d[k]
        except Exception:
            pass
        _cache = cfg
    return _cache

def save_config(cfg):
    """写回配置。"""
    global _cache
    try:
        os.makedirs(AGENT_HOME, exist_ok=True)
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        _cache = cfg
        return True
    except Exception:
        return False

def ollama_host():
    """Ollama API 地址:环境变量 OLLAMA_HOST > config.json > 默认。"""
    return os.environ.get("OLLAMA_HOST") or load_config().get("ollama_host") or DEFAULTS["ollama_host"]

def offline_mode():
    """v1.8.0 一键断网(offline mode):环境变量 AGENT_OFFLINE > config.json。
    开启时:仅本地 Ollama 模型;联网工具(web_search/web_fetch/web_search_multi/
    batch_tools)不装配进 prefill;url 型(HTTP)MCP 服务器整体跳过(stdio 本地
    进程保留);云端 provider 强制禁用。承诺可被 netstat 验证:零出站。"""
    env = os.environ.get("AGENT_OFFLINE", "").strip().lower()
    if env:
        return env in ("1", "true", "yes", "on")
    return bool(load_config().get("offline_mode", False))

def slim_output_mode():
    """命令输出精简的手动三态:None=自动(≤32K 开), True=强制开, False=强制关。

    优先级:环境变量 AGENT_SLIM_OUTPUT(1/0) > config.json slim_output(auto/on/off)。
    v3.0.0 首版把手动值当成"只能额外开",≤32K 时无法关闭,基准也无法复现旧数据;
    三态让自动规则仍默认生效,同时保留明确出口(2026-10-21 复审修复)。"""
    env = os.environ.get("AGENT_SLIM_OUTPUT", "").strip().lower()
    if env in ("1", "true", "yes", "on"):
        return True
    if env in ("0", "false", "no", "off"):
        return False
    v = load_config().get("slim_output", "auto")
    if isinstance(v, bool):
        # v3.0.0 旧值兼容:True=强制开;False 当时是"手动关"(实际被 OR 盖掉),
        # 现在按"自动"解释,避免升级后行为突然变化。
        return True if v else None
    v = str(v).strip().lower()
    if v in ("on", "true", "1", "yes"):
        return True
    if v in ("off", "false", "0", "no"):
        return False
    return None

def cloud_provider():
    """v1.8.0 云端 provider 配置(OpenAI 兼容端点)。返回 dict 或 {}。
    offline_mode 下视为未启用(本地优先红线)。api_key 只存本机 config.json。"""
    if offline_mode():
        return {}
    cfg = load_config().get("cloud") or {}
    if not (cfg.get("enabled") and cfg.get("base_url") and cfg.get("model")):
        return {}
    return cfg

def local_backend():
    """v2.1.1 本地推理引擎配置,归一化后返回:
    {"type": "ollama"} 或 {"type": "openai", "base_url": ..., "api_key": ...}。
    openai 型缺/空 base_url → 回落 ollama(不拿残缺配置冒充可用引擎)。"""
    cfg = load_config().get("local_backend") or {}
    if isinstance(cfg, dict) and cfg.get("type") == "openai" \
            and str(cfg.get("base_url") or "").strip():
        backend = {"type": "openai",
                   "base_url": str(cfg["base_url"]).strip().rstrip("/"),
                   "api_key": str(cfg.get("api_key") or "")}
        if cfg.get("replay_reasoning") is True and is_loopback_url(backend["base_url"]):
            backend["replay_reasoning"] = True
        return backend
    return {"type": "ollama"}

def backend_openai():
    """语法糖:当前本地引擎是 OpenAI 兼容服务 → 返回其配置 dict;否则 None。"""
    lb = local_backend()
    return lb if lb.get("type") == "openai" else None

def engine_display_name():
    """状态灯/日志里显示的引擎名(用户可见,不区分 i18n——全是产品名)。"""
    return "OpenAI 兼容" if backend_openai() else "Ollama"

def ollama_exe():
    """ollama 可执行文件:环境变量 OLLAMA_BIN > config.json > 自动检测。"""
    env = os.environ.get("OLLAMA_BIN")
    if env:
        return env
    return load_config().get("ollama_exe") or ""

def ollama_env():
    """启动 ollama 时附加的环境变量(用户按自己机器配置,如 GPU 加速)。"""
    return load_config().get("ollama_env") or {}

def model_map():
    """模型显示名→tag 映射(用户自定义,可选)。"""
    return load_config().get("models") or {}

def config_path():
    return CONFIG_FILE


def dedupe_model_entries(entries, tag_to_display):
    """同一底层模型在 ollama 里常有多个名字(原始 pull tag + ollama cp 别名,
    digest 相同):每个 digest 只留一条,否则模型下拉出现重复项。
    优先级:配置映射过的名字 > 非 :latest 的别名 > 更短的名字。
    返回 [(显示名, tag)]。GUI 与 WebUI 共用;自愈比较也必须用同一去重结果,
    否则"实况全名集合 != 去重下拉集合"恒成立,触发每 5 秒重刷。"""
    def _rank(n):
        return (1 if n in tag_to_display else 0,
                0 if n.endswith(":latest") else 1, -len(n))
    by_digest = {}
    for x in entries:
        name = x.get("name") if isinstance(x, dict) else None
        if not name:
            continue
        d = x.get("digest") or ("name:" + name)
        cur = by_digest.get(d)
        if cur is None or _rank(name) > _rank(cur):
            by_digest[d] = name
    return [(tag_to_display.get(t, t), t) for t in by_digest.values()]
