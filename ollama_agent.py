#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自建本地 AI Agent — 小模型特化版
针对本地小模型优化:
- 极简前置开销(SYSTEM + 核心工具估算 ~1250 token,平台块另动态注入)
- 渐进式披露:核心工具默认就绪,高级工具按需 enable,技能按需 load
- 修复:上下文用量读取(ollama 返回 prompt_eval_count,不是 usage.prompt_tokens)
- 容错:瞬时 API 错误指数退避重试,连续失败则优雅退出
- 会话:JSON + 侧车元数据(供 GUI 浏览/搜索)

环境变量(可被 GUI 设置面板覆盖):
  AGENT_CTX         上下文窗口(默认 131072;过低会频繁压缩,过高在 UMA 机器有内存墙)
  AGENT_TEMP        温度(未设置=请求不带 temperature 字段,用 ollama/模型默认;
                    显式设置含 0 则按设置下发)
  AGENT_NUMPREDICT  输出上限(默认 8192)
  AGENT_THINK       思考深度五档(v3.3.2):default=不带思考字段(跟随引擎/模型/
                    服务端默认);off/low/medium/high=显式档位。Ollama 路径实测
                    只认顶层 think 布尔(off→false,三档→true,default→省略);
                    OpenAI 兼容路径(云端+本地)按方言阶梯下发 reasoning_effort/
                    chat_template_kwargs 等字段,服务端拒收则逐级降级。旧值兼容:
                    "1"→high(=旧 think:true 同线语义),"0"→off,未设置→default
  本地引擎          config.json local_backend 段:{} 或 {"type":"ollama"}=默认;
                    {"type":"openai","base_url":...}=LM Studio/llama.app/
                    llama-server/Jan/vLLM 等 OpenAI 兼容本地服务(v2.1.1)
  AGENT_SYSTEM_FILE 自定义系统提示文件路径
  AGENT_SLIM_OUTPUT 命令输出精简三态:1=强制开,0=强制关,未设置=自动
                    (上下文档位 ≤32K 自动开);config.json slim_output 同义

用法:
  python ollama_agent.py <model> <taskfile> <workdir> [--session NAME] [--new] [--append]
  python ollama_agent.py <model> --chat <workdir> [--session NAME]  # 交互式
"""
import json, subprocess, os, sys, urllib.request, time, re, asyncio, glob, collections, difflib
import appconfig   # 统一配置层:Ollama 地址/路径/环境变量/模型映射,全部可配置
import platform_profile as _pp   # v3.0.0:平台差异单一事实源(平台块/执行环境/GUI 消费)
import local_ai   # v3.4.1:多模态本地 AI 服务注册表与执行引擎(生图/生视频/TTS/STT/翻译/自定义)

# 强制 UTF-8 输出(GUI 按 UTF-8 读子进程 stdout;PyInstaller 启动默认可能是 GBK → 中文乱码)
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

AGENT_HOME = (os.environ.get("MINGBIRD_HOME") or os.environ.get("HUMMINGBIRD_HOME")
              or os.path.expanduser("~/.ollama_agent"))
MEMORY_FILE = os.path.join(AGENT_HOME, "memory.json")
SESSIONS_DIR = os.path.join(AGENT_HOME, "sessions")
SKILLS_DIR_HOME = os.path.join(AGENT_HOME, "skills")
MCP_CONFIG = os.path.join(AGENT_HOME, "mcp.json")
for d in (AGENT_HOME, SESSIONS_DIR, SKILLS_DIR_HOME):
    os.makedirs(d, exist_ok=True)
CACHE_DIR = os.path.join(AGENT_HOME, "cache")
os.makedirs(CACHE_DIR, exist_ok=True)
# ---------- 通用磁盘缓存(缓存昂贵操作:网页抓取/搜索/MCP 结果) ----------
# 原则:网络请求/长文本处理代价高,结果按 key 哈希写盘,TTL 内复用。
# 命中 → 直接返回(零网络开销);TTL 过期或 force → 重新计算。harness 层兜底,不依赖模型。
def _cache_key(*parts):
    """把任意字符串拼成缓存 key(sha1 哈希)。"""
    import hashlib
    raw = "|".join(str(p) for p in parts)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:24]

def _cache_get(key, ttl=3600):
    """读缓存文件,返回内容或 None。损坏/缺失/过期返回 None。"""
    try:
        p = os.path.join(CACHE_DIR, key + ".json")
        if os.path.exists(p):
            d = json.load(open(p, encoding="utf-8"))
            if time.time() - float(d.get("ts", 0)) < ttl:
                return d.get("data")
    except Exception:
        pass
    return None

def _cache_set(key, data):
    """写缓存(带时间戳)。失败静默(缓存只是加速,不阻塞)。"""
    try:
        p = os.path.join(CACHE_DIR, key + ".json")
        json.dump({"ts": time.time(), "data": data}, open(p, "w", encoding="utf-8"),
                  ensure_ascii=False)
    except Exception:
        pass

# 思考深度五档(v3.3.2,取代 v1.7.0 三态):default=不带思考字段(跟随引擎/模型/
# 服务端默认——v1.7.0 移除"默认关思考"隐藏特殊性的同一哲学,云端路径 v3.3.2 跟进);
# off/low/medium/high=显式档位。旧三态兼容映射:"1"→high(旧显式"开"=think:true,
# 在 Ollama 路径与 high 同线语义)、"0"→off;非法值→default(配置手误不应让 agent
# 起不来,与温度同口径)。
THINK_LEVELS = ("default", "off", "low", "medium", "high")

def _parse_think_env(raw):
    """AGENT_THINK 环境变量 → 五档字符串(恒为 THINK_LEVELS 之一)。"""
    raw = (raw or "").strip().lower()
    if raw in ("", "default"):
        return "default"
    if raw in ("0", "false", "off"):
        return "off"
    if raw in ("1", "true", "on"):
        return "high"
    if raw in ("low", "medium", "high"):
        return raw
    return "default"

THINK = _parse_think_env(os.environ.get("AGENT_THINK"))
# 上下文预算默认 128K(2026-09-05 压测定案):35B MoE 在 32GB UMA 机器上实测
# 64K=28.0 tok/s / 128K=26.4 tok/s(几乎无衰减) / 256K=1.8 tok/s(换页崩塌,
# load 837s)——128K 是本机甜点,可用空间 4 倍于旧 32K,大幅减少压缩触发。
# 旧默认 16384;小模型(e2b/4b)128K KV 占用小,实测可跑。
CTX_BUDGET = int(os.environ.get("AGENT_CTX", "131072"))
# 三态温度(v1.7.0):None=未设置(请求 options 完全不带 temperature 字段,由模型
# manifest 烤入值/ollama 默认决定);数值=用户显式设置(含 0),显式下发。旧版默认 0
# 同为隐藏特殊性,已移除。非法值按未设置处理(配置手误不应让 agent 起不来)。
def _parse_temp_env(raw):
    """AGENT_TEMP 环境变量 → float 或 None(未设/空/非法)。"""
    raw = (raw or "").strip()
    if raw == "":
        return None
    try:
        return float(raw)
    except ValueError:
        return None

TEMP = _parse_temp_env(os.environ.get("AGENT_TEMP"))
# 输出上限 8192(帽不是目标:正常短轮零开销;2048 时代单轮工具调用装不下一个
# 300 行文件的结构化输出,WF-08/4b 截断死亡螺旋实锤)。8192 对齐基准协议行
# (opencode 同值),更大交付由截断反馈引导分块(create_file 骨架 + append_file 追加)。
NUM_PREDICT = int(os.environ.get("AGENT_NUMPREDICT", "8192"))

# v2.0.0:模型驻留与 bash 超时,两处都是 2026-10-06 现场复盘的卡顿根因。
# KEEP_ALIVE:旧版不传 → ollama 默认 5 分钟,任务里一条工具链超 5 分钟模型就被
# 卸载、下一轮整模型重载(大模型装填=几十秒到分钟级"假死")。任务期间钉 30m,
# agent 退出后模型自然过期,不永久占内存。
KEEP_ALIVE = os.environ.get("AGENT_KEEPALIVE", "30m")
# BASH_TIMEOUT:旧版 300s,一条挂住的命令独占一个 keep_alive 周期;降为 120s,
# 可用 AGENT_BASH_TIMEOUT 覆盖(确需长命令的批量场景)。
BASH_TIMEOUT = int(os.environ.get("AGENT_BASH_TIMEOUT", "120"))
# v2.0.1:GUI 以 console=False 打包,自身无控制台——本模块 spawn 的任何控制台
# 程序(cmd/taskkill/pytest…)若不带 CREATE_NO_WINDOW,Windows 会给每个子进程
# 新开一个终端框再关闭,任务运行期"一次闪几十个黑框"(2026-10-07 实测反馈)。
# 所有 spawn 位点必须带 creationflags=NOWIN;POSIX 上 getattr 回退为 0,零影响。
NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
# v2.0.3(issue #3):长会话 20+ 轮后个别环境 ollama 响应极慢,流式打开 240s 不够用;
# 可用 AGENT_APITIMEOUT 调大(单位秒,默认 240;非流式本就 900s 不动)。
API_TIMEOUT_OPEN = int(os.environ.get("AGENT_APITIMEOUT", "240"))
SYSTEM_FILE = os.environ.get("AGENT_SYSTEM_FILE", "")
STREAM = os.environ.get("AGENT_STREAM") == "1"   # GUI 开流式时置 1
# 时间预算(秒)。>0 启用"预算节奏提示"(50%/75%/90% 各注入一次收尾导向提示)。
# 默认 0=关闭:不注入任何消息、不写任何文件,行为与未启用版本完全一致。
# 这是 harness 能力(与 checkpoint 同类):若在公开基准批次启用,必须在 METHODS 披露。
BUDGET_SEC = float(os.environ.get("AGENT_TIME_BUDGET_SEC", "0") or 0)
# 命令输出精简开关(模块级全局,run_tool 读取)。agent_loop 每个任务置位:
# 手动三态(slim_output: auto/on/off)优先;auto 时按上下文档位 ≤32K 开启。
# 依据:长命令输出是上下文大头;档位才反映真实预算,与模型参数量无关(v3.0.0 定案)。
_SLIM_OUTPUT_MODE = False

def _stream_tok(tok):
    """流式 token 一帧一行。JSON 编码保证 token 内的换行不会拆帧;
    GUI/WebUI 用 _parse_stream_frame 解码(兼容旧版裸文本帧)。"""
    try:
        print("@@TOK@@" + json.dumps(tok, ensure_ascii=False), flush=True)
    except Exception:
        pass

def _stream_think(tok):
    try:
        print("@@THINK@@" + json.dumps(tok, ensure_ascii=False), flush=True)
    except Exception:
        pass


def _parse_stream_frame(payload):
    """解码 @@TOK@@/@@THINK@@ 载荷。旧版直接拼原文;新版是 JSON 字符串。"""
    try:
        v = json.loads(payload)
        if isinstance(v, str):
            return v
    except Exception:
        pass
    return payload

def _find_ollama_exe():
    """定位 ollama.exe:配置/环境变量指定 > PATH > 常见安装目录。不写死任何用户名/机器信息。"""
    import shutil
    cand = appconfig.ollama_exe()
    if cand and os.path.isfile(cand):
        return cand
    w = shutil.which("ollama")
    if w and os.path.isfile(w):
        return w
    for p in (os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "Ollama", "ollama.exe"),
              r"C:\Program Files\Ollama\ollama.exe"):
        if p and os.path.isfile(p):
            return p
    return "ollama"

def _ollama_app_models_dir():
    """Windows:读 Ollama 官方 app 的设置库,返回 GUI 里配置的模型目录。

    Ollama 0.3x 的 GUI 把模型目录存在 %LOCALAPPDATA%\\Ollama\\db.sqlite 的
    settings.models 列,不写用户环境变量;官方 app 启动 serve 时自带该设置,
    而我们 spawn 的 `ollama serve` 只继承环境变量,会退回默认目录(issue #1)。
    db.sqlite 是常驻 app 的活库(带 WAL),先复制到临时文件再读;任何失败都
    安静返回 None,绝不影响启动路径。非 Windows 平台 Ollama app 设置存储
    不同,这里不做猜测,返回 None。"""
    if sys.platform != "win32":
        return None
    db = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Ollama", "db.sqlite")
    if not db or not os.path.isfile(db):
        return None
    import shutil, sqlite3, tempfile
    fd, tmp = tempfile.mkstemp(suffix=".sqlite")
    os.close(fd)
    try:
        shutil.copyfile(db, tmp)
        if os.path.isfile(db + "-wal"):
            shutil.copyfile(db + "-wal", tmp + "-wal")
        con = sqlite3.connect(tmp)
        try:
            row = con.execute("SELECT models FROM settings LIMIT 1").fetchone()
        finally:
            con.close()
        v = os.path.expandvars(((row[0] if row else None) or "").strip())
        return v or None
    except Exception:
        return None
    finally:
        for p in (tmp, tmp + "-wal"):
            if os.path.exists(p):
                try:
                    os.remove(p)
                except Exception:
                    pass

def ensure_ollama(timeout=25):
    """按需启动 ollama:检查 API 是否可达,不可达则拉起 serve 并等就绪。
    地址/可执行文件/额外环境变量均来自配置层,用户按自己机器配置。"""
    import urllib.request as _ur
    host = appconfig.ollama_host()
    try:
        appconfig.local_open(f"{host}/api/tags", timeout=2)
        return True
    except Exception:
        pass
    # 拉起 serve(合并配置里的附加环境变量,如 GPU 加速设置)
    exe = _find_ollama_exe()
    env = dict(os.environ)
    env.update(appconfig.ollama_env())
    # A档(2026-11-29):KV 生命周期默认——仅在本进程拉起 serve 时注入,
    # 用户在任何配置层显式给过的值原样保留(setdefault 语义)。FA 是 KV 量化
    # 的前置;q8_0 KV ≈ f16 一半内存(社区 4K-48K 实测多数模型无可测损失,
    # q4_0 有真实质量风险不默认);NUM_PARALLEL 钉 1 防并发把 n_ctx 放大 N 倍
    # 吃穿内存(Ollama FAQ)。接入外部 serve 时管不到别人的进程,客户端侧由
    # _ctx_ledger 对账兜底。
    for _k, _v in (("OLLAMA_FLASH_ATTENTION", "1"), ("OLLAMA_KV_CACHE_TYPE", "q8_0"),
                   ("OLLAMA_NUM_PARALLEL", "1")):
        env.setdefault(_k, _v)
    # 用户没在任何配置层指定模型目录时,带上 Ollama GUI 里设置的目录,
    # 避免 spawn 出的 serve 读默认目录、用户模型"消失"(issue #1)
    if "OLLAMA_MODELS" not in env:
        _mdir = _ollama_app_models_dir()
        if _mdir:
            env["OLLAMA_MODELS"] = _mdir
    try:
        subprocess.Popen([exe, "serve"], cwd=os.path.dirname(exe),
                         env=env,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        pass
    # 等就绪
    import time as _t
    for _ in range(int(timeout * 2)):
        try:
            appconfig.local_open(f"{host}/api/tags", timeout=1)
            return True
        except Exception:
            _t.sleep(0.5)
    return False

_TASK_WORKDIR = None   # v2.1.3:main() 解析出工作目录后填充;system_prompt 据此动态注入
_TASK_LANG_NOTE = ""   # 2026-11-11:任务指令语言动态行(_lang_line 检测),main() 填充

def system_prompt():
    # 子 agent 模式:换最小系统提示(子 agent 会话的局部成本,小模型短任务)。
    # 主 agent 的 SYSTEM 不变 —— 并行派发功能对出厂 prefill 的净增 token = 0。
    if _child_sandbox is not None:
        base = _CHILD_SYSTEM
    elif SYSTEM_FILE and os.path.exists(SYSTEM_FILE):
        base = read_text(SYSTEM_FILE)
    else:
        base = SYSTEM
    # v2.1.3:任务级动态注入真实工作目录。静态 prefill 里唯一的绝对路径是主目录
    # ({USER_HOME}),而工作目录从未告知模型——小模型直接把主目录当工作区
    # (2026-10-09 现场实锤:选定非默认工作目录后,模型仍复读主目录当工作区并
    # 拒绝越界)。动态行不进 SYSTEM 常量,出厂 prefill 钉子不变。
    if _TASK_WORKDIR:
        base += f"\n当前工作目录(所有命令与相对路径都在它之下运行):{_TASK_WORKDIR}"
        # v3.1.6:AGENTS.md 项目指令注入(社区事实标准,30+ 工具采用;无则回退
        # CLAUDE.md)。预算内注入:超 3000 字符截尾保后(项目指令后半通常才是硬规则)。
        # 子 agent 不注入(_CHILD_SYSTEM 最小化,省 token)。
        _pj = None
        for _fn in ("AGENTS.md", "CLAUDE.md"):
            _p = os.path.join(_TASK_WORKDIR, _fn)
            if os.path.isfile(_p):
                _pj = read_text(_p).strip()
                break
        if _pj:
            if len(_pj) > 3000:
                _pj = "[项目指令过长,前文已截断]\n" + _pj[-3000:]
            base += f"\n\n[项目指令(来自工作目录的 {_fn},优先级高于一般偏好,与任务指令冲突时以用户当次指令为准)]\n{_pj}"
            print(f"[已注入项目指令: {_fn}, {len(_pj)} 字符]", flush=True)
    # 任务指令语言动态行(2026-11-11):交付物语言有静态行,这里管过程语言
    # (对话/todo/总结)——英文任务在中文机器上不再"英文交付物+中文絮语"。
    # 检测不出=空串不注入;子 agent 不注入(_CHILD_SYSTEM 最小化)。
    if _TASK_LANG_NOTE and _child_sandbox is None:
        base += "\n" + _TASK_LANG_NOTE
    # v3.0.0:平台信息块(aider 式)。动态注入,SYSTEM 常量与出厂 prefill 钉子不动。
    # 小模型在 Windows cmd 里写 ls/grep、在 POSIX 里写 C:\ 路径是高频翻车点,
    # 平台真相此前从未告知模型。
    # 子 agent 没有命令工具(_CHILD_SYSTEM 明说),平台命令块只会浪费 token;
    # 无人值守下危险操作是硬拒,措辞必须相应调整(复审 P2-7)。
    if _child_sandbox is None:
        base += "\n" + _pp.prompt_block(
            unattended=(os.environ.get("AGENT_UNATTENDED") == "1"))
        # v3.4.1:仅当用户配置并启用了至少一个本地多模态 AI 服务时动态追加 1 行能力目录,
        # 供文本大脑自主编排跨模态工作流;未配置时为空串(出厂 prefill 与无配置提示零变化)。
        _ai_line = local_ai.configured_summary()
        if _ai_line:
            base += "\n" + _ai_line
    return base

def _decode_console(raw):
    """v2.0.0:子进程输出解码——utf-8 优先,失败回退 GBK(中文 Windows 控制台)。
    旧版 utf-8+replace 把 cmd 的 GBK 报错变成天书('ϵͳ找不到指定的路径'),
    模型读不懂错误只能瞎试(2026-10-06 实录:同型报错连挂)。永不抛异常。"""
    if not raw:
        return ""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        for _enc in ("gbk", "cp1252"):
            try:
                return raw.decode(_enc)
            except UnicodeDecodeError:
                continue
        return raw.decode("utf-8", "replace")


def restart_ollama(timeout=40):
    """重启 ollama(治本:长运行后的进程级退化,重启即恢复)。
    流程:taskkill ollama → 等 API 死透 → ensure_ollama 拉起 → 等就绪。
    返回 True=重启成功。"""
    import time as _t
    exe = _find_ollama_exe()
    # 1) 杀掉现有 ollama(serve 与 runner 子进程)
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/IM", "ollama.exe"],
                       capture_output=True, shell=False, creationflags=NOWIN)
    else:  # macOS and Linux both ship pkill; match the serve process only,
        # never our own agent cmdline (ollama_agent.py contains the substring)
        subprocess.run(["pkill", "-f", "ollama serve"], capture_output=True)
    # 2) 等 API 死透(最多 15s)
    import urllib.request as _ur
    host = appconfig.ollama_host()
    for _ in range(30):
        try:
            appconfig.local_open(f"{host}/api/tags", timeout=1)
            _t.sleep(0.5)   # 还活着,再等
        except Exception:
            break
    _t.sleep(2)   # 端口释放
    # 3) 重新拉起(ensure_ollama 检测 API 不可达会启动 serve)
    ok = ensure_ollama(timeout=timeout)
    return ok

# ---------------- 编码兼容 ----------------
def read_text(path):
    for enc in ("utf-8", "gbk", "latin-1"):
        try:
            return open(path, encoding=enc).read()
        except (UnicodeDecodeError, UnicodeError):
            continue
    return open(path, encoding="latin-1", errors="replace").read()

# ---------------- v1.9.1 run_python:冻结解释器 CLI hook ----------------
# 打包版用户机器普遍没有 Python;把代码交给本程序自带的解释器执行,
# pandas/numpy/PIL 等随包库全可用(office_word/office_excel/image_batch
# 三个通用 skill 的执行底座)。进程隔离跑(非本进程 exec):模型脚本可以崩、
# 可以死循环、可以 print 巨量输出,子进程 + 300s 树杀兜底。
def run_python_file(path):
    """--run-py <file> 的执行体(由 agent_gui 入口转发)。"""
    import runpy
    sys.argv = [path]
    runpy.run_path(path, run_name="__main__")
    return 0

def _python_hook_cmd(script_path):
    """构造子进程命令:打包版=自身 exe --run-py;开发版=python ollama_agent.py --run-py
    (dev 钩子不依赖 agent_gui,最小依赖环境/CI 也能跑)。"""
    if getattr(sys, "frozen", False):
        return [sys.executable, "--run-py", script_path]
    here = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ollama_agent.py")
    return [sys.executable, here, "--run-py", script_path]

# ---------------- 工具定义(极简 schema:无参数级描述,少 token) ----------------
def _f(name, desc, props, req=None):
    return {"type": "function", "function": {
        "name": name, "description": desc,
        "parameters": {"type": "object", "properties": props,
                       "required": req or list(props.keys())}}}

P = lambda **kw: kw
# 各工具必备参数(缺参报错时给模型可操作的提示)
_REQ_ARGS = {"create_file":["path","content"],"read_file":["path"],"edit_file":["path","old","new"],
             "list_dir":["path"],"run_bash":["command"],"run_python":["code"],"append_file":["path","content"],
             "delete_file":["path"],"todo":["action"],"skills":["action"],"finish":["summary"],
             "generate_image":["prompt"],"generate_video":["prompt"],
             "text_to_speech":["text"],"speech_to_text":["audio_path"],
             "translate_text":["text","target_lang"],"call_ai_service":["service"]}

# ---- 消融开关(仅消融实验用;默认全开=原行为) ----
# AGENT_ABLATION=逗号分隔的关闭清单: finish_gate, finish_gate_text_only, anti_loop,
# flat_prefill, verify_feedback。finish_gate_text_only=关闭四个可执行守护(同 finish_gate)
# 并再关 todo 同步门,只保留"回注任务原文一次"的交付自查——用于分离"重读文本"与
# "执行验收检查"两种机制(论文审稿 M1 消融臂)。
_ABLATION = set(x.strip() for x in os.environ.get("AGENT_ABLATION", "").split(",") if x.strip())
_FG_OFF = ('finish_gate' in _ABLATION) or ('finish_gate_text_only' in _ABLATION)
# read_file 爬行守卫 v2(字节预算制;主 agent_loop 与 batch_tools 经 crawl_state 共用计数)。
# v1(次数阈值硬拒)在 72 格重跑实证致伤:4b 不会写聚合脚本,硬拒只是死墙——LH01/4b 撞墙
# 62 次得 0.333(fp-0902 慢爬可得 0.714)、WF08/4b 12 次拒绝双超时计 0;且 v1 的 hint 只回
# 文件头 4000 字符、无视请求区间,配合方拿到的是错误数据。
# v2 三原则:①永不拒绝——预算耗尽后每次仍返回所请求区间的前 _CRAWL_THROTTLE 字符,
# 进度不断,只是带宽受限;②提示永不替换数据——只在结果前加一行;③预算按文件大小计
# (2×文件,下限 64KB,上限 512KB):一遍探索+一遍核对免费,第三遍起限速,重复内容不再
# 灌满上下文,压缩螺旋(爬行烧穿预算的真因)被掐断。
_CRAWL_BUDGET_MULT = 2        # 预算倍率:2× 文件大小
_CRAWL_BUDGET_FLOOR = 64 * 1024    # 小文件下限(几百次的精读回看不触限)
_CRAWL_BUDGET_CAP = 512 * 1024     # 大语料上限(约 1 遍 512KB 后限速)
_CRAWL_THROTTLE = 2000        # 预算耗尽后每次读取返回的字符上限
_CRAWL_NUDGE_AT = (4, 10)     # 第几次读取时各给一次一行建议(每文件最多 2 次)
# batch_tools 的兜底计数(正常路径经 run_tool 的 crawl_state 注入,与任务级计数同源)
_BATCH_CRAWL = {}

# 读循环守护(2026-11-10):三个既有检测(重复拦截/同签名连续/同工具连续)全是邻接
# 比较,A→B→A→B 的周期 2 循环永远打不中(streak 警告上限 3 次后完全失明),0.8B 曾把
# 同一文件反复读 158 次烧尽 200 轮、一个产物不写。窗口只看只读工具——带副作用的
# 工具(edit/run)的同签名重复是"改→测→改→测"的合法迭代(12b LH-03 教训:霰弹枪
# 编辑只提示不禁用),绝不入窗;旧规则的"同参数连续 ≥4 次才禁用"对它们依然有效。
# 封禁分两级,分工明确:
#   体量(字节)→ 路径级 _CRAWL_BANNED:限速梯子到头/越界梯子 ×3 用。预算和行号
#   漂移都是路径累积行为,签名级封禁会被"挪一行=新签名"绕穿,必须按路径。
#   重复(内容)→ 签名级 _SIG_BANNED:循环窗口触发用,封涉事签名(同一段内容)。
#   32K 上下文里早期读取会被压缩挤掉,重读同段是常见策略、换新区间是明确进展
#   (keep_b2 实锤:路径级封读把"换新区间"一并拒了,模型被推进 run_bash 死胡同),
#   所以窗口循环封签名不封路径;同签名阈值给 6,给压缩后重读留余量。
_READ_LOOP_TOOLS = ("read_file", "list_dir")
_SIG_WINDOW = collections.deque(maxlen=12)   # 只读工具的调用签名窗口(循环判定)
_CRAWL_BANNED = set()    # 路径级封读(normcase 绝对路径):限速/越界梯子专用
_SIG_BANNED = set()      # 签名级封读((name, args 规范 json)):循环窗口触发专用

CORE_TOOLS = [
 _f("create_file","Create or overwrite a file. Overwriting an existing larger file requires replace=true", P(path={"type":"string"},content={"type":"string"},replace={"type":"boolean"}),["path","content"]),
 _f("read_file","Read a file's content (optional start_line/end_line to read a range)", P(path={"type":"string"},start_line={"type":"number"},end_line={"type":"number"}),["path"]),
 _f("edit_file","Find-and-replace text in a file", P(path={"type":"string"},old={"type":"string"},new={"type":"string"}),["path","old","new"]),
 _f("list_dir","List files in a directory", P(path={"type":"string"}),["path"]),
 _f("run_bash","Run a command (cwd=workspace, no cd /workspace)", P(command={"type":"string"}),["command"]),
 _f("todo","Manage the task plan. action: create(plan), update(item done; index is 1-based), list", P(action={"type":"string","enum":["create","update","list"]},items={"type":"array","items":{"type":"string"}},index={"type":"number"},done={"type":"boolean"}),["action"]),
 _f("skills","List available skills, or load one by name to follow its instructions", P(action={"type":"string","enum":["list","load"]},name={"type":"string"}),["action"]),
 _f("enable_tools","Enable advanced tools on demand: append_file, delete_file, search_files, web_search, web_fetch, memory_store, memory_recall, mcp_call", P(tools={"type":"array","items":{"type":"string"}}),["tools"]),
 _f("finish","Declare the task complete with a short summary", P(summary={"type":"string"}),["summary"]),
]
ADVANCED_TOOLS = [
 _f("run_python","Run Python code with the bundled interpreter (cwd=workspace; pandas/numpy/PIL available). Use for docs/spreadsheet/image processing instead of bash one-liners", P(code={"type":"string"}),["code"]),
 _f("append_file","Append text to the end of a file", P(path={"type":"string"},content={"type":"string"}),["path","content"]),
 _f("delete_file","Delete a file (moved to .mingbird_trash/, recoverable)", P(path={"type":"string"}),["path"]),
 _f("search_files","Grep-like content search in a directory", P(path={"type":"string"},pattern={"type":"string"}),["path","pattern"]),
 _f("web_search","Search the web (Bing/Baidu), return titles+links+snippets", P(query={"type":"string"}),["query"]),
 _f("web_fetch","Fetch a URL: full text saved to sources/, return summary+path", P(url={"type":"string"}),["url"]),
 _f("web_search_multi","Parallel search multiple queries at once (fast)", P(queries={"type":"array","items":{"type":"string"}},max_results={"type":"number"}),["queries"]),
 _f("batch_tools","Batch-run multiple tool calls in parallel (fast): [{tool,args},...], merge results. Reduces round-trips.", P(calls={"type":"array","items":{"type":"object"}}),["calls"]),
 _f("memory_store","Save an important fact to long-term memory", P(text={"type":"string"}),["text"]),
 _f("memory_recall","Retrieve facts from memory relevant to a query", P(query={"type":"string"},limit={"type":"number"}),["query"]),
 _f("mcp_call","Call a tool exposed by an MCP server", P(server={"type":"string"},tool={"type":"string"},args={"type":"object"}),["server","tool"]),
 # v3.4.1:多模态本地 AI 编排工具(全部位于 ADVANCED_TOOLS,出厂 prefill 零增量;
 # 允许文本大模型作为大脑按需调度本地生图/生视频/TTS音频/STT转写/翻译/自定义 AI 服务)
 _f("list_ai_services","List configured local AI services (image/video/tts/stt/translate/custom) and defaults", P(kind={"type":"string"}),[]),
 _f("generate_image","Generate an image using a configured local image AI service (ComfyUI/sd-server/Forge) and save to workspace", P(prompt={"type":"string"},output_path={"type":"string"},service={"type":"string"},negative_prompt={"type":"string"},width={"type":"number"},height={"type":"number"},steps={"type":"number"},seed={"type":"number"},image_path={"type":"string"}),["prompt"]),
 _f("generate_video","Generate a video using a configured local video AI service (ComfyUI Wan2.2/LTX/Hunyuan or OpenAI-compat) and save to workspace", P(prompt={"type":"string"},output_path={"type":"string"},service={"type":"string"},image_path={"type":"string"},duration={"type":"number"},width={"type":"number"},height={"type":"number"},fps={"type":"number"},seed={"type":"number"}),["prompt"]),
 _f("text_to_speech","Synthesize speech audio (TTS) via a configured local TTS service (Kokoro/Speaches/CosyVoice/Fish-Speech) and save to workspace", P(text={"type":"string"},output_path={"type":"string"},service={"type":"string"},voice={"type":"string"},speed={"type":"number"},format={"type":"string"}),["text"]),
 _f("speech_to_text","Transcribe an audio file in workspace to text via a local STT service (Speaches/Whisper/built-in Sherpa)", P(audio_path={"type":"string"},service={"type":"string"},language={"type":"string"}),["audio_path"]),
 _f("translate_text","Translate text via a configured local translation service (LibreTranslate/DeepLX/local translation LLM)", P(text={"type":"string"},target_lang={"type":"string"},source_lang={"type":"string"},service={"type":"string"},output_path={"type":"string"}),["text","target_lang"]),
 _f("call_ai_service","Invoke any configured local AI service by id or name (supports custom services and switching engines mid-workflow)", P(service={"type":"string"},prompt={"type":"string"},input_text={"type":"string"},input_file={"type":"string"},output_path={"type":"string"},params={"type":"object"}),["service"]),
]
TOOLS = CORE_TOOLS  # 默认核心;enable_tools 后追加

# v3.4.1:工具参数键别名归一(小模型常把 path 写成 file_path、old 写成 old_string、
# command 写成 cmd;仅在规范键缺失时静默补齐,零 prefill 成本显著降低机械重试)
_PARAM_ALIASES = {
    "create_file":    {"file_path": "path", "filepath": "path", "filename": "path", "file": "path", "text": "content"},
    "read_file":      {"file_path": "path", "filepath": "path", "filename": "path", "file": "path",
                       "start": "start_line", "end": "end_line", "offset": "start_line"},
    "edit_file":      {"file_path": "path", "filepath": "path", "filename": "path", "file": "path",
                       "old_text": "old", "old_string": "old", "old_str": "old", "search": "old", "target": "old",
                       "new_text": "new", "new_string": "new", "new_str": "new", "replacement": "new"},
    "append_file":    {"file_path": "path", "filepath": "path", "filename": "path", "text": "content"},
    "delete_file":    {"file_path": "path", "filepath": "path", "filename": "path"},
    "list_dir":       {"dir": "path", "directory": "path", "folder": "path"},
    "search_files":   {"dir": "path", "directory": "path", "query": "pattern", "regex": "pattern", "text": "pattern"},
    "run_bash":       {"cmd": "command"},
    "run_python":     {"script": "code", "python": "code"},
    "text_to_speech": {"input": "text", "prompt": "text", "path": "output_path"},
    "speech_to_text": {"path": "audio_path", "file_path": "audio_path", "file": "audio_path", "input_file": "audio_path"},
    "generate_image": {"path": "output_path", "output": "output_path"},
    "generate_video": {"path": "output_path", "output": "output_path"},
    "translate_text": {"input": "text", "target": "target_lang", "source": "source_lang", "to": "target_lang"},
}

def _normalize_param_keys(name, args):
    """缺规范键时按别名表归一(已有规范键绝不覆盖)。"""
    if not isinstance(args, dict):
        return args
    amap = _PARAM_ALIASES.get(name)
    if not amap:
        return args
    out = dict(args)
    for alias, canon in amap.items():
        if canon not in out and alias in out:
            out[canon] = out.pop(alias)
    return out

# 规范工具声明序(v3.4.1 KV-cache 前缀稳定性:跨轮按固定顺序下发工具 schema,
# 避免 set 顺序抖动导致 llama-server/Ollama 整段 prefix cache 失效重算)
_CANONICAL_TOOL_ORDER = {
    d["function"]["name"]: idx
    for idx, d in enumerate(CORE_TOOLS + ADVANCED_TOOLS)
}

# ---------------- v3.0.0 工具参数类型校正(PydanticAI 式校验回喂) ----------------
# 小模型常把 number/boolean 参数传成字符串(todo index="1"/done="true",Cline ollama
# issue 群的同类坑),按内置 schema 静默校正;校正不了返回结构化错误喂回模型
# (错误里带参数名+期望类型+收到的值,模型可自救)。MCP 工具 schema 动态,不在此列。
_NUM_RE = re.compile(r"^[+-]?\d[\d_]*(\.[\d_]+)?$")
_ARG_TYPES = {d["function"]["name"]: {k: v.get("type")
               for k, v in d["function"].get("parameters", {}).get("properties", {}).items()}
              for d in CORE_TOOLS + ADVANCED_TOOLS}

def _coerce_args(name, args):
    """返回 (校正后的 args, 错误文本或 None)。只做字符串→数字/布尔的高频错型校正:
    可解析 → 静默校正;解析不了 → 结构化错误喂回(number/boolean 同一标准——
    boolean 乱串若静默放行,工具侧会按字符串真值误判)。非字符串形态(list/dict,
    如 todo 的 index 批量列表)一律放行,由工具自身校验兜底——schema 不表达运行时
    宽容特性;string/array/object 参数无校正语义,直接跳过。"""
    types = _ARG_TYPES.get(name)
    if not types or not isinstance(args, dict):
        return args, None
    out = dict(args)
    for k, want in types.items():
        if k not in out or want not in ("number", "boolean"):
            continue
        v = out[k]
        if not isinstance(v, str):
            continue
        s = v.strip()
        if s == "":
            # 可选字段填空串 = 未提供:旧版工具按 falsy 兜底(如 read_file 全量读取)。
            # v3.0.0 首版会报错,回归为放行(小模型高频写法)。
            continue
        if want == "number" and _NUM_RE.match(s):
            out[k] = float(s) if "." in s else int(s)
        elif want == "boolean" and s.lower() in ("true", "false", "1", "0"):
            out[k] = s.lower() in ("true", "1")
        else:
            return args, (f"[tool error: {name} 参数 {k} 需要 {want} 类型"
                          f"(收到字符串: {s[:40]}),请修正后重试。]")
    return out, None

SYSTEM = """You are an autonomous AI agent in a workspace directory.
JUDGE INTENT FIRST — 先判断用户意图,再决定怎么做:
- 闲聊/寒暄/介绍自己/一般知识问答(如"你好""你是谁""你能做什么""今天天气如何"):
  【直接用文字回答】,绝不调用任何工具,绝不建 todo,绝不创建文件或跑命令,然后调用 finish。
- 真正要干活的请求(写代码、改/建文件、分析数据、查资料、跑命令、修 bug):
  先调用 todo(action=create) 建编号计划,再逐步用工具执行,边做边更新 todo。
RULES:
- 别把"你好/你是干嘛的"当成任务去演示工具——直接回答即可。
- Actually DO the work with tools when it's a real task (write code, run it, fix errors until verified). Never just describe.
- Need web/memory/MCP/append/delete/search? Call enable_tools first, they then become available.
- Work only in the current directory (Windows). Never cd to absolute paths like /workspace — commands already run here; use relative paths.
- 主目录:{USER_HOME};保存到工作区外的位置(如桌面 {USER_HOME}/Desktop)直接用真实绝对路径(越界确认会放行),勿造假目录。
- Be concise in text; put large content in tool arguments. Call finish only when answered or fully verified done."""

# 平台行按实际 OS 生成(移植审查:POSIX 上注入"(Windows)"会持续误导小模型)
SYSTEM = SYSTEM.replace(
    "Work only in the current directory (Windows). Never cd to absolute paths like /workspace — commands already run here; use relative paths.",
    ("Work only in the current directory (Windows). Never cd to absolute paths like /workspace — commands already run here; use relative paths."
     if os.name == "nt" else
     "Work only in the current directory. Never cd outside it and never invent paths like C:\\ — commands already run here; use relative paths.")
)
# v2.0.0 通用修复(用户定调):小模型在工作区里不知道真实用户主目录,用户说"保存到
# 桌面/某盘路径"时只能猜相对路径,于是在工作区里造出假的 Desktop/ 文件夹。把运行时
# 真实主目录注入系统提示,任何工作区外的指定位置都能拼成真实绝对路径,由越界确认
# 流程放行。代码里只有占位符,不含任何具体路径。
SYSTEM = SYSTEM.replace("{USER_HOME}", os.path.expanduser("~") or "~")

# v2.0.3 语言跟随(issue #3):中文系统提示会让 Qwen 系模型在英文任务里跟风输出
# 中文。AGENT_LANG=en(英文 GUI/CLI 用户)时追加一句强制英文;默认不设=行为不变。
if os.environ.get("AGENT_LANG", "") == "en":
    SYSTEM += "\nAlways respond in English — user-facing text, todo items, and summaries."

# 问答模式:聊天级 prefill(根治小模型"加戏"死循环)。
# 根因:任务向系统提示+全量工具+Continue 注入,把"你好"逼成工具演示死循环。
# 问答 → 换聊天提示+只读工具,答完即停。
CHAT_SYSTEM = """You are Mingbird, a local AI assistant talking with the user.
- Answer directly, naturally, concisely. Chat like a person.
- Casual greetings or questions: a sentence or two is enough; no essays.
- Only use a tool when you truly need to look something up or read a file; otherwise reply in plain text.
- When done, stop. Don't repeat yourself, no self-promotion, no "here's what I can do" boilerplate.
你是鸣鸟(Mingbird),本地 AI 助手,正在和用户对话。
- 直接、自然、简洁地回答;像真人聊天。
- 普通寒暄/问句一句话或几句话即可,不要长篇大论。
- 只有需要查资料/读文件/搜索时才用工具,其余情况纯粹用文字回答。
- 回答完就结束,不要重复,不要自我展示,不要说"我能帮你做什么"这类套话。
- Reply in the language of the user's message. 用用户消息的语言回答;用户换语言,就跟着换。"""
# v2.0.3 问答模式同款:AGENT_LANG=en 时问答也强制英文(与任务模式 SYSTEM 同步)
if os.environ.get("AGENT_LANG", "") == "en":
    CHAT_SYSTEM += "\nAlways respond in English."

# ---- 回复语言检测(2026-11-11,用户裁决内置 fastText LID) ----
# 实锤链:中文问答提示让英文"hello"得到中文回答;双语平衡提示修好旗舰(35b 5/5)
# 但地板模型(2b)对裸问候词仍跟提示语言。统计 LID(fasttext/lingua)对裸词全部
# 失明("hello"=en@0.39/it@0.33,信息量不足是硬底),且会误标("Guten Tag…"
# 被判 en@0.81)——所以检测分三层,各司其职:
#   ①脚本层:文字系统与语言一一对应的(zh/ja/ko/el/he/th),确定性,零依赖;
#   ②问候/客套闭集表:裸词信息量不足,只能整句精确匹配闭集(功能词=封闭类,
#     与意图词表不同——祈使动词是开放类,枚举不尽;问候词各语言就那几个);
#   ③fastText lid.176.ftz(917KB,176 语):句子级才可靠,阈值 0.9 严进
#     (实测 <0.9 的全是不确定或误标,宁可不注入)。
# 产出=动态注入一行指名语言(平台块先例:不进出厂 prefill 钉,用户消息永不改写);
# 检测不出 → 不注入任何东西,双语提示里的镜像行兜底(探针实锤对句级输入足够)。
import unicodedata
_SCRIPT_RANGES = ((0xAC00, 0xD7A3, "ko"),   # 谚文
                  (0x3040, 0x30FF, "ja"),   # 平假名/片假名(有假名=日语)
                  (0x4E00, 0x9FFF, "zh"),   # 汉字(无假名时=中文;纯汉字日语极罕见)
                  (0x0370, 0x03FF, "el"),   # 希腊
                  (0x0590, 0x05FF, "he"),   # 希伯来
                  (0x0E00, 0x0E7F, "th"))   # 泰文
# 西里尔/阿拉伯等一符多语,不进脚本层,交给 fastText 句子级。
_GREETINGS = {
    "hi": "en", "hello": "en", "hey": "en", "yo": "en", "hiya": "en", "heya": "en",
    "hi there": "en", "hello there": "en", "hey there": "en",
    "thanks": "en", "thank you": "en", "thank u": "en", "thx": "en", "ty": "en",
    "ok": "en", "okay": "en", "yes": "en", "yeah": "en", "yep": "en", "yup": "en",
    "no": "en", "nah": "en", "nope": "en", "sure": "en", "sorry": "en",
    "bye": "en", "goodbye": "en", "good bye": "en", "goodnight": "en", "good night": "en",
    "good morning": "en", "good afternoon": "en", "good evening": "en",
    "see you": "en", "see ya": "en", "you re welcome": "en", "your welcome": "en",
    "bonjour": "fr", "bonsoir": "fr", "salut": "fr", "coucou": "fr", "merci": "fr",
    "ca va": "fr", "au revoir": "fr", "de rien": "fr",
    "hola": "es", "gracias": "es", "vale": "es", "adios": "es", "de nada": "es",
    "buenos dias": "es", "buenas tardes": "es", "buenas noches": "es", "buenas": "es",
    "hallo": "de", "danke": "de", "bitte": "de", "tschus": "de", "tschuss": "de",
    "guten tag": "de", "guten morgen": "de", "gute nacht": "de", "servus": "de",
    "ciao": "it", "grazie": "it", "prego": "it", "buongiorno": "it", "salve": "it",
    "ola": "pt", "obrigado": "pt", "obrigada": "pt", "tchau": "pt", "bom dia": "pt",
    "привет": "ru", "спасибо": "ru", "да": "ru", "нет": "ru", "пока": "ru",
    "здравствуйте": "ru", "доброе утро": "ru", "добрый день": "ru",
}
_LANG_NAMES = {"en": "English", "zh": "Chinese", "ja": "Japanese", "ko": "Korean",
               "fr": "French", "de": "German", "es": "Spanish", "it": "Italian",
               "pt": "Portuguese", "ru": "Russian", "ar": "Arabic", "hi": "Hindi",
               "th": "Thai", "vi": "Vietnamese", "id": "Indonesian", "ms": "Malay",
               "nl": "Dutch", "pl": "Polish", "tr": "Turkish", "sv": "Swedish",
               "no": "Norwegian", "da": "Danish", "fi": "Finnish", "el": "Greek",
               "he": "Hebrew", "cs": "Czech", "ro": "Romanian", "hu": "Hungarian",
               "uk": "Ukrainian", "fa": "Persian", "ur": "Urdu", "bn": "Bengali",
               "ta": "Tamil", "tl": "Tagalog", "ca": "Catalan", "hr": "Croatian",
               "sr": "Serbian", "sk": "Slovak", "bg": "Bulgarian", "sq": "Albanian",
               "ka": "Georgian", "hy": "Armenian", "ne": "Nepali", "si": "Sinhala",
               "km": "Khmer", "lo": "Lao", "my": "Burmese", "am": "Amharic",
               "af": "Afrikaans", "sw": "Swahili", "te": "Telugu", "ml": "Malayalam",
               "kn": "Kannada", "mr": "Marathi", "gu": "Gujarati", "pa": "Punjabi"}
_ft_lid = None      # 懒加载;加载失败=None(降级:脚本层+问候表+镜像行照常工作)
_ft_tried = False
_LID_FTZ = "model" + os.sep + "lid.176.ftz"

def _lid_model_path():
    # 打包版:PyInstaller datas 把 model/ 带进 _internal(=sys._MEIPASS,与 skills 同法);
    # 源码版:仓库根 model/。
    if getattr(sys, "frozen", False):
        base = getattr(sys, "_MEIPASS", "") or os.path.dirname(sys.executable)
        return os.path.join(base, _LID_FTZ)
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), _LID_FTZ)

def _lid_model():
    global _ft_lid, _ft_tried
    if _ft_tried:
        return _ft_lid
    _ft_tried = True
    try:
        import fasttext as _ftmod
        import warnings as _warn
        _warn.filterwarnings("ignore")
        _p = _lid_model_path()
        if _p and os.path.exists(_p):
            _ft_lid = _ftmod.load_model(_p)   # ~0.01s(quantized),进程内复用
    except Exception:
        _ft_lid = None   # 依赖缺失/模型缺失:静默降级,绝不影响主链路
    return _ft_lid

def _lang_norm(t):
    t = unicodedata.normalize("NFKD", str(t).strip().lower())
    t = "".join(c for c in t if not unicodedata.combining(c))   # 去变音符:sí→si, ça→ca
    t = re.sub(r"[^\w\s]", " ", t, flags=re.UNICODE)
    return " ".join(t.split())

def _detect_lang(text):
    """最近一条用户消息/任务指令的语言码,检测不出返回 None。绝不改写输入。"""
    t = str(text or "").strip()
    if len(t) < 1:
        return None
    for lo, hi, code in _SCRIPT_RANGES:      # ① 脚本层:确定
        if any(lo <= ord(c) <= hi for c in t):
            return code
    g = _GREETINGS.get(_lang_norm(t))        # ② 问候闭集:整句精确匹配
    if g:
        return g
    m = _lid_model()                          # ③ fastText 句子级:0.9 严进
    if m is not None:
        try:
            top = m.f.predict(t.replace("\n", " ")[:512], 1, 0.0, "strict")
        except Exception:
            return None
        if top:
            prob, label = top[0]
            code = str(label).replace("__label__", "")
            if prob >= 0.90 and code in _LANG_NAMES:
                return code
    return None

def _lang_line(mode, text):
    """检测成功 → 动态注入一行指名语言;失败/AGENT_LANG=en(v2.0.3 显式契约优先)
    → 空串(什么都不注)。用户消息零改写,出厂 prefill 零增量。"""
    if os.environ.get("AGENT_LANG", "") == "en":
        return ""
    code = _detect_lang(text)
    name = _LANG_NAMES.get(code) if code else None
    if not name:
        return ""
    if mode == "qa":
        return f"[回复语言] Respond in {name}."
    return f"[回复语言] Chat with the user in {name}."

# 交付物语言跟随任务:静态系统提示行,不向用户消息追加任何内容。
# 曾改为逐任务往 task 文本追加语言钉(CJK 占比二分为中/英)——2026-11-11 实锤:
# 钉文本里的"撰写"命中任务词表,把用户的"你好"判成任务,烧掉整轮;且中英二分
# 对其余语言的用户是错的。用户消息必须保持原样:任何追加都会污染意图判定/
# 原文回注/任务路由这一整条链。
SYSTEM += ("\n[交付物语言] Deliverable files are written in the same language "
           "as the task instruction. 交付物文件使用任务指令的语言撰写。")

# 问答模式可用工具:只读,绝不包含写文件/跑命令(防加戏)
def _chat_tool_defs():
    avail = {t["function"]["name"]: t for t in CORE_TOOLS + ADVANCED_TOOLS}
    names = ("read_file", "list_dir", "web_search", "web_fetch")
    return [avail[n] for n in names
            if n in avail and not (appconfig.offline_mode() and n in _ONLINE_TOOLS)]

# ============ v1.8.0 一键断网:联网工具装配过滤 ============
# offline mode 下这些工具不进 prefill(模型看不到=不会调用),url 型 MCP 整体跳过,
# 云端 provider 强制本地(v1.5.0 红线:断网承诺是"零出站",可被 netstat 验证)。
_ONLINE_TOOLS = {"web_search", "web_fetch", "web_search_multi", "batch_tools"}

def _filter_offline_tools(defs):
    """offline mode:剔除联网内置工具(装配层过滤,静态 prefill 同步变小)。"""
    if not appconfig.offline_mode():
        return defs
    return [t for t in defs if t["function"]["name"] not in _ONLINE_TOOLS]

# ============ 扁平 prefill:按类别按需加载工具(任务域分层) ============
# 基础工具(任何任务都需要):计划/读文件/技能/启用/收尾
_BASE_TOOLS = {"read_file", "list_dir", "todo", "skills", "enable_tools", "finish"}
# 类别 → 该类的工具(只在此类任务才加载)
_CATEGORY_TOOLS = {
    "文件": ["create_file", "edit_file", "append_file", "delete_file", "search_files"],
    "代码": ["run_bash", "run_python"],
    "网络": ["web_search", "web_fetch", "web_search_multi", "batch_tools"],
    "记忆": ["memory_store", "memory_recall"],
    "MCP":  ["mcp_call"],
    "多模态": ["list_ai_services", "generate_image", "generate_video",
               "text_to_speech", "speech_to_text", "translate_text", "call_ai_service"],
}
_CAT_KEYWORDS = {
    "代码": ("写", "代码", "程序", "脚本", "运行", "bash", "python", "编译", "函数", "模块",
             "修复", "重构", "调试", "实现", "测试", "执行", "算法", "计算", "程序", "报错"),
    "文件": ("创建", "建立", "生成", "文档", "文件", "目录", "整理", "改名", "删除",
             "编辑", "新建", "写入", "保存", "重命名", "组织"),
    "网络": ("搜索", "查", "调研", "网络", "网页", "资料", "新闻", "天气", "在线", "下载", "研究"),
    "记忆": ("记住", "回忆", "记忆", "存档", "之前"),
    "MCP":  ("mcp", "外部工具", "工具服务", "插件", "服务器", "api", "数据库"),
    "多模态": ("生图", "画图", "画一", "配图", "插画", "海报", "生视频", "视频", "动画",
               "配音", "朗读", "语音合成", "tts", "stt", "转写", "音频", "翻译",
               "comfyui", "image", "video", "speech", "audio", "translate", "ai服务", "工作流"),
}

_BUILD_TARGETS = ("网页版", "网站", "网页游戏", "游戏", "app", "小程序", "页面", "html", "前端",
                  "软件", "客户端")
def route_categories(text):
    """任务描述 → 相关类别集合。分类不确定时加载宽默认(文件+代码+网络),宁可多不可少。"""
    cats = set()
    low = (text or "").lower()
    for cat, kws in _CAT_KEYWORDS.items():
        if cat == "多模态":
            # 仅当本机实际配置了扩展 AI 服务时才路由进多模态工具,
            # 未配置用户保持与历史版本完全一致的工具面与零额外 token 开销。
            if local_ai.has_any_service() and any(k in low for k in kws):
                cats.add(cat)
            continue
        if any(k in text for k in kws):
            cats.add(cat)
    if "代码" in cats:
        cats.add("文件")   # 写代码必然要建/改文件
    if "多模态" in cats:
        cats.update(("文件", "代码"))   # 多模态工作流常需写脚本/拼装媒体产物
    # issue #8:"帮我做个网页版贪吃蛇"只命中"网页"→仅网络类,工具面里没有 create_file,
    # 比完全没命中(宽默认)还窄。带建站/建应用类目标词=要落文件+跑命令,补齐。
    if cats and any(k in low for k in _BUILD_TARGETS):
        cats.update(("文件", "代码"))
    if not cats:
        cats = {"文件", "代码", "网络"}
    return cats

def tools_for_categories(cats, active=None, extra=None):
    """按类别过滤工具定义(只暴露相关工具 → prefill 更小 → 更快)。
    自动启用该类别的工具(替代手动 enable_tools)。extra=模型 enable_tools 补充的工具名。
    v3.4.1:内置工具按声明序输出、MCP 工具按名字排序,确保跨轮工具前缀稳定(KV 缓存命中)。"""
    active = active if active is not None else _active_tools
    avail = {t["function"]["name"]: t for t in CORE_TOOLS + ADVANCED_TOOLS}
    names = set(_BASE_TOOLS)
    for c in cats:
        names.update(_CATEGORY_TOOLS.get(c, []))
    if extra:
        names.update(extra)
    names -= _disabled_tools   # 被禁用的工具不再装配(否则每轮按类别还原)
    active_names = {t["function"]["name"] for t in active}
    for n in sorted(names, key=lambda k: _CANONICAL_TOOL_ORDER.get(k, 9999)):
        if n in avail and n not in active_names:
            active.append(avail[n])
    result = sorted(
        [t for t in active if t["function"]["name"] in names],
        key=lambda t: _CANONICAL_TOOL_ORDER.get(t["function"]["name"], 9999),
    )
    mcp_defs = sorted(
        mcp_tool_defs(cats, extra=extra),
        key=lambda t: str(t.get("function", {}).get("name", "")),
    )
    result += mcp_defs   # 扁平并入该类别下的 MCP 工具(真实工具,模型直接调用)
    return _filter_offline_tools(result)

# ---------------- 记忆 ----------------
def _atomic_write_json(path, obj):
    """原子写 JSON:先写 .tmp 再 os.replace。进程被杀(如 GUI"停止"=taskkill /F /T)
    落在写盘中途时,截断的是 tmp,正式文件保持上一次完整状态——否则被截断的
    session.json 永远无法 load,整个会话丢失。"""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)

def load_memory():
    try:
        return json.load(open(MEMORY_FILE, encoding="utf-8"))
    except Exception:
        return []
def save_memory(mem):
    _atomic_write_json(MEMORY_FILE, mem)
def memory_store(text):
    mem = load_memory()
    mem.append({"text": text, "ts": time.strftime("%Y-%m-%d %H:%M")})
    save_memory(mem)
    return f"[saved {len(mem)} facts]"
def memory_recall(query, limit=3):
    mem = load_memory()
    qw = set(re.findall(r"[\w一-鿿]+", query.lower()))
    scored = []
    for m in mem:
        words = set(re.findall(r"[\w一-鿿]+", m["text"].lower()))
        scored.append((len(qw & words), m["text"], m.get("ts","")))
    scored.sort(reverse=True)
    hits = [f"[{ts}] {t}" for s,t,ts in scored if s>0][:limit] or [m["text"] for m in mem[-3:]]
    return "\n".join(hits) if hits else "(no memory)"

# ---------------- Todo ----------------
def todo_file(workdir):
    return os.path.join(workdir, "todo.json")
def load_todo(workdir):
    """读取计划,必须返回 list[dict]({item, done}),任何形状都不抛异常。

    模型可能绕过 todo 工具直接覆写 todo.json(实测:写成
    {"status":"complete","tasks":[{"id","name","status"}...]}),也可能把 items
    写成字符串数组。若把 dict 放行,消费方 for x in t 迭代出字符串键,
    x.get() 直接 AttributeError 终止整个任务——所以这里做形状归一化:
    顶层 dict 优先取 tasks/items/plan/steps/todo 键,元素为字符串或
    {name/task/text/title/step/desc, status} 时归一成 {item, done}。"""
    try:
        t = json.load(open(todo_file(workdir), encoding="utf-8"))
    except Exception:
        return []
    if isinstance(t, dict):
        for k in ("tasks", "items", "plan", "steps", "todo"):
            v = t.get(k)
            if isinstance(v, list):
                t = v
                break
        else:
            return []
    if not isinstance(t, list):
        return []
    out = []
    for x in t:
        if isinstance(x, str):
            out.append({"item": x, "done": False})
            continue
        if not isinstance(x, dict):
            continue
        if "item" not in x:
            for k in ("name", "task", "text", "title", "step", "desc"):
                if isinstance(x.get(k), str):
                    st = str(x.get("status", "")).lower()
                    x = {"item": x[k],
                         "done": st in ("completed", "done", "true", "finished")}
                    break
        if "item" in x:
            out.append(x)
    return out
def save_todo(workdir, t):
    _atomic_write_json(todo_file(workdir), t)
def format_todo_lines(t):
    """todo 列表 → "[x]/[ ] N. 条目" 文本(harness 回执与 GUI 计划面板共用,保证两侧一致)。"""
    return "\n".join(f"{'[x]' if x.get('done') else '[ ]'} {i}. {x.get('item','')}"
                     for i, x in enumerate(t, 1))
def load_todo_str(workdir):
    t=load_todo(workdir)
    if not t: return "(todo list empty)"
    return format_todo_lines(t)
def todo_progress(t):
    """(已完成数, 总数)。todo.json 缺失/为空 → (0, 0)。"""
    t = t or []
    return sum(1 for x in t if x.get("done")), len(t)

# ---------------- 网页 ----------------
def _search_backends():
    """搜索后端可配置(逗号分隔 URL 列表,env AGENT_SEARCH_BACKENDS)。
    默认国内双后端不变;国际场景配带市场参数的模板,如
    https://www.bing.com/search?setmkt=en-US&setlang=en&q={query}
    ({query} 占位符:不带占位符按 q= 参数传;市场参数否则按出口 IP 定位,
    会拿到错误语言的结果)。URL 按 baidu/bing 分选择器解析,兼容 b_algo 即可。"""
    raw = (os.environ.get("AGENT_SEARCH_BACKENDS") or "").strip()
    if raw:
        return tuple(u.strip() for u in raw.split(",") if u.strip())
    return ("https://cn.bing.com/search", "https://www.baidu.com/s")

def _offline_refuse(tool):
    """断网模式下的统一出站闸(纵深防御,v3.1.7)。
    装配层过滤(_filter_offline_tools/_chat_tool_defs)只是"不诱惑模型",不是安全
    边界——模型幻觉、旧会话残留、batch_tools 内部串联都可能绕过装配层直达工具本体。
    零出站承诺必须在"真正会发请求的函数入口"兑现,才对得起 netstat 可验。"""
    if appconfig.offline_mode():
        return (f"[{tool} 在断网模式下不可用(一键断网=零出站承诺)。"
                f"请用工作区已有信息和你的知识回答;确需联网请用户关闭断网模式。]")
    return None

def web_search(query, max_results=5):
    _r = _offline_refuse("web_search")
    if _r: return _r
    import requests
    from bs4 import BeautifulSoup
    hd = {"User-Agent":"Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    last_err = ""
    for url in _search_backends():
        key = _cache_key("search", url.split("//")[-1], query, max_results)
        cached = _cache_get(key)
        if cached:
            return cached
        try:
            if "{query}" in url:
                import urllib.parse as _up
                r = requests.get(url.replace("{query}", _up.quote_plus(query)), headers=hd, timeout=20)
            else:
                r = requests.get(url, params={"q": query}, headers=hd, timeout=20)
            soup = BeautifulSoup(r.text, "html.parser")
            out = []
            lis = soup.select("div.result.c-container") if "baidu" in url else soup.select("li.b_algo")
            for li in lis[:max_results]:
                a = li.select_one("h2 a") or li.select_one("h3 a")
                if not a: continue
                t = a.get_text(strip=True); h = a.get("href","")
                cap = li.select_one(".b_caption p") or li.select_one("p") or li.select_one(".c-abstract")
                sn = cap.get_text(strip=True)[:200] if cap else ""
                if t: out.append(f"• {t}\n  {h}\n  {sn}")
            if out:
                result = "\n".join(out)
                _cache_set(key, result)
                return result
        except Exception as e:
            last_err = str(e)[:80]
    return f"[web_search error: {last_err}]"
def web_search_multi(queries, max_results=3):
    """并行检索多个查询(线程池),合并结果。独立查询并发执行,显著提速。
    返回: 每个查询的结果块(带查询标签)。单个失败不影响整体。"""
    _r = _offline_refuse("web_search_multi")
    if _r: return _r
    if not queries:
        return "[web_search_multi: 需提供 queries 数组]"
    import concurrent.futures as _cf
    results = {}
    with _cf.ThreadPoolExecutor(max_workers=min(6, len(queries))) as ex:
        futs = {ex.submit(web_search, q, max_results): q for q in queries}
        for fut in _cf.as_completed(futs):
            q = futs[fut]
            try:
                results[q] = fut.result()
            except Exception as e:
                results[q] = f"[error: {e}]"
    parts = []
    for q in queries:
        parts.append(f"### 查询: {q}\n{results.get(q, '(failed)')}")
    return "\n\n".join(parts)

def batch_tools(calls, workdir, crawl_state=None):
    """批处理编排:一次执行多个工具调用,合并结果(减少 agent round-trip)。
    输入: [{"tool": "read_file", "args": {...}}, {"tool": "web_search", "args": {...}}, ...]
    - 网络/检索类工具(web_search/web_fetch/web_search_multi/mcp_call)并行执行(提速)
    - 文件/命令类工具串行执行(保依赖,避免 create 后立即 read 的竞态)
    每个子调用仍走 run_tool(含安全门/路径边界),单个失败不影响整体。
    限制: 最多 8 个;禁止嵌套 batch_tools。"""
    _r = _offline_refuse("batch_tools")
    if _r: return _r
    if not calls or not isinstance(calls, list):
        return "[batch_tools: 需提供 calls 数组,形如 [{tool, args}, ...]]"
    calls = calls[:8]   # 并发上限
    # 禁止嵌套
    if any(isinstance(c.get("tool"), str) and c.get("tool") == "batch_tools" for c in calls):
        return "[batch_tools: 禁止嵌套 batch_tools]"
    _PARALLEL_SAFE = ("web_search", "web_fetch", "web_search_multi", "mcp_call")
    import concurrent.futures as _cf
    results = {}
    def _one(c):
        try:
            tool = c.get("tool", ""); args = c.get("args", {}) or {}
            r = run_tool(tool, args, workdir, crawl_state=crawl_state)
            return str(r)[:2000]
        except Exception as e:
            return f"[batch error: {e}]"
    # 网络类并行,文件类串行(保依赖)
    parallel = [(i, c) for i, c in enumerate(calls) if c.get("tool") in _PARALLEL_SAFE]
    serial = [(i, c) for i, c in enumerate(calls) if c.get("tool") not in _PARALLEL_SAFE]
    if parallel:
        with _cf.ThreadPoolExecutor(max_workers=min(8, len(parallel))) as ex:
            futs = {ex.submit(_one, c): i for i, c in parallel}
            for fut in _cf.as_completed(futs):
                results[futs[fut]] = fut.result()
    for i, c in serial:
        results[i] = _one(c)
    parts = []
    for i, c in enumerate(calls):
        tool = c.get("tool", "?")
        parts.append(f"### [{i+1}] {tool}\n{results.get(i, '(failed)')}")
    return "\n\n".join(parts)

def web_fetch(url, workdir=None):
    """抓取网页:全量落盘 + 摘要进上下文 + 缓存。
    科研场景要求"读越多原文越好"——不截断丢弃全文,而是:
    1) 全文写入 workdir/sources/<hash>.txt(完整保留,模型可 read_file 精读任意部分)
    2) 返回 800 字摘要 + 文件路径(摘要进上下文,省 token)
    3) 磁盘缓存:同 URL 命中直接返回,不重复网络请求
    返回格式: 摘要文本 + '\n[全文已存: sources/xxx.txt,需要细节用 read_file 读取]'
    """
    _r = _offline_refuse("web_fetch")
    if _r: return _r
    key = _cache_key("fetch", url)
    cached = _cache_get(key)
    if cached:
        return cached
    try:
        import requests
        from bs4 import BeautifulSoup
        r = requests.get(url, headers={"User-Agent":"Mozilla/5.0"}, timeout=25)
        soup = BeautifulSoup(r.text, "html.parser")
        for t in soup(["script","style","nav","footer","header","noscript"]): t.decompose()
        full = soup.get_text(" ", strip=True)
        if not full:
            return f"[web_fetch error: 页面无文本内容]"
        # 1) 全量落盘(完整保留,供按需精读)
        src_dir = ""
        if workdir:
            src_dir = os.path.join(workdir, "sources")
            os.makedirs(src_dir, exist_ok=True)
            fname = f"fetch_{key}.txt"
            with open(os.path.join(src_dir, fname), "w", encoding="utf-8") as f:
                f.write(f"URL: {url}\n\n{full}")
        # 2) 摘要进上下文(前 800 字,保留关键信息)
        summary = full[:800]
        note = f"\n[全文已存: sources/fetch_{key}.txt ({len(full)} 字符)。需要细节时用 read_file 读取对应部分。]"
        if workdir:
            out = summary + note
        else:
            out = summary[:6000]
        _cache_set(key, out)
        return out
    except Exception as e:
        return f"[web_fetch error: {e}]"

# ---------------- Skills(渐进式披露) ----------------
def _skill_bases(workdir):
    bases = [os.path.join(workdir,"skills"), SKILLS_DIR_HOME,
             os.path.join(os.path.dirname(os.path.abspath(__file__)), "skills")]
    if getattr(sys, "frozen", False):
        # 安装版也认 EXE 旁的 skills(GUI 技能列表列出的目录必须都能加载,#6)
        bases.insert(2, os.path.join(os.path.dirname(sys.executable), "skills"))
    return bases
def _skill_frontmatter(path):
    """SKILL.md(agentskills.io 标准格式)frontmatter → (name, description)。
    解析失败返回 (None, "")。name 缺省时用目录名。"""
    try:
        head = read_text(path)[:2000]
    except Exception:
        return None, ""
    m = re.match(r"^\s*---\s*\n(.*?)\n---", head, re.S)
    if not m:
        return None, ""
    fm = m.group(1)
    nm = re.search(r"^name:\s*(.+)$", fm, re.M)
    ds = re.search(r"^description:\s*(.+)$", fm, re.M)
    name = nm.group(1).strip().strip('"\'') if nm else None
    desc = ds.group(1).strip().strip('"\'')[:120] if ds else ""
    return name, desc

def _skill_body(text):
    """剥掉 SKILL.md 的 frontmatter——渐进披露:frontmatter 是元数据(name/
    description 已进列表),正文才是激活阶段要给模型的内容。"""
    m = re.match(r"^\s*---\s*\n.*?\n---\s*\n?", text, re.S)
    return text[m.end():] if m else text

def find_skill(name, workdir):
    for base in _skill_bases(workdir):
        for ext in (".md", ".txt", ".py"):
            p = os.path.join(base, name + ext)
            if os.path.exists(p): return p
    # v3.1.6:agentskills.io 文件夹形态 <base>/<name>/SKILL.md;目录名与
    # frontmatter name 不一致时也认 frontmatter(标准允许)。
    for base in _skill_bases(workdir):
        p = os.path.join(base, name, "SKILL.md")
        if os.path.exists(p): return p
        if os.path.isdir(base):
            for d in os.listdir(base):
                sp = os.path.join(base, d, "SKILL.md")
                if os.path.exists(sp) and _skill_frontmatter(sp)[0] == name:
                    return sp
    return None
def skill_desc(path):
    """从 frontmatter 取 description 一句话(供 list 用,省 token)。"""
    try:
        head = open(path, encoding="utf-8").read(600)
    except Exception:
        try: head = open(path, encoding="gbk").read(600)
        except Exception: return ""
    m = re.search(r"description:\s*(.+)", head)
    if m: return m.group(1).strip().strip('"').strip("'")[:120]
    for line in head.splitlines():
        line = line.strip()
        if line and not line.startswith(("#","-","---")):
            return line[:120]
    return ""
def list_skills(workdir):
    seen = {}
    for base in _skill_bases(workdir):
        if os.path.isdir(base):
            for f in os.listdir(base):
                p = os.path.join(base, f)
                if f.endswith((".md",".txt",".py")):
                    name = f.rsplit(".",1)[0]
                    if name not in seen:
                        seen[name] = skill_desc(p)
                elif os.path.isdir(p) and os.path.isfile(os.path.join(p, "SKILL.md")):
                    # v3.1.6:标准技能文件夹;列表只露 name+description(渐进披露第一段)
                    fm_name, desc = _skill_frontmatter(os.path.join(p, "SKILL.md"))
                    name = fm_name or f
                    if name not in seen:
                        seen[name] = desc or skill_desc(os.path.join(p, "SKILL.md"))
    if not seen: return "(none)"
    return "\n".join(f"• {n}: {d}" if d else f"• {n}" for n,d in sorted(seen.items()))
def load_skill(name, workdir):
    p = find_skill(name, workdir)
    if not p:
        return f"[skill '{name}' not found. Available: {list_skills(workdir)}]"
    body = read_text(p)
    if os.path.basename(p) == "SKILL.md":
        body = _skill_body(body)   # 标准格式剥 frontmatter,只给正文
    return f"### SKILL: {name}\n{body}"

# ---------------- MCP ----------------
def load_mcp_servers():
    try:
        return json.load(open(MCP_CONFIG, encoding="utf-8"))
    except Exception:
        return {}
def mcp_call(server, tool, args):
    cfg = load_mcp_servers().get(server)
    if not cfg:
        return f"[MCP server '{server}' not configured. Edit {MCP_CONFIG}: {{\"{server}\":{{\"command\":\"...\",\"args\":[...]}}}}]"
    # v3.1.7:断网模式禁止远程(HTTP) MCP——装配层已把 url 型服务器整体跳过,但
    # is_mcp_tool 在派发闸被豁免,模型若从旧会话/幻觉里调过来会直达网络。零出站
    # 必须在真正发请求的这里拦(stdio 本地进程不受影响)。
    if cfg.get("url") and appconfig.offline_mode():
        return (f"[mcp_call error: 断网模式下禁用远程(HTTP) MCP 服务器 '{server}'"
                f"(一键断网=零出站承诺)。请用工作区已有信息;确需联网请用户关闭断网模式。]")
    # v3.1.6:stdio 服务器优先走常驻 broker(spawn+握手只付一次);任何异常落回
    # 原单次路径——兜底永不丢。AGENT_MCP_BROKER=0 整体关闭。
    if _BROKER_ENABLED and not cfg.get("url"):
        try:
            return _broker_call(server, tool, args)
        except Exception as e:
            print(f"[MCP broker 路径失败,回退单次调用: {type(e).__name__} {str(e)[:100]}]", flush=True)
    try:
        from mcp import ClientSession
        url = cfg.get("url")
        async def _call(session):
            await session.initialize()
            try:
                # MCP 调用加超时(60s),防止卡死的服务器无限阻塞 agent
                res = await asyncio.wait_for(session.call_tool(tool, args or {}), timeout=60)
            except asyncio.TimeoutError:
                return f"[mcp_call error: 工具 {tool} 调用超时(60s)。服务器可能卡死,请换其他工具或稍后重试。]"
            except Exception as e:
                # 参数校验失败 → 返回该工具期望的参数名,帮模型下次猜对
                try:
                    tools = (await session.list_tools()).tools
                    for t in tools:
                        if t.name == tool:
                            props = t.inputSchema.get("properties", {})
                            names = ", ".join(props.keys())
                            return f"[mcp_call error: {e}] 工具 {tool} 期望参数: {names or '(无参数)'}"
                except Exception:
                    pass
                return f"[mcp_call error: {e}]"
            txt = res.content[0].text if res.content and hasattr(res.content[0],"text") else str(res)
            return txt[:4000]
        async def _run():
            if url:
                from mcp.client.streamable_http import streamablehttp_client
                async with streamablehttp_client(url, headers=cfg.get("headers")) as (read, write, _sid):
                    async with ClientSession(read, write) as session:
                        return await _call(session)
            else:
                from mcp import StdioServerParameters
                from mcp.client.stdio import stdio_client
                params = StdioServerParameters(command=cfg["command"], args=cfg.get("args",[]), env=cfg.get("env"))
                async with stdio_client(params) as (read, write):
                    async with ClientSession(read, write) as session:
                        return await _call(session)
        # v2.0.0:整体加超时——旧版 stdio 握手无上限,npx/uvx 类启动器卡住时
        # mcp_call 无限阻塞、agent 直接假死(2026-10-06 复盘)。超时返回错误
        # 文本让模型换路,不再挂死整个任务。
        try:
            return asyncio.run(asyncio.wait_for(_run(), timeout=120))
        except (asyncio.TimeoutError, TimeoutError):
            return ("[mcp_call error: 服务器启动或握手超时(120s)。该 MCP server "
                    "可能卡死或启动极慢,请改用其他工具完成本步。]")
    except Exception as e:
        return f"[mcp_call error: {e}]"

# ---------------- MCP 常驻 broker(v3.1.6) ----------------
# 探测侧的税 v2.0.0 已还(并行+盘缓存);剩下的税是 mcp_call 每次调用重新 spawn
# stdio 服务器 + initialize(实测每调用 1.7~5.7s)。broker = 每个 stdio 服务器一条
# 常驻进程:spawn/握手一次,tools/list 缓存在会话内,call_tool 按 id 关联响应。
# 任何失败自动落回下方原单次路径(spawn 兜底永不丢);AGENT_MCP_BROKER=0 可关闭。
import threading as _TH
import atexit as _AE
_BROKER: dict = {}
_BROKER_LOCK = _TH.Lock()
_BROKER_IDLE_S = 600            # 空闲超 10 分钟的会话回收(资源有界)
_BROKER_ENABLED = os.environ.get("AGENT_MCP_BROKER", "1") != "0"

class _StdioSession:
    """常驻 stdio MCP 会话:裸 JSON-RPC(与 _probe_stdio 同款协议,不依赖 mcp
    库,拿得住进程句柄),reader 线程按 id 分发响应。进程死亡自动标死;调用方
    见死即弃、走兜底。"""
    def __init__(self, name, cfg, handshake_timeout=10):
        self.name = name
        self._dead = False
        self._tools = None
        self._next_id = 0
        self._resp = {}
        self._lock = _TH.Lock()
        self.last_used = time.time()
        env = dict(os.environ)
        env.update({str(k): str(v) for k, v in (cfg.get("env") or {}).items()})
        self.proc = subprocess.Popen(
            [cfg["command"]] + list(cfg.get("args", [])),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, env=env, creationflags=NOWIN)
        t = _TH.Thread(target=self._read_loop, daemon=True)
        t.start()
        r = self._request("initialize", {
            "protocolVersion": "2024-11-05", "capabilities": {},
            "clientInfo": {"name": "mingbird", "version": "3"}}, timeout=handshake_timeout)
        if r is None:
            self.close()
            raise RuntimeError(f"{name} initialize 失败/超时")
        self._notify("notifications/initialized")
        print(f"[MCP broker] {name} 常驻会话就绪(pid {self.proc.pid})", flush=True)

    def _read_loop(self):
        try:
            for ln in self.proc.stdout:
                try: msg = json.loads(ln)
                except Exception: continue
                slot = self._resp.get(msg.get("id"))
                if slot is not None:
                    slot["data"] = msg.get("result", {"__error__": msg.get("error")})
                    slot["ev"].set()
        except Exception:
            pass
        finally:
            self._dead = True
            for slot in list(self._resp.values()):
                slot["ev"].set()

    def _request(self, method, params=None, timeout=60):
        with self._lock:
            if self._dead: return None
            self._next_id += 1
            rid = self._next_id
            slot = {"ev": _TH.Event(), "data": None}
            self._resp[rid] = slot
            try:
                self.proc.stdin.write((json.dumps(
                    {"jsonrpc": "2.0", "id": rid, "method": method,
                     "params": params or {}}) + "\n").encode("utf-8"))
                self.proc.stdin.flush()
            except Exception:
                self._resp.pop(rid, None)
                self._dead = True
                return None
        if not slot["ev"].wait(timeout):
            with self._lock: self._resp.pop(rid, None)
            return None
        with self._lock: self._resp.pop(rid, None)
        return slot["data"]

    def _notify(self, method):
        with self._lock:
            try:
                self.proc.stdin.write((json.dumps(
                    {"jsonrpc": "2.0", "method": method}) + "\n").encode("utf-8"))
                self.proc.stdin.flush()
            except Exception:
                self._dead = True

    def list_tools(self, timeout=30):
        if self._tools is not None:
            return self._tools
        r = self._request("tools/list", timeout=timeout)
        if r is None:
            return None
        self._tools = (r or {}).get("tools") or []
        return self._tools

    def call_tool(self, tool, args, timeout=60):
        self.last_used = time.time()
        return self._request("tools/call", {"name": tool, "arguments": args or {}},
                             timeout=timeout)

    def alive(self):
        return (not self._dead) and self.proc.poll() is None

    def close(self):
        self._dead = True
        if self.proc.poll() is None:
            _kill_proc_tree(self.proc)
        try:
            self.proc.stdin.close(); self.proc.stdout.close()
        except Exception:
            pass

def _broker_key(cfg):
    return json.dumps([cfg.get("command"), cfg.get("args"), cfg.get("env")],
                      sort_keys=True, ensure_ascii=False)

def _broker_get(name, cfg, handshake_timeout=10):
    """取或建常驻会话;死会话/空闲会话顺手回收。失败抛异常(调用方兜底)。"""
    with _BROKER_LOCK:
        for k in list(_BROKER):
            sess = _BROKER[k]
            if not sess.alive() or time.time() - sess.last_used > _BROKER_IDLE_S:
                sess.close(); _BROKER.pop(k, None)
        key = name + "|" + _broker_key(cfg)
        sess = _BROKER.get(key)
        if sess is not None and sess.alive():
            return sess
        sess = _StdioSession(name, cfg, handshake_timeout=handshake_timeout)
        _BROKER[key] = sess
        return sess

def _broker_drop(name, cfg):
    with _BROKER_LOCK:
        sess = _BROKER.pop(name + "|" + _broker_key(cfg), None)
        if sess is not None:
            sess.close()

def _broker_close_all():
    with _BROKER_LOCK:
        for k in list(_BROKER):
            try: _BROKER[k].close()
            except Exception: pass
        _BROKER.clear()

_AE.register(_broker_close_all)   # 退出必杀整树:绝不留孤儿 MCP 进程

def _broker_call(server, tool, args):
    """broker 路径:失败抛异常,mcp_call 落回单次路径。"""
    cfg = load_mcp_servers().get(server)
    if not cfg or cfg.get("url"):
        raise RuntimeError("非 stdio 服务器")
    sess = _broker_get(server, cfg)
    r = sess.call_tool(tool, args, timeout=60)
    if r is None:
        _broker_drop(server, cfg)
        raise RuntimeError("会话无响应(超时或进程死亡)")
    if isinstance(r, dict) and "__error__" in r:
        err = r.get("__error__") or {}
        msg = err.get("message") if isinstance(err, dict) else str(err)
        names = ""
        try:   # 参数校验失败 → 回喂期望参数名(与单次路径同款体验)
            for t in (sess.list_tools() or []):
                if t.get("name") == tool:
                    props = ((t.get("inputSchema") or {}).get("properties") or {})
                    names = ", ".join(props.keys())
        except Exception:
            pass
        return f"[mcp_call error: {msg}] 工具 {tool} 期望参数: {names or '(无参数)'}"
    content = (r or {}).get("content") or []
    txt = "".join(c.get("text") or "" for c in content
                  if isinstance(c, dict) and c.get("type") == "text")
    if not txt:
        txt = json.dumps(r, ensure_ascii=False)[:4000]
    return txt[:4000]

# ============ MCP 打散重组 + 扁平化(每个工具独立并入类别,模型直接调用) ============
# mcp.json 每个服务器可声明 "categories"(该服务器工具的默认类别);
# "大而全"的服务器可再给每个工具单独打标:
#   "tools": {"read_file":["文件"], "search_web":["网络"], "exec_sql":["代码"]}
# 未声明类别的工具默认归入 "MCP" 类。任务路由到某类别时,该类别下的 MCP 工具
# 以真实工具定义(名称 = "服务器.工具名",带压缩 schema)扁平加载进 prefill,
# 模型原生直接调用;派发器自动路由到对应 MCP 服务器。
_MCP_CACHE = {"t": 0, "data": None}
_MCP_TTL = 300   # 探测结果缓存秒数(探测要拉起 stdio 进程,贵)
_MCP_CACHE_FILE = os.path.join(AGENT_HOME, "mcp_manifest_cache.json")  # 磁盘持久化缓存
# 探测代价高(拉起多个 stdio 进程 ~7s),缓存写盘避免每次 agent 进程都重新探测。
# 通用原则:配置没变 → 直接用缓存;force=True 或 TTL 过期 → 重新探测。不绑定任何服务器。

def _load_mcp_cache_disk():
    """读磁盘缓存。返回 (ts, data) 或 (0, None)。损坏/缺失返回空。"""
    try:
        if os.path.exists(_MCP_CACHE_FILE):
            d = json.load(open(_MCP_CACHE_FILE, encoding="utf-8"))
            return float(d.get("ts", 0)), d.get("data")
    except Exception:
        pass
    return 0, None

def _save_mcp_cache_disk(data, ts=None):
    """把探测结果写盘(含时间戳)。失败静默(缓存只是加速,不阻塞)。
    v2.0.0:ts 可指定——探测有失败时写缩短的 TTL,让下次尽快重试。"""
    try:
        os.makedirs(AGENT_HOME, exist_ok=True)
        json.dump({"ts": ts if ts is not None else time.time(), "data": data},
                  open(_MCP_CACHE_FILE, "w", encoding="utf-8"), ensure_ascii=False)
    except Exception:
        pass

def mcp_server_categories(name, cfg):
    cats = cfg.get("categories") if isinstance(cfg, dict) else None
    if not cats:
        return ["MCP"]
    return [str(c) for c in cats if c in _CAT_KEYWORDS or c == "MCP"]

def _compact_schema(js):
    """MCP JSON Schema → 压缩版(只留参数名+类型+必填,省 token)。"""
    if not isinstance(js, dict):
        return {"type": "object", "properties": {}, "required": []}
    props = {}
    for k, v in (js.get("properties") or {}).items():
        t = v.get("type") if isinstance(v, dict) else None
        if t:
            props[k] = {"type": t}
    req = js.get("required") or list(props.keys())
    if len(props) > 8:            # 参数过多只留必填,防 prefill 膨胀
        props = {k: props[k] for k in req if k in props}
    return {"type": "object", "properties": props, "required": req}

def _kill_proc_tree(proc):
    """v2.0.0:按进程树杀(Windows taskkill /T;POSIX 进程组杀)。探测/调用
    超时的 MCP server 用它收尸——旧版 wait_for 超时只取消协程,Windows 下
    子进程泄漏成僵尸(2026-10-06 实测残留 6 个)。"""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True, shell=False, creationflags=NOWIN)
        else:
            import signal as _sig
            try: os.killpg(os.getpgid(proc.pid), _sig.SIGKILL)
            except Exception: proc.kill()
    except Exception:
        try: proc.kill()
        except Exception: pass

def _probe_stdio(cfg, timeout=10):
    """v2.0.0 手写 stdio 探测:直接 Popen 起服务器,行分隔 JSON-RPC 走
    initialize → tools/list;超时拿得住 Popen 句柄,按进程树硬杀。
    返回 None=失败/超时(区别于 []=成功且无工具)。
    整体异常防护:spawn 失败(可执行文件缺失/权限)也是 None,绝不向上抛——
    单元测试环境的 PATH 里未必有 uvx/npx,探测失败不该炸 mcp_manifest。"""
    import queue as _q, threading as _th
    proc = None
    try:
        env = dict(os.environ)
        env.update({str(k): str(v) for k, v in (cfg.get("env") or {}).items()})
        proc = subprocess.Popen([cfg["command"]] + list(cfg.get("args", [])),
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, env=env,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        box = _q.Queue()
        def _reader():
            try:
                for ln in proc.stdout:
                    box.put(ln)
            except Exception:
                pass
            finally:
                box.put(None)
        _th.Thread(target=_reader, daemon=True).start()
        def _send(obj):
            proc.stdin.write((json.dumps(obj) + "\n").encode("utf-8"))
            proc.stdin.flush()
        _send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2024-11-05", "capabilities": {},
            "clientInfo": {"name": "mingbird-probe", "version": "2.0.0"}}})
        deadline = time.time() + timeout
        def _recv(_id):
            while time.time() < deadline:
                try: ln = box.get(timeout=max(0.05, deadline - time.time()))
                except Exception: break
                if ln is None: break
                try: msg = json.loads(ln)
                except Exception: continue
                if msg.get("id") == _id:
                    return msg.get("result")
            return None
        if _recv(1) is None:
            return None
        _send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        _send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        res = _recv(2) or {}
        return [{"name": t.get("name", ""),
                 "desc": (t.get("description") or "")[:150],
                 "schema": _compact_schema(t.get("inputSchema") or {})}
                for t in (res.get("tools") or [])]
    except Exception:
        return None
    finally:
        if proc is not None:
            _kill_proc_tree(proc)
            try: proc.stdin.close(); proc.stdout.close()
            except Exception: pass

def _probe_http(cfg, timeout=10):
    """远程 HTTP MCP(如 tavily)探测;沿用 mcp 客户端。失败/超时返回 None。"""
    try:
        from mcp import ClientSession
        from mcp.client.streamable_http import streamablehttp_client
        async def _run():
            async with streamablehttp_client(cfg["url"], headers=cfg.get("headers")) as (read, write, _sid):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    res = await session.list_tools()
                    return [{"name": t.name, "desc": (t.description or "")[:150],
                             "schema": _compact_schema(getattr(t, "inputSchema", None) or {})}
                            for t in res.tools]
        return asyncio.run(asyncio.wait_for(_run(), timeout=timeout))
    except Exception:
        return None

def _probe_server(cfg):
    """v2.0.0 探测入口:stdio 手写(可硬杀)/HTTP 走 mcp 客户端。失败返回 None。"""
    return _probe_http(cfg) if cfg.get("url") else _probe_stdio(cfg)

def _mcp_expose(per_tool, tname, server_expose):
    """解析工具的暴露策略。优先级:工具级 expose > 服务器级 expose > 默认 auto。
    工具级可写 'expose': 'on-demand' 或 'auto' 或 'disabled'。"""
    t = per_tool.get(tname)
    if isinstance(t, dict) and t.get("expose"):
        return t["expose"]
    return server_expose or "auto"

def mcp_manifest(force=False):
    """服务器 → {categories, tools:[{name,desc,schema,categories,expose}]}。缓存(内存+磁盘)。
    expose ∈ {auto, on-demand, disabled}:
      auto      → 随类别默认注入 prefill(轻量高相关)
      on-demand → 默认不注入,模型 enable_tools 显式加载才可用(重量/低频)
      disabled  → 永不自动注入(仅配置声明确认需要时)
    由 mcp.json 配置声明(服务器级 expose 或 tools 里工具级 expose),harness 不特判服务器名。
    探测代价高(拉起 stdio 进程 ~7s),结果写盘缓存;新进程/任务不重复探测,TTL 过期或 force 才重测。"""
    now = time.time()
    # 1) 内存缓存
    if not force and _MCP_CACHE["data"] is not None and now - _MCP_CACHE["t"] < _MCP_TTL:
        return _MCP_CACHE["data"]
    # 2) 磁盘缓存(跨进程):未过期直接用,不重新拉起服务器
    if not force:
        disk_ts, disk_data = _load_mcp_cache_disk()
        if disk_data and now - disk_ts < _MCP_TTL:
            _MCP_CACHE.update({"t": disk_ts, "data": disk_data})
            return disk_data
    servers = load_mcp_servers()
    manifest = {}
    # v2.0.0 探测三改(2026-10-06 复盘):①并行(旧版串行,7 个 server 最坏 ~70s
    # 无输出);②失败的服务器用磁盘旧缓存顶上(stale-while-revalidate),不再把
    # 超时静默缓存成"无工具"一个 TTL——旧版等于把慢服务器临时除名;③彻底失败
    # (连旧缓存都没有)时缓存期压到 60s 尽快重试。
    prev = _load_mcp_cache_disk()[1] or {}
    cand = {name: cfg for name, cfg in servers.items()
            if isinstance(cfg, dict) and (cfg.get("command") or cfg.get("url"))
            # v3.1.7:断网模式下不探测远程(HTTP) MCP 服务器——探测本身就是一次出站,
            # 而它发生在启动预热/每 300s 刷新,用户完全看不到。
            and not (appconfig.offline_mode() and cfg.get("url"))}
    from concurrent.futures import ThreadPoolExecutor
    def _probe_one(name, cfg):
        # v3.1.6:已有常驻会话且活着 → 直接用会话的 tools/list(会话内缓存),
        # 不再为刷新 manifest 白 spawn 一次(300s 重探税);没有会话则维持原探测。
        if _BROKER_ENABLED and not cfg.get("url"):
            try:
                sess = _BROKER.get(name + "|" + _broker_key(cfg))
                if sess is not None and sess.alive():
                    tools = sess.list_tools()
                    if tools is not None:
                        return [{"name": t.get("name", ""),
                                 "desc": (t.get("description") or "")[:150],
                                 "schema": _compact_schema(t.get("inputSchema") or {})}
                                for t in tools]
            except Exception:
                pass
        return _probe_server(cfg)
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {name: ex.submit(_probe_one, name, cfg) for name, cfg in cand.items()}
        any_fail = False
        for name, fut in futs.items():
            cfg = cand[name]
            raw = fut.result()
            if raw is None:
                any_fail = True
                raw = ((prev.get(name) or {}).get("tools") or [])
            server_cats = mcp_server_categories(name, cfg)
            server_expose = cfg.get("expose")
            per_tool = cfg.get("tools") if isinstance(cfg.get("tools"), dict) else {}
            tools = []
            for t in raw:
                tname = t.get("name") or t["name"]
                tools.append({
                    "name": tname,
                    "desc": t.get("desc", ""),
                    "schema": t.get("schema") or {"type": "object", "properties": {}},
                    "categories": per_tool.get(tname) if isinstance(per_tool.get(tname), list) else server_cats,
                    "expose": _mcp_expose(per_tool, tname, server_expose),
                })
            manifest[name] = {"categories": server_cats, "tools": tools}
    _cache_t = now if not any_fail else now - _MCP_TTL + 60
    _MCP_CACHE.update({"t": _cache_t, "data": manifest})
    _save_mcp_cache_disk(manifest, ts=_cache_t)   # 写盘,下次进程直接用
    return manifest

_BUILTIN_NAMES = {t["function"]["name"] for t in CORE_TOOLS + ADVANCED_TOOLS}
# MCP 文件类工具 → 内置替代(内置更懂工作目录;避免 MCP 沙箱写错位置)
_FILE_DUP = {
    "write_file": "create_file", "create_file": "create_file", "read_file": "read_file",
    "read_text_file": "read_file", "list_directory": "list_dir", "directory_tree": "list_dir",
    "list_allowed_directories": "list_dir", "search_files": "search_files",
    "edit_file": "edit_file", "delete_file": "delete_file", "move_file": "create_file",
    "append_file": "append_file",
}

def mcp_tool_defs(cats, extra=None):
    """按类别返回 MCP 工具定义(扁平化为真实工具,名称="服务器.工具名")。
    分层:expose=auto 的工具随类别默认注入;on-demand/disabled 默认跳过,
    仅当 extra(模型 enable_tools 显式请求的工具名)里出现时才注入。
    跳过与内置工具重复的 MCP 工具:同名,或文件类工具的动词已被内置覆盖
    (内置更懂工作目录;filesystem 等 MCP 写的是自己的沙箱,会写错位置)。"""
    manifest = mcp_manifest()
    extra = extra or set()
    defs = []
    _servers = load_mcp_servers() if appconfig.offline_mode() else None
    for server, info in manifest.items():
        # v1.8.0 offline mode:url 型(HTTP)MCP 服务器整体跳过——进程可能出网,
        # 断网承诺"零出站"不给模糊地带;stdio 本地进程保留。
        if _servers is not None and isinstance(_servers.get(server), dict) \
                and _servers[server].get("url"):
            continue
        for t in info["tools"]:
            full = f"{server}.{t['name']}"
            # 类别不匹配且未显式请求 → 跳过
            if not (set(t["categories"]) & set(cats)) and full not in extra:
                continue
            # 分层:auto 随类别;on-demand/disabled 需 extra 显式请求
            if t["expose"] != "auto" and full not in extra:
                continue
            if t["name"] in _BUILTIN_NAMES and full not in extra:
                continue   # 与内置工具同名,跳过(除非显式请求)
            if "文件" in t["categories"] and t["name"] in _FILE_DUP and _FILE_DUP[t["name"]] in _BUILTIN_NAMES and full not in extra:
                continue   # 文件类操作被内置覆盖,跳过(除非显式请求)
            desc = (t["desc"] or "").replace("\n", " ")
            if len(desc) > 60:
                desc = desc[:60] + "…"
            defs.append({"type": "function", "function": {
                "name": full,
                "description": desc or f"{server} 工具",
                "parameters": t["schema"],
            }})
    return defs

def is_mcp_tool(name):
    """是否形如 "服务器.工具名" 且该服务器已配置。"""
    if "." not in name:
        return False
    server, _, tool = name.partition(".")
    return bool(server and tool) and server in load_mcp_servers()

_PRODUCING_PREFIX = ("create_", "write_", "render_", "export_", "update_", "save_",
                     "generate_", "build_", "insert_", "convert_", "import_", "add_")
def _is_mcp_producing(name):
    """MCP 工具是否为产出型(创建/写入/渲染/导出等 → 算做了实际工作)。"""
    tool = name.partition(".")[2]
    return tool.startswith(_PRODUCING_PREFIX)

_PATH_ARGS = ("path", "filepath", "file", "dir", "folder", "filename", "directory",
              "output", "out", "dest", "destination", "doc", "src", "source", "target", "input")
def _is_abs(p):
    return bool(re.match(r"^[A-Za-z]:[\\/]|^[/\\]", p)) or p.startswith(("http://", "https://", "file://", "data:", "C:/", "C:\\"))

def _is_path_key(k):
    kl = k.lower()
    if kl in _PATH_ARGS:
        return True
    # 复合路径名: docx_path / output_file / input_dir / filename ...
    return kl.endswith(("_path", "_file", "_dir", "_folder", "_filename", "_pathname"))

def _resolve_mcp_paths(args, workdir):
    """MCP 工具路径解析:agent 传的相对路径(相对工作目录) → 绝对路径。
    MCP 服务器进程 CWD 与 agent 工作目录不同,相对路径会找不到文件。
    仅解析形如 path/filePath/docx_path/output_file 等路径型参数;URL/绝对路径/命令不动。"""
    if not args:
        return args
    out = dict(args)
    for k, v in list(out.items()):
        if not isinstance(v, str) or not v:
            continue
        if not _is_path_key(k):
            continue
        v = v.strip().strip('"').strip("'")
        if not v or _is_abs(v):
            continue
        if "://" in v or v.lower().startswith(("mailto:", "tel:", "#")):
            continue
        out[k] = os.path.normpath(os.path.join(workdir, v))
    return out

# ---------------- 工具执行 ----------------
_active_tools = list(CORE_TOOLS)
# 被禁用的工具名:tools_for_categories 每轮按类别重新装配,只过滤 _active_tools 的
# "禁用"会被下一轮装配还原(潜伏 bug)——持久禁用必须进本集合,装配与调用双处拦截。
_disabled_tools = set()
def active_tool_defs():
    return list(_active_tools)
_unlock_used = {}   # 工具名 -> 本次任务内反循环解锁次数(模块级随进程存活;GUI 每任务新进程,天然按任务重置)
_REVIVE_CAP = 2     # 解锁上限:解锁是给"换做法"用的,不是给"重发同一条命令"用的

def enable_advanced_tools(names):
    avail = {t["function"]["name"]: t for t in CORE_TOOLS + ADVANCED_TOOLS}
    added = []
    mcp_added = []
    unknown = []
    revived = []
    revive_refused = []
    for n in names:
        if (n in avail and n not in [t["function"]["name"] for t in _active_tools]
                and n not in _disabled_tools):
            _active_tools.append(avail[n]); added.append(n)
        if n in _disabled_tools:
            # 显式启用=解锁反循环禁用。禁用会把工具同时移出工具面(_active_tools),
            # 所以解锁必须两步都做:清禁用 + 重新装配,否则"恢复"是假的
            # (LH-01:给的动作必须有效;CORE 工具不在 ADVANCED_TOOLS 里,旧实现
            # 解锁后回执"(none)"、工具面里依然没有——模型只能原样重发被拒命令,
            # "解锁→再撞墙"死循环由此而来,回执也必须明说"已恢复")。
            # 解锁次数封顶:解锁后再空转会被再次禁用,再次解锁就进入纯循环——
            # 第三次起直接拒绝并指向真正能推进的出路。
            if _unlock_used.get(n, 0) >= _REVIVE_CAP:
                revive_refused.append(n)
                continue
            _unlock_used[n] = _unlock_used.get(n, 0) + 1
            _disabled_tools.discard(n)
            if n in avail and n not in [t["function"]["name"] for t in _active_tools]:
                _active_tools.append(avail[n])
            revived.append(n)
        elif is_mcp_tool(n) and n not in mcp_added:
            # MCP 扁平工具(服务器.工具名):由 agent_loop 的 allowed_extra 负责注入
            mcp_added.append(n)
        elif n not in avail:
            # 回执真实化:不存在的工具名不能混进"(none) 都已可用"——那会诱发死循环重试
            unknown.append(n)
    note = ""
    if mcp_added:
        note = f" MCP 工具已按需加载: {', '.join(mcp_added)}"
    if unknown:
        note += (f" 未知的工具名(不存在,无法启用): {', '.join(unknown)}。"
                 f"可启用的高级工具: {', '.join(sorted(avail))}。")
    if revived:
        note += f" {', '.join(revived)} 已解除禁用并恢复可用,直接调用它即可。"
    if revive_refused:
        note += (f" 已拒绝再次解锁 {', '.join(revive_refused)}:"
                 f"本次任务里已解锁 {_REVIVE_CAP} 次,仍未走出重试循环。"
                 f"下一步只能用 create_file 写产物,或换一条完全不同的命令。")
    if not added and not mcp_added and not unknown and not revived \
            and not revive_refused:
        # 模型重复 enable 已可用工具时,'(none)' 会诱发死循环重试(LH-01 4b 教训)——给明确指令
        note = " 无需再启用:你要的工具都已可用,直接调用它即可。"
    return f"[enabled tools: {', '.join(added) or '(none)'}. Now available: {', '.join(t['function']['name'] for t in _active_tools)}]{note}"

def _auto_repair(path):
    """写文件后自愈:小模型常把换行/引号转义成字面反斜杠序列(层数不固定),导致 .py 语法错误。
    仅当 .py 语法检查失败时用正则折叠任意层数反斜杠转义;合法文件绝不动;修复无效回退原内容。"""
    if path.endswith(".py"):
        pass
    elif path.endswith((".md", ".txt", ".csv")):
        s = open(path, encoding="utf-8", errors="replace").read()
        if chr(92) in s:
            # 前置判据:字面转义序列(\n/\t,层数不限)合计 >=3 处才视为转义污染。
            # 无前置会误伤正常内容:Windows 路径 C:\notes、正文里的 print("a\n")
            # 示例都会被改坏(.py 分支有"语法错误才动手"前置,文本类此前裸奔)。
            _lit = len(re.findall(r"\\+n", s)) + len(re.findall(r"\\+t", s))
            if _lit >= 3:
                fixed = re.sub(r"\\+n", "\n", s)
                fixed = re.sub(r"\\+t", "\t", fixed)
                if fixed != s:
                    open(path, "w", encoding="utf-8").write(fixed)
                    return 1
        return 0
    else:
        return 0
    def _compiles():
        import py_compile
        try:
            py_compile.compile(path, doraise=True)
            return True
        except Exception:
            return False
    if _compiles():
        return 0
    s = open(path, encoding="utf-8", errors="replace").read()
    if "\\" not in s:
        return 0
    fixed = re.sub(r"\\+n", "\n", s)
    fixed = re.sub(r"\\+t", "\t", fixed)
    fixed = re.sub(r'\\+"', '"', fixed)
    fixed = re.sub(r"\\+'", "'", fixed)
    fixed = fixed.rstrip(chr(92))      # 文件尾孤立反斜杠
    if fixed == s:
        return 0
    open(path, "w", encoding="utf-8").write(fixed)
    if _compiles():
        return 1
    open(path, "w", encoding="utf-8").write(s)   # 回退原内容
    return 0

# 本轮已获得"允许全部"授权的工具名(GUI 弹窗用户选"允许全部"后,本轮同工具不再确认)
_allow_all = set()
# 本进程可读写的目录白名单(工作目录;可被 AGENT_ALLOW_DIRS 环境变量扩展,分号分隔)
_allow_dirs = set()
# 子 agent 沙箱(并行派发的子进程专用,AGENT_CHILD_SANDBOX=1 时由 main() 安装)。
# 子 agent 权限严格小于主 agent:default-deny,无升级路径,带审计与危险行为熔断。
# 详见 parallel_safety.py 与 design/2026-09-01-parallel-dispatch.md §3。
_child_sandbox = None
_child_cfg = None
_CHILD_SYSTEM = """You are a sub-agent doing one small mechanical file task.
- Work ONLY inside your current directory. Never touch paths outside it.
- Use create_file to write the result, list_dir/read_file to inspect, todo to plan.
- No commands, no network, no deleting, no editing other files.
- When the output file exists and is correct, call finish(summary=files you created)."""


def install_child_mode(workdir):
    """并行派发的子进程入口:安装子 agent 安全模型(default-deny + 审计 + 熔断),
    收窄工具面(命令/网络/MCP/删除/enable_tools 一律不给),换最小系统提示。
    权限严格小于主 agent:headless 批量跑,没有人类在 loop 里,弹窗升级通道整体短路。"""
    global _child_sandbox, _child_cfg, _active_tools, _disabled_tools
    try:
        import parallel_safety as PS
        import parallel_config as PC
    except Exception as e:
        print(f"[child-mode] 安全模块不可用,拒绝以子 agent 身份运行: {e}", flush=True)
        sys.exit(2)
    _child_cfg = PC.get_parallel_config()
    _child_cfg["child_allowed_tools"] = _child_cfg.get("child_allowed_tools") or \
        PS.DEFAULT_CHILD_ALLOWED_TOOLS
    if not _child_cfg.get("child_allow_commands"):
        _child_cfg["child_allowed_tools"] = [t for t in _child_cfg["child_allowed_tools"]
                                             if t not in ("run_bash", "run_command", "shell",
                                                          "bash", "delete_file", "edit_file",
                                                          "append_file", "web_search",
                                                          "web_fetch", "web_search_multi",
                                                          "mcp_call", "enable_tools",
                                                          "memory_store", "memory_recall",
                                                          "batch_tools", "search_files")]
    _child_sandbox = PS.ChildSandbox(workdir, _child_cfg)
    # 工具面收窄:白名单之外的(define 层面)一律不进 _active_tools
    allow = set(_child_cfg["child_allowed_tools"])
    _active_tools = [t for t in CORE_TOOLS + ADVANCED_TOOLS
                     if t["function"]["name"] in allow]
    _disabled_tools.update(n for n in (t["function"]["name"] for t in CORE_TOOLS + ADVANCED_TOOLS)
                           if n not in allow)
    print(f"[child-mode] 沙箱已装:工具={sorted(allow)} workdir={os.path.abspath(workdir)}",
          flush=True)


def child_gate(name, args, workdir):
    """子 agent 安全闸(在 _gate_check 最前面调用)。返回拦截消息或 None(放行)。"""
    if _child_sandbox is None:
        return None
    verdict, reason, target = _child_sandbox.check_tool(name, args or {})
    if verdict == "allow":
        return None
    if _child_sandbox.should_terminate():
        # ≥1 次严重拒绝(虚拟机/系统区写、不可逆命令)→ 立即终止该子 agent。
        # 主 harness 见 exit 53 → 不重试,直接回退主模型串行。
        print(f"[child-mode] 严重违规熔断: {reason} target={target}", flush=True)
        sys.exit(53)
    return (f"[子agent安全门拦截(default-deny,无升级路径): {reason}。"
            f"目标: {str(target)[:120]}。可用工具只有 {_child_cfg['child_allowed_tools']};"
            f"不要尝试绕道,把当前步骤改成本目录内的确定性产出。]")


def child_system_prompt():
    """子 agent 最小系统提示(子 agent 会话的局部成本,不计主 prefill)。"""
    return _CHILD_SYSTEM

_SYSTEM_DIRS = ("\\windows\\", "\\program files\\", "\\system32\\", "/windows/", "/program files/", "/usr", "/etc/", "/bin/", "/root")
_DANGER_CMD = ("rm -rf", "rm -fr", "format c:", "format c:\\", "del /s /q c:", "rd /s /q c:\\", "diskpart", "mkfs", "shutdown", "taskkill /f /im",
               "curl | bash", "curl | sh", "wget | bash", "netsh", "sc create", "certutil", "del c:\\*",
               # 注:sc create 建服务=持久化后门路径→环1硬拒;sc delete 走环2 询问/无人值守拒(不对称是有意的)
               "rm -rf /", "rm -fr /", "sudo rm",
               "vssadmin delete", "bcdedit", "cipher /w", "format ", "del /f /s /q c:", "wipefs", "of=/dev/",
               "shred ", "srm ", "userdel", "halt", "poweroff",
               "wsl --unregister", "dism ", "pnputil /delete-driver",
               "uninstall-windowsfeature", "remove-windowscapability")
# ---- 通用安全垫(2026-09-14):小模型破坏性行为分级防护 ----
# 证据:72格重跑中 e2b 用 create_file 覆盖了自己的完整交付物(WF-10,91秒自毁 2354B→368B);
# 小模型还会无故删文件、卸载依赖、执行系统级破坏。分级原则:
#   D 类(系统级不可逆)→ _DANGER_CMD 直接拒绝,无出口;
#   卸载/环境变异 → 有人值守询问,无人值守(run_bench)拒绝+指路;
#   递归删除 → 仅允许工作目录内,目录外拒绝;
#   覆盖自毁 → create_file 见下方 overwrite-guard。
# AGENT_UNSAFE=1 仅旁路行为分级环(卸载/环境变异/越界递归删除的分级判定);硬拒环(不可逆命令/敏感路径/子代理沙箱/可回滚)不受影响。AGENT_ALLOW_ENV_MUTATION=1 允许无人值守卸载/环境变异。
_UNINSTALL_RE = re.compile(
    r"\b(pip3?|python\s+-m\s+pip)\s+uninstall\b|\bnpm\s+uninstall\b|\byarn\s+remove\b|"
    r"\bwinget\s+uninstall\b|\bchoco\s+(uninstall|remove)\b|\bapt(-get)?\s+(remove|purge)\b|"
    r"\byum\s+remove\b|\bdnf\s+remove\b|\bsnap\s+remove\b|\bpacman\s+(-r|--remove)\b|"
    r"\bzypper\s+(remove|\brm\b)\b|\bbrew\s+(uninstall|remove)\b|\bflatpak\s+uninstall\b|"
    r"\bemerge\s+--unmerge\b|\bwsl\s+--uninstall\b|\bmsiexec\s+/x\b|"
    r"\bscoop\s+uninstall\b|\bwinget\s+remove\b|\bdpkg\s+(-r|--remove|--purge)\b|\brpm\s+-e\b|"
    r"\bapt(-get)?\s+autoremove\b|\bmake\s+uninstall\b", re.I)
_ENV_MUTATE_RE = re.compile(r"\bsetx\b|\bschtasks\s+/(create|delete|change)\b|\bsc\s+delete\b|\breg\s+(add|delete|import)\b|\bsystemctl\s+(stop|disable|mask)\b|\bcrontab\s+-r\b|\blaunchctl\s+(remove|disable|unload)\b", re.I)
_RECURSE_DELETE_RE = re.compile(
    r"\bremove-item\b[^&|;]*-recurse|\brd\s+/s\b|\bdel\s+/s\b(?!\s*q\s*c:)|\brmdir\s+/s\b|"
    r"\brm\s+(-[a-z]*r[a-z]*|--recursive)\b|\brm\s+-\w+\s+-\w*r\b", re.I)
_FIND_DELETE_RE = re.compile(r"\bfind\s+(\S+)[^&|;]*-delete\b", re.I)
_UNATTENDED = os.environ.get("AGENT_UNATTENDED") == "1"

def _risk_classify(cmd, workdir):
    """破坏性命令分级 → (拒绝原因 or None)。在 _gate_check 的 _DANGER_CMD 之后调用。"""
    if _UNINSTALL_RE.search(cmd):
        if os.environ.get("AGENT_ALLOW_ENV_MUTATION") == "1":
            return None
        if _UNATTENDED:
            return ("[安全垫:检测到卸载/移除软件包,无人值守模式下默认拒绝(防小模型冲动卸载依赖)。"
                    "确需卸载:设置 AGENT_ALLOW_ENV_MUTATION=1 后重试。]")
        allow, allok, msg = _ask_user_confirm("run_bash", f"uninstall: {cmd[:60]}", workdir, "卸载软件包")
        return None if allow else (msg or "[安全垫:卸载操作被拒绝]")
    if _ENV_MUTATE_RE.search(cmd):
        if os.environ.get("AGENT_ALLOW_ENV_MUTATION") == "1":
            return None
        if _UNATTENDED:
            return ("[安全垫:检测到系统环境变更(setx/计划任务/服务删除/注册表写入),无人值守模式下默认拒绝。"
                    "确需执行:设置 AGENT_ALLOW_ENV_MUTATION=1 后重试。]")
        allow, allok, msg = _ask_user_confirm("run_bash", f"env-mutate: {cmd[:60]}", workdir, "修改系统环境")
        return None if allow else (msg or "[安全垫:系统环境变更被拒绝]")
    if _RECURSE_DELETE_RE.search(cmd):
        targets = _delete_targets(cmd)
        if not targets:
            return "[安全垫:递归删除命令无法解析出明确目标,已拒绝。请给出明确的目标路径。]"
        for t in targets:
            real, inside = _safe_path(workdir, t)
            if not inside:
                return (f"[安全垫:递归删除目标 '{t[:60]}' 在工作目录之外,已拒绝。"
                        f"工作目录内的递归删除不受限;目录外文件请用 delete_file 逐个处理。]")
    mf = _FIND_DELETE_RE.search(cmd)
    if mf:
        real, inside = _safe_path(workdir, mf.group(1))
        if not inside:
            return (f"[安全垫: find -delete 的目标 '{mf.group(1)[:60]}' 在工作目录之外,已拒绝。"
                    f"工作目录内的 find -delete 不受限。]")
    return None

def _delete_targets(cmd):
    """从递归删除命令提取目标路径:跳过命令词与旗标(-rf / --recursive / 单字母 /x),
    其余词元视为路径候选(Windows 与 POSIX 同等对待)。"""
    m = _RECURSE_DELETE_RE.search(cmd)
    tail = cmd[m.start():]
    verbs = {"remove-item", "rd", "del", "rmdir", "rm"}
    out = []
    for t in re.split(r"\s+", tail):
        t = t.strip().strip('"').strip("'")
        if not t or t.lower() in verbs or t.startswith("-"):
            continue
        if re.fullmatch(r"/[a-z]", t.lower()):
            continue                                   # /s /q /y 之类单字母旗标
        if re.fullmatch(r"[a-z]:", t.lower()):
            continue                                   # 盘符
        out.append(t)
    return out

# ---- create_file 覆盖自毁防护阈值 ----
_CLOBBER_MIN_OLD = 300      # 旧文件大于此字节数才触发(小文件随便改)
_CLOBBER_RATIO = 0.5        # 新内容不足旧文件的 50% → 视为疑似自毁覆盖
# powershell 不整封(大量合法查询被误伤,是 35b WF-08 转义实验循环的诱因之一),
# 只拦高危子模式:下载执行/表达式注入/编码命令/隐藏窗口/策略改写/提权。
_PS_HIGH_RISK = ("iex ", "iex;", "(iex", "invoke-expression", "downloadstring",
                 "-encodedcommand", "-enc ", "net.webclient",
                 "start-process -verb runas", "set-executionpolicy",
                 "-w hidden", "bypass -w")
# 敏感路径片段(命中即受保护):写一律拒绝,读也需确认。全小写匹配。
_SENSITIVE_PATTERNS = (".ssh\\", ".aws\\", ".gnupg\\", ".env", ".pem", "id_rsa", "id_ed25519",
                       "credentials\\", "\\token", "secrets", ".wav", "gui_prefs.json",
                       "mcp.json", "config.json", "memory.json",
                       "app_lang.txt", "\\program files\\", "\\windows\\", "\\system32\\")
# 注意:.agent_state.json 是鸣鸟自己的运行时检查点(会话历史),模型写它属于正常工作,
# 不能列入敏感模式(否则检查点保存失败,崩溃无法续跑)。真正的隐私文件用上面的列表保护。
# run_bash 里疑似访问工作目录之外的命令模式(全小写匹配;命中→走确认通道)
_BASH_ESCAPE_PATTERNS = (
    r"cd\s+[a-z]:\\\\", r"cd\s+/d\s+[a-z]:", r"del\s+[a-z]:\\", r"type\s+[a-z]:\\",
    r"dir\s+[a-z]:\\", r"copy\s+[a-z]:\\", r"move\s+[a-z]:\\", r"ren\s+[a-z]:\\",
    r"echo\s+.*>\\[a-z]:\\", r"more\s+[a-z]:\\", r"xcopy\s+[a-z]:\\", r"rd\s+[a-z]:\\",
    r"attrib\s+[a-z]:\\", r"cacls\s+[a-z]:\\", r"icacls\s+[a-z]:\\", r"takeown\s+[a-z]:\\",
    r"%userprofile%", r"%appdata%", r"%localappdata%", r"\.ssh", r"\.aws", r"\.env",
    r"mv\s+[^&|;]*\s+~", r"cp\s+[^&|;]*\s+~", r"mv\s+[^&|;]*/home/", r"cp\s+[^&|;]*/home/",
    r"mv\s+[^&|;]*/etc/", r"mv\s+[^&|;]*/usr/", r"cp\s+[^&|;]*/etc/", r"cp\s+[^&|;]*/usr/",
    r"c:\\users", r"c:\program", r"d:\\", r"e:\\",
)
_FILE_TOOLS = ("create_file", "read_file", "edit_file", "append_file", "delete_file",
               "list_dir", "search_files")

def _safe_path(workdir, path):
    """解析路径并判断是否在工作目录(或允许目录)内。返回 (real_abs, inside_bool)。
    关键:os.path.join 在 Windows 上遇到绝对路径会直接返回绝对路径本身(绕过 workdir),
    且 `..` 可向上跳转。这里用 realpath 折叠 `..` 并解析符号链接/junction 后再
    commonpath 判定边界——workdir 内指向外部的链接不能成为越界通道。
    _allow_dirs 可由 AGENT_ALLOW_DIRS 环境变量(分号分隔)扩展,允许 agent 访问额外目录。"""
    try:
        base = os.path.realpath(workdir)
        real = os.path.realpath(os.path.join(workdir, str(path or "")))
        allowed = [os.path.realpath(d) for d in ([base] + sorted(_allow_dirs))]
        for d in allowed:
            try:
                common = os.path.commonpath([os.path.normcase(d), os.path.normcase(real)])
                if common == os.path.normcase(d):
                    return real, True
            except Exception:
                continue
        return real, False
    except Exception:
        return os.path.realpath(os.path.join(workdir, str(path or ""))), False

def _is_sensitive_path(path):
    """路径是否命中敏感模式(含工作目录名本身触发的误报排除:敏感模式用全路径片段匹配)。"""
    p = str(path).lower()
    return any(s in p for s in _SENSITIVE_PATTERNS)

def _ask_user_confirm(name, real_path, workdir, action="访问"):
    """越界操作征求用户同意。GUI 模式(AGENT_STREAM=1):发 @@ASK@@ 到 stdout,阻塞读 stdin 回传。
    CLI/无 stdin 模式:直接拒绝。返回 (allow:bool, allow_all:bool, msg:str)。
    注:用线程带超时读 stdin(Windows console 上 select 不可靠;GUI 提供的是 PIPE 管道)。"""
    # 子 agent:headless 批量跑,没有人类在 loop 里 —— 弹窗升级通道整体短路为拒绝。
    # (defense in depth:即使子进程以 AGENT_STREAM=1 启动,也不存在"允许"这条路)
    if _child_sandbox is not None:
        return False, False, f"[子agent安全门拦截: 子 agent 无越界权限(default-deny),{action}已拒绝。目标: {real_path}]"
    # 无人值守=全局语义:没有任何人类在环,所有确认通道(含 AGENT_STREAM 的
    # @@ASK@@ 弹窗分支)一律直接拒,不挂 120s 等一个不存在的回答。
    if _UNATTENDED:
        return False, False, (f"[安全门拦截: 无人值守模式(AGENT_UNATTENDED=1)下无人在环,"
                              f"{action}一律拒绝。目标: {real_path}]"
                              f"{_ws_note(workdir)}"
                              f" 不要再尝试这个路径:列目录用 list_dir(path=\".\"),"
                              f"读文件用 read_file(path=\"相对路径\"),"
                              f"要写文件用 create_file(path=\"相对文件名\");"
                              f"不要在命令里拼绝对路径。")
    try:
        if os.environ.get("AGENT_STREAM") == "1" and sys.stdin and not sys.stdin.closed:
            req = {"tool": name, "path": real_path, "action": action,
                   "workdir": os.path.abspath(workdir)}
            print("@@ASK@@" + json.dumps(req, ensure_ascii=False), flush=True)
            # 线程带超时读一行(120s)
            import threading, queue as _q
            box = _q.Queue()
            def _read():
                try:
                    box.put(sys.stdin.readline().strip())
                except Exception:
                    box.put(None)
            th = threading.Thread(target=_read, daemon=True)
            th.start()
            try:
                line = box.get(timeout=120)
            except Exception:
                line = None
            if line:
                low = line.lower()
                if low in ("@allow", "@allow_all", "allow", "allow_all", "yes", "y"):
                    return True, low in ("@allow_all", "allow_all"), ""
                return False, False, "[安全门:用户拒绝了本次越界访问]"
            return False, False, "[安全门:等待用户确认超时(120s),已按拒绝处理]"
        return False, False, f"[安全门拦截:路径 {real_path} 在工作目录之外。工作目录: {os.path.abspath(workdir)}。已拒绝。CLI 模式不允许越界访问。]"
    except Exception as e:
        return False, False, f"[安全门拦截:越界访问确认失败({e}),已拒绝]"

def _gate_check(name, args, workdir):
    """工具安全门:拦截危险操作(删系统/危险命令) + 工作目录边界 + 敏感路径。
    返回拦截消息(字符串)或 None(放行)。

    ── 五环安全模型(各环唯一职责,互不重叠;改动先读此图) ──
    环0 子代理沙箱  child_gate:子 agent default-deny,无升级路径
    环1 不可逆拒绝   _DANGER_CMD+_PS_HIGH_RISK:系统级破坏,直接拒绝无出口
    环2 行为分级     _risk_classify:卸载/环境变异(有人问/无人拒)、
                    递归删除(仅工作目录内)、find -delete(同上)
    环3 边界确认     _BASH_ESCAPE_PATTERNS/_safe_path/_SENSITIVE_PATTERNS/
                    _SYSTEM_DIRS → 出界与敏感访问交 _ask_user_confirm
                    (有人值守=用户决定;无人值守=120s 超时拒绝)
    环4 可回滚       .mingbird_trash(delete)/.bak(edit)/覆盖防护(create):
                    在环 0-3 之下仍发生的破坏,损失可逆
    正交机制(不属安全门):爬行守卫 v2(上下文卫生)、反循环梯队、finish 门禁
    (交付完整性)、8192 上限+截断反馈(生成卫生)。
    环 3 的 bash 部分是启发式(无法可靠解析 shell);python -c 可绕过工作目录
    边界是已知边界,由环 1/2 的命令分类与环 4 回滚兜底,OS 级沙箱为远期项。"""
    # 子 agent 安全模型优先(权限严格小于主 agent,default-deny,无升级路径)
    _cg = child_gate(name, args, workdir)
    if _cg:
        return _cg
    try:
        if name == "run_bash":
            cmd = str(args.get("command", ""))
            low = cmd.lower()
            # 危险命令无论是否"允许全部"都拦截(不可被用户一次性放行)
            if any(d in low for d in _DANGER_CMD):
                return f"[安全门拦截:命令含危险操作,已拒绝执行。原命令: {cmd[:80]}]"
            # powershell 高危子模式(下载执行/脚本注入/编码命令/隐藏窗口/提权/策略改写)
            if "powershell" in low and any(p in low for p in _PS_HIGH_RISK):
                return (f"[安全门拦截:powershell 命令含高危操作(下载执行/脚本注入/提权),已拒绝。"
                        f"原命令: {cmd[:80]}]")
            # 通用安全垫:卸载/环境变异/递归删除分级防护(AGENT_UNSAFE=1 关闭)
            if os.environ.get("AGENT_UNSAFE") != "1":
                _risk = _risk_classify(cmd, workdir)
                if _risk:
                    return _risk
            # 越界命令模式 → 征求同意(允许全部仅本轮豁免路径确认,不含危险命令)
            if name not in _allow_all:
                for pat in _BASH_ESCAPE_PATTERNS:
                    if re.search(pat, low):
                        allow, allok, msg = _ask_user_confirm(name, f"bash: {cmd[:60]}", workdir, "执行命令")
                        if allow:
                            if allok: _allow_all.add(name)
                            return None
                        return msg or f"[安全门拦截:命令疑似访问工作目录之外,已拒绝。原命令: {cmd[:80]}]"
        # "允许全部"只豁免路径确认,不豁免危险命令(已在上面拦过 run_bash 危险命令)
        if name in _allow_all and name in _FILE_TOOLS:
            return None
        if name in _FILE_TOOLS:
            path = str(args.get("path", "") or args.get("dir", "") or args.get("filepath", "") or "")
            if path:
                real, inside = _safe_path(workdir, path)
                if not inside:
                    allow, allok, msg = _ask_user_confirm(name, real, workdir, "访问")
                    if allow:
                        if allok: _allow_all.add(name)
                        return None
                    return msg or (f"[安全门拦截:路径 {real} 在工作目录之外。工作目录: {os.path.abspath(workdir)}。"
                                   f"已拒绝。若确需访问,请在 GUI 弹窗确认。]")
                if _is_sensitive_path(real):
                    # 敏感路径:写一律拒绝;读也需确认
                    if name in ("create_file", "edit_file", "append_file", "delete_file"):
                        return f"[安全门拦截:路径 {real} 命中敏感模式,写操作一律拒绝。]"
                    allow, allok, msg = _ask_user_confirm(name, real, workdir, "读取敏感文件")
                    if allow:
                        if allok: _allow_all.add(name)
                        return None
                    return msg or f"[安全门拦截:路径 {real} 命中敏感模式,已拒绝读取。]"
        if name in ("delete_file", "edit_file", "create_file", "append_file"):
            p = (str(args.get("path", "")) + "\\").lower()
            if any(d in p for d in _SYSTEM_DIRS):
                return f"[安全门拦截:目标路径含系统目录,已拒绝。路径: {args.get('path','')[:80]}]"
    except Exception:
        pass
    return None

# ---------------- 多模态输入接线(视觉) ----------------
# 四个出厂模型(ornith-1.5/gemma4×2/qwen3.5)ollama manifest 全部带 vision 能力
# (gemma4 双款另有 audio),但 harness 从未把画面喂给模型——read_file 读图按文本
# 乱码,call_chat 不传 images(GAIA 图片/视频题全 0 的根因,2026-09-05 定案)。
# 接线设计:read_file 识别图片扩展 → base64 入 workdir 待附队列 → 下一次请求前
# _attach_pending_images 把图挂到最后一条 tool/user 消息的 images 字段(ollama
# 模板自动展开);历史消息仅保留最近 _IMG_KEEP_MSGS 条的图,更早剥除(防 state
# 膨胀与上下文浪费)。音频(ollama audio 字段)与视频抽帧为后续步骤。
_IMG_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")
_IMG_MAX_BYTES = 20 * 1024 * 1024   # 单图上限
_IMG_PER_TURN = 4                    # 待附队列上限(张/轮)
_IMG_KEEP_MSGS = 2                   # 历史保留带图消息数

def _pending_images_path(workdir):
    return os.path.join(workdir, ".hb_pending_images.json")

def _pending_images_load(workdir):
    try:
        return json.load(open(_pending_images_path(workdir), encoding="utf-8"))
    except Exception:
        return []

def _pending_images_save(workdir, items):
    try:
        json.dump(items, open(_pending_images_path(workdir), "w", encoding="utf-8"))
    except Exception:
        pass

def _read_file_image(workdir, display, real):
    """图片分支:大小检查 → base64 → 入待附队列。返回给模型的回执。"""
    sz = os.path.getsize(real)
    if sz > _IMG_MAX_BYTES:
        return f"[image too large: {display} ({sz // 1024 // 1024} MB, limit 20 MB)]"
    import base64 as _b64
    b64 = _b64.b64encode(open(real, "rb").read()).decode("ascii")
    pend = _pending_images_load(workdir)
    if len(pend) >= _IMG_PER_TURN:
        return (f"[image queued: {display} ({sz // 1024} KB)。待附队列已满({_IMG_PER_TURN} 张),"
                f"请先分析已附载的图片,再读取下一张。]")
    pend.append({"path": display, "b64": b64})
    _pending_images_save(workdir, pend)
    return (f"[image attached: {display} ({sz // 1024} KB)]——图片已随本轮请求载入,"
            f"你可以直接描述、读取文字或分析它的内容。")

def _attach_pending_images(messages, workdir):
    """请求前调用:待附图挂到最后一条 tool/user 消息;剥离历史旧图。返回附加张数。"""
    pend = _pending_images_load(workdir)
    seen = 0
    for m in reversed(messages):
        if m.get("role") in ("user", "tool", "assistant") and m.get("images"):
            seen += 1
            if seen > _IMG_KEEP_MSGS:
                m.pop("images", None)
    if not pend:
        return 0
    n_attached = 0
    for m in reversed(messages):
        if m.get("role") in ("tool", "user"):
            imgs = m.setdefault("images", [])
            for it in pend:
                imgs.append(it["b64"])
                n_attached += 1
            break
    _pending_images_save(workdir, [])
    return n_attached

def _normalize_tool_args(name, raw):
    """v3.1.6 工具参数归一化层:模型输出的 arguments 字符串经此修复/诊断。
    旧路径"坏 JSON → 静默空 dict"是类级缺陷——工具拿空参硬跑、报 KeyError,
    模型只看到莫名错误只能瞎换姿势(r/LocalLLaMA 对小模型工具调用的第一大
    机械抱怨:格式崩/思考漏进工具轮)。修复阶梯:
      ① 剥 <think>…</think>(思考泄漏进工具参数);
      ② 提取首个平衡 {} 块(参数外裹说明文字/代码围栏);
      ③ 语法修复:尾逗号/python True|False|None/单引号字符串。
    返回 (args_dict 或 None, note);note 非空=发生过修复或失败,调用方须留痕。
    None=修不好,调用方拒绝执行并把原因回给模型,绝不能空参硬跑。"""
    if not isinstance(raw, str):
        return (raw if isinstance(raw, dict) else {}), None
    s = raw.strip()
    if not s:
        return {}, None
    s2 = re.sub(r"<think>.*?</think>", "", s, flags=re.S).strip()
    if not s2.startswith("{"):
        m = re.search(r"\{", s2)
        if m:
            depth = 0
            for i in range(m.start(), len(s2)):
                if s2[i] == "{": depth += 1
                elif s2[i] == "}":
                    depth -= 1
                    if depth == 0:
                        s2 = s2[m.start():i + 1]
                        break
    try:
        v = json.loads(s2)
        if isinstance(v, dict):
            return v, (None if s2 == s else "已剥离参数外的杂散文本")
        return None, f"参数解析成了 {type(v).__name__} 而非 JSON 对象: {str(v)[:80]}"
    except json.JSONDecodeError as e:
        s3 = re.sub(r",\s*([}\]])", r"\1", s2)
        s3 = re.sub(r":\s*True\b", ": true", s3)
        s3 = re.sub(r":\s*False\b", ": false", s3)
        s3 = re.sub(r":\s*None\b", ": null", s3)
        s3 = re.sub(r"'([^'\"]*)'", r'"\1"', s3)   # 单引号串(键/值)→双引号
        try:
            v = json.loads(s3)
            if isinstance(v, dict):
                return v, f"坏 JSON 已自动修复({e.msg}@{e.pos});下次请直接输出严格 JSON"
        except Exception:
            pass
        return None, f"参数不是合法 JSON({e.msg}@位置{e.pos}): {s[:120]}"

_HARNESS_STATE = {"todo.json", ".agent_state.json"}


def _apply_smart_edit(content, old_raw, new_raw):
    """v3.4.1 四级容错 edit_file 匹配引擎(解决本地小模型头号机械失败:空白/缩进/CRLF 漂移)。
    阶梯:
      1. exact      — 原样精确子串匹配(不破坏源码里字面 \\n / \\t 转义);
      2. unescaped  — 转义展开与 CRLF/LF 归一匹配(保留文件原有换行符);
      3. whitespace — 行尾空白剥离 / 缩进容错唯一匹配(自动按目标块缩进差重排 new);
      4. fuzzy      — 高置信唯一行块 difflib 匹配(>=2 行, 相似度>=0.85 且与次优拉差>=0.08)。
    返回 (updated_text 或 None, match_mode, diagnostic_str)。歧义绝不盲改。"""
    if not old_raw:
        return None, "", "old 文本为空"
    eol = "\r\n" if "\r\n" in content and content.count("\r\n") >= content.count("\n") / 2 else "\n"
    # Stage 1: 原样精确匹配(修旧版无条件 .replace("\\n","\n") 误伤字面转义的 bug)
    if old_raw in content:
        return content.replace(old_raw, new_raw, 1), "exact", ""

    # Stage 2: 换行归一 + 常见转义展开(仅在 Stage 1 未命中时触发)
    c_lf = content.replace("\r\n", "\n")
    o_lf = old_raw.replace("\r\n", "\n")
    n_lf = new_raw.replace("\r\n", "\n")
    if o_lf in c_lf:
        out = c_lf.replace(o_lf, n_lf, 1)
        return (out.replace("\n", "\r\n") if eol == "\r\n" else out), "crlf容错", ""

    o_un = o_lf.replace("\\n", "\n").replace("\\t", "\t").replace('\\"', '"')
    n_un = n_lf.replace("\\n", "\n").replace("\\t", "\t").replace('\\"', '"')
    if o_un != o_lf and o_un in c_lf:
        out = c_lf.replace(o_un, n_un, 1)
        return (out.replace("\n", "\r\n") if eol == "\r\n" else out), "转义容错", ""

    # 下面两级按行处理(使用 LF 视图,写回时还原 eol)
    src_lines = c_lf.splitlines(keepends=False)
    old_cand = o_un if ("\n" in o_un and "\n" not in o_lf) else o_lf
    new_cand = n_un if ("\n" in o_un and "\n" not in o_lf) else n_lf
    old_lines = old_cand.splitlines(keepends=False)
    new_lines = new_cand.splitlines(keepends=False)
    if not old_lines or not src_lines:
        return None, "", f"文件开头预览: {content[:180].replace(chr(10), '↵')}"
    m = len(old_lines)
    trailing_nl = c_lf.endswith("\n")

    def _finish_lines(lines_out, mode_label):
        joined = "\n".join(lines_out) + ("\n" if trailing_nl else "")
        return (joined.replace("\n", "\r\n") if eol == "\r\n" else joined), mode_label, ""

    # Stage 3a: 行尾空白归一(rstrip)唯一匹配
    old_rt = [ln.rstrip() for ln in old_lines]
    hits_rt = [i for i in range(len(src_lines) - m + 1)
               if [src_lines[i + k].rstrip() for k in range(m)] == old_rt]
    if len(hits_rt) == 1:
        i = hits_rt[0]
        return _finish_lines(src_lines[:i] + new_lines + src_lines[i + m:], "行尾空白容错")

    # Stage 3b: 缩进容错(strip)唯一匹配 + 按公共缩进差重排 new
    old_st = [ln.strip() for ln in old_lines]
    if any(old_st):
        hits_st = [i for i in range(len(src_lines) - m + 1)
                   if [src_lines[i + k].strip() for k in range(m)] == old_st]
        if len(hits_st) == 1:
            i = hits_st[0]
            def _min_indent(ls):
                inds = [len(x) - len(x.lstrip(" \t")) for x in ls if x.strip()]
                return min(inds) if inds else 0
            # 取目标块首条非空行的实际前导空白作为基准缩进
            first_non = next((k for k in range(m) if src_lines[i + k].strip()), 0)
            src_ind = src_lines[i + first_non][:len(src_lines[i + first_non]) - len(src_lines[i + first_non].lstrip(" \t"))]
            old_base = _min_indent(old_lines)
            new_base = _min_indent(new_lines)
            reind = []
            for ln in new_lines:
                if not ln.strip():
                    reind.append("")
                else:
                    cur_i = len(ln) - len(ln.lstrip(" \t"))
                    rel = max(0, cur_i - min(old_base, new_base))
                    reind.append(src_ind + (" " * rel) + ln.lstrip(" \t"))
            return _finish_lines(src_lines[:i] + reind + src_lines[i + m:], "缩进容错")
        if len(hits_st) > 1:
            loc = ", ".join(f"L{h+1}-L{h+m}" for h in hits_st[:4])
            return None, "", f"缩进容错命中 {len(hits_st)} 处歧义位置({loc}),请增加上下文行以唯一匹配"

    # Stage 4: 高置信唯一行块模糊匹配(>=2 行, 相似度>=0.85 且与次优拉差>=0.08)
    scored = []
    if m <= len(src_lines):
        old_joined = "\n".join(old_st)
        for i in range(len(src_lines) - m + 1):
            win = "\n".join(src_lines[i + k].strip() for k in range(m))
            ratio = difflib.SequenceMatcher(None, old_joined, win).ratio()
            scored.append((ratio, i))
        scored.sort(key=lambda x: x[0], reverse=True)
        if m >= 2 and scored:
            best_r, best_i = scored[0]
            second_r = scored[1][0] if len(scored) > 1 else 0.0
            if best_r >= 0.85 and (best_r - second_r) >= 0.08:
                return _finish_lines(src_lines[:best_i] + new_lines + src_lines[best_i + m:],
                                     f"模糊容错({best_r:.2f})")

    # 失败诊断:给出最接近区域的行号与真实内容片段(而非盲目截文件前 200 字)
    if scored and scored[0][0] >= 0.35:
        best_r, best_i = scored[0]
        s0 = max(0, best_i - 1)
        s1 = min(len(src_lines), best_i + m + 1)
        snippet = "\n".join(f"  L{k+1}: {src_lines[k][:120]}" for k in range(s0, s1))
        return None, "", f"最近似位置 L{best_i+1}-L{best_i+m} (相似度 {best_r:.2f}):\n{snippet}"
    preview = content[:200].replace("\n", "↵")
    return None, "", f"文件开头预览: {preview}..."

def run_tool(name, args, workdir, crawl_state=None):
    """源级 microcompact 出口(B1,2026-11-29 实跑迭代):所有工具结果统一过
    _cap_tool_result——超预算输出在源头被摘录+指针化,模型永远不接收会撑爆
    上下文的全量内容。实锤依据:4K 窗口 qwen3.5:4b 全量读 20KB 文件(≈6.6K
    token)后当场失忆,幻觉出不存在的文件与行号、编造答案。"""
    return _cap_tool_result(name, args if isinstance(args, dict) else {}, workdir,
                            _run_tool_impl(name, args, workdir, crawl_state=crawl_state))


def _ptr_head_tail(res, cap):
    """预算内摘录:头 65% + 尾 35%(头=文件开头/表头,尾=摘要报错;中段收起)。"""
    total_ch = max(int(cap * 2), 800)   # 保守折算:cap token ≈ 2×字符(CJK 最坏 2tok/字)
    head_ch = int(total_ch * 0.65)
    tail_ch = total_ch - head_ch
    return res[:head_ch], ("\n…[中段已收起]…\n" + res[-tail_ch:]) if tail_ch else ""


def _cap_tool_result(name, args, workdir, res):
    """单个工具输出的窗口份额帽。read_file 指回原文件(分段重读/搜索两条出路,
    不落盘副本——防小模型按'重读全文'行事二次撑爆);其余工具全文落盘
    .mingbird/scratch/ 留指针;落盘失败退回截尾。短结果与预算内结果零改动。"""
    try:
        if not isinstance(res, str) or len(res) <= _PTR_MIN:
            return res
        cap = max(int(CTX_BUDGET * 0.30), 1500)   # bash slim 结果(~1.4K tok)可通行
        est = _estimate_tokens(res)
        if est <= cap:
            return res
        sl, el = args.get("start_line"), args.get("end_line")
        if name == "read_file":
            head, tail = _ptr_head_tail(res, cap)
            hint = ("定位细节:①read_file 带 start_line/end_line 分段读;"
                    "②run_bash 用 grep/python 一次完成搜索统计。")
            if sl or el:
                hint = "读取区间过大——请缩小区间分段读取。"
            return (head + tail
                    + f"\n…[本次读取共 {len(res)} 字符,超出上下文预算已收起中段。{hint}]")
        rel = _pointerize_tool_output(res, name)
        if rel:
            head, tail = _ptr_head_tail(res, cap)
            return (head + tail
                    + f"\n…[输出共 {len(res)} 字符,全文已存到 {rel}——"
                      f"read_file 可读;大文件用 run_bash grep 定位。]")
        return res[-max(int(cap * 2), 2000):] + f"\n…[已截断,原 {len(res)} 字符]"
    except Exception:
        return res


def _run_tool_impl(name, args, workdir, crawl_state=None):
    # harness 状态文件写保护:模型把 todo.json/.agent_state.json 当交付物覆写,
    # 会让计划面板/门禁/压缩回注全部失真(实测曾把整格炸成 error)。只拦这两个
    # 文件名——held-out 任务没有一格要求交付它们,真实产物不受影响。
    if name in ("create_file", "append_file", "edit_file"):
        _bn = os.path.normcase(os.path.basename(str(args.get("path", "")).replace("\\", "/")))
        if _bn in _HARNESS_STATE:
            return (f"[拒绝: {args.get('path')} 是 harness 的状态文件,不能直接写。"
                    f"建计划请用 todo(action=create, items=[\"步骤1\", \"步骤2\"]),"
                    f"勾选请用 todo(action=update, index=N) 或 todo(action=update, all=true);"
                    f"交付物请写到别的文件名。]")
    try:
        # 工具名别名:小模型常输出业界通名(write_file/list_directory 等),
        # 自动映射到鸣鸟内置工具,而非拒绝("工具已禁用"会让小模型陷入死循环)。
        _TOOL_ALIASES = {
            "write_file": "create_file", "save_file": "create_file",
            "read_text_file": "read_file", "cat": "read_file",
            "list_directory": "list_dir", "ls": "list_dir",
            "append_to_file": "append_file", "edit": "edit_file",
            "search_code": "search_files", "grep": "search_files",
            "delete": "delete_file", "bash": "run_bash", "shell": "run_bash",
        }
        if name in _TOOL_ALIASES:
            name = _TOOL_ALIASES[name]
        # v3.4.1:参数键别名归一(file_path→path, old_string→old, cmd→command 等)
        args = _normalize_param_keys(name, args)
        # v3.0.0:参数类型校正(字符串数字/布尔→真类型),错型给结构化反馈
        args, _tc_err = _coerce_args(name, args)
        if _tc_err:
            return _tc_err
        gate = _gate_check(name, args, workdir)
        if gate:
            # 子 agent 严重违规(虚拟机/系统区写、不可逆命令)→ 立即终止该子 agent
            # (exit 53;主 harness 见 53 不重试,直接回退主模型串行)
            if _child_sandbox is not None and _child_sandbox.should_terminate():
                print(f"[child-mode] 严重违规熔断(exit 53): {gate[:160]}", flush=True)
                sys.exit(53)
            return gate
        if is_mcp_tool(name):           # MCP 打散后的扁平工具:"服务器.工具名" → 路由到 mcp_call
            server, _, tool = name.partition(".")
            _args = _resolve_mcp_paths(args or {}, workdir)   # 相对路径→按工作目录解析为绝对路径
            _res = mcp_call(server, tool, _args)
            _low = str(_res).lower()
            if any(k in _low for k in ("access denied", "outside allowed", "not in allowed",
                                       "outside the allowed", "permission denied", "越权", "不在允许")):
                _res += ("\n[提示:这是 MCP 文件服务器自己的沙箱目录。要读写 agent 工作目录的文件,"
                         "请用内置 create_file/read_file/edit_file/list_dir;"
                         "MCP 的文件工具只对它配置的根目录有效。]")
            return _res
        if name=="create_file":
            # 覆盖自毁防护:既有非空文件被显著更短的内容覆盖 → 拒绝并指路(e2b WF-10 自毁实证)。
            # 确要整体替换:显式传 replace=true;要补充:append_file;要局部改:edit_file。
            if str(args["path"]).startswith("~"):
                return ("[安全垫:路径以 ~ 开头会按字面创建到家目录外,已拒绝。"
                        "请在当前工作目录内用相对路径(如 outputs/data.json)。]")
            p=os.path.join(workdir,args["path"])
            if os.path.exists(p) and not args.get("replace"):
                _old = os.path.getsize(p)
                _new = len(args.get("content",""))
                if _old > _CLOBBER_MIN_OLD and _new < _CLOBBER_RATIO * _old:
                    return (f"[覆盖防护: '{args['path']}' 已有 {_old} 字节内容,你的新内容只有 {_new} 字节"
                            f"(疑似把大文件覆盖成了小片段)。确要整体替换:加参数 replace=true 重试;"
                            f"要补充内容:用 append_file;要局部修改:用 edit_file。]")
            os.makedirs(os.path.dirname(p),exist_ok=True)
            open(p,"w",encoding="utf-8").write(args["content"])
            fixed = _auto_repair(p)
            tag = "已自动修复转义" if fixed else f"{len(args['content'])} bytes"
            return f"[created {args['path']} ({tag})]"
        if name=="read_file":
            p=os.path.join(workdir,args["path"])
            if not os.path.exists(p):
                return f"[not found: {args['path']}]"
            # 视觉接线:图片不按文本读(乱码),转 base64 随下一条消息附载给多模态模型。
            # 在爬行守卫之前:重看同一张图(视觉对照)是合法需求,且 read_text 兜底会读出乱码。
            if str(args["path"]).lower().endswith(_IMG_EXTS):
                real, inside = _safe_path(workdir, str(args["path"]))
                if not inside:
                    return "[blocked: 路径越界(工作目录边界守护)]"
                return _read_file_image(workdir, str(args["path"]), real)
            # 爬行守卫 v2(字节预算制):先按请求区间算出正常结果,守卫只做统计/限幅/提示,
            # 永不改变"返回哪段内容"、永不拒绝。预算 = clamp(2×文件大小, 64KB, 512KB)。
            # 读循环守护(2026-11-10)补上"停"的一半:封读路径直接拒绝;超预算限速
            # 3 次后硬拒绝;越界读取给明确信号并计数,×3 封读。按路径生效,不按工具。
            _ck = os.path.normcase(os.path.normpath(p))
            if _ck in _CRAWL_BANNED:
                return (f"[该文件已被封读(重复读取上限): '{args['path']}' 本次任务内不再可读,"
                        f"读它不会再有新内容。下一步:用 run_bash 跑脚本一次完成统计/搜索/聚合,"
                        f"或直接用 create_file 写产物;读其他文件不受影响。]")
            # 签名级封读:同一段内容(path+区间)被循环窗口判定为打转后才封,
            # 其他区间/其他文件照常可读——重读被挤掉的内容是合法策略,换区间是进展。
            _sigkey = (name, json.dumps(args, sort_keys=True, ensure_ascii=False))
            if _sigkey in _SIG_BANNED:
                return (f"[该区间已被封读(同一段内容重复读取): '{args['path']}' 的这一读取区间"
                        f"本次任务内不再返回内容——你已反复读过同一段。换其他区间或其他文件"
                        f"照常可读;推进任务请用 run_bash 跑脚本一次完成统计/搜索/聚合,"
                        f"或直接用 create_file 写产物。]")
            # 状态: [读取次数, 累计已服务字符, 已给建议次数, 已给过限速说明,
            #        超预算后已限速次数, 越界读取次数]
            _c = (_BATCH_CRAWL if crawl_state is None else crawl_state).get(_ck, [0, 0, 0, 0, 0, 0])
            _c[0] += 1
            # 按需精读:start_line/end_line 只读指定行区间(科研场景精读全文落盘文件)
            sl = int(args.get("start_line", 0) or 0)
            el = int(args.get("end_line", 0) or 0)
            lines = read_text(p).splitlines()
            if sl > 0 or el > 0:
                if el <= 0: el = len(lines)
                if sl > len(lines):
                    # 越界读取:旧实现返回空 chunk + 自相矛盾的"已读取 301-84 行" meta,
                    # 模型读不出"已经读完",只会继续 +20 烧轮次。给出明确信号,×3 封读。
                    _c[5] += 1
                    (_BATCH_CRAWL if crawl_state is None else crawl_state)[_ck] = _c
                    if _c[5] >= 3:
                        _CRAWL_BANNED.add(_ck)
                        return (f"[读取越界且已封读: '{args['path']}' 只有 {len(lines)} 行,"
                                f"你已连续 {_c[5]} 次读取超出末尾的区间。本文件本次任务内不再可读,"
                                f"请用已有内容推进:写产物用 create_file,统计/搜索用 run_bash 跑脚本"
                                f"一次完成;读其他文件不受影响。]")
                    return (f"[读取越界: 该文件只有 {len(lines)} 行,start_line={sl} 已超出。"
                            f"文件内容已读完,继续增大行号不会有新内容。"
                            f"请用已有内容推进:写产物用 create_file,统计/搜索用 run_bash 跑脚本"
                            f"一次完成;需要回看就改用文件内的行号区间。]")
                chunk = lines[max(0, sl-1):el]
                meta = f"\n[文件共 {len(lines)} 行,已读取 {max(0,sl-1)+1}-{min(el,len(lines))} 行。需要其他部分用 read_file(start_line=.., end_line=..)。]"
                body = "\n".join(chunk)[:6000]
            else:
                meta = ""
                body = read_text(p)[:6000]
            _c[1] += len(body.encode("utf-8", "ignore"))   # 预算按字节(getsize),消耗同口径
            try:
                _budget = min(max(_CRAWL_BUDGET_MULT * os.path.getsize(p),
                                  _CRAWL_BUDGET_FLOOR), _CRAWL_BUDGET_CAP)
            except OSError:
                _budget = _CRAWL_BUDGET_FLOOR
            if _c[1] > _budget:
                # 预算耗尽:限速而非拒绝(前两次)。此后"只劝不停"成了死循环的温床
                # (每一轮都"成功返回",模型没有任何失败信号)——第 3/4 次限速硬拒绝,
                # 第 5 次起封读该路径。按路径生效,不按工具。
                _c[4] += 1
                if _c[4] >= 5:
                    _CRAWL_BANNED.add(_ck)
                    (_BATCH_CRAWL if crawl_state is None else crawl_state)[_ck] = _c
                    return (f"[该文件已被封读(限速读取次数上限): '{args['path']}' 超出预算 {_budget} 字节后"
                            f"你仍读取了 {_c[4]} 次。本次任务内本文件不再可读。下一步:"
                            f"用 run_bash 跑脚本一次完成统计/搜索/聚合,或直接用 create_file 写产物;"
                            f"读其他文件不受影响。]")
                if _c[4] >= 3:
                    (_BATCH_CRAWL if crawl_state is None else crawl_state)[_ck] = _c
                    return (f"[crawl-guard(硬拦): '{args['path']}' 累计读取 {_c[1]} 字节,"
                            f"已超出预算 {_budget}(按 {_CRAWL_BUDGET_MULT}×文件大小),"
                            f"且超预算后你仍读取了 {_c[4]} 次。本文件内容已读完,这一次不返回内容。"
                            f"必须换动作:用 run_bash 跑脚本一次完成统计/搜索/聚合,"
                            f"或直接用 create_file 写产物;读其他文件不受影响。]")
                # 预算耗尽:限速而非拒绝。首次给完整出路说明(含可照抄的脚本示例),
                # 之后一行短提示;返回的是所请求区间的前 2000 字符——进度不断。
                if not _c[3]:
                    _c[3] = 1
                    note = (f"[crawl-guard: '{args['path']}' 累计已读取 {_c[1]} 字节,超出本文件"
                            f"预算 {_budget}(按 {_CRAWL_BUDGET_MULT}×文件大小)。读取不会被拒绝,"
                            f"但本文件后续每次最多返回 {_CRAWL_THROTTLE} 字符。要高效处理此文件,"
                            f"用 run_bash 跑 python 脚本一次完成统计/搜索/聚合,例如:\n"
                            f"  python -c \"import collections; ls=open(r'{args['path']}',encoding='utf-8').readlines(); "
                            f"print(collections.Counter(w for l in ls for w in l.split()).most_common(10))\"\n"
                            f"把结果写进产物文件,需要细节时再精确回看。]")
                else:
                    note = (f"[crawl-guard: '{args['path']}' 读取限速中(每次最多 {_CRAWL_THROTTLE} 字符,"
                            f"累计 {_c[1]}/{_budget})。用 run_bash 脚本可一次取全。]")
                (_BATCH_CRAWL if crawl_state is None else crawl_state)[_ck] = _c
                return note + "\n" + body[:_CRAWL_THROTTLE] + meta
            if _c[0] in _CRAWL_NUDGE_AT and _c[2] < 2:
                # 温和建议:只在第 4/10 次读取时各一行,不改变返回数据。
                _c[2] += 1
                (_BATCH_CRAWL if crawl_state is None else crawl_state)[_ck] = _c
                return (f"[提示: 这是第 {_c[0]} 次读取 '{args['path']}'。若在做统计/搜索/聚合,"
                        f"用 run_bash 跑 python 脚本一次完成更快;单纯回看可忽略本提示。]"
                        "\n" + body + meta)
            (_BATCH_CRAWL if crawl_state is None else crawl_state)[_ck] = _c
            return body + meta
        if name=="edit_file":
            p=os.path.join(workdir,args["path"])
            try:
                s = open(p, encoding="utf-8", errors="replace", newline="").read()
            except Exception:
                s = read_text(p)
            # 编辑前备份 .bak,模型改坏文件时可回滚
            try:
                if os.path.exists(p):
                    import shutil as _sh
                    _sh.copy2(p, p + ".bak")
            except Exception:
                pass
            updated, match_mode, diag = _apply_smart_edit(s, str(args["old"]), str(args["new"]))
            if updated is None:
                return (f"[edit failed: old text not found ({diag})] "
                        f"请根据上方行号片段修正 old 文本,或改用 create_file 整体重写。")
            open(p,"w",encoding="utf-8",newline="").write(updated)
            fixed = _auto_repair(p)
            extra_tag = f"·{match_mode}" if match_mode and match_mode != "exact" else ""
            tag = ("已备份+自动修复转义" if fixed else "已备份") + extra_tag
            return f"[edited {args['path']} ({tag}),.bak 备份可用]"
        if name=="append_file":
            p=os.path.join(workdir,args["path"]); open(p,"a",encoding="utf-8").write(args["content"])
            _auto_repair(p)
            return f"[appended {args['path']}]"
        if name=="delete_file":
            p=os.path.join(workdir,args["path"])
            if os.path.exists(p):
                # 可回滚删除:移入工作目录内回收站,而非直接抹除(小模型无故删文件的安全垫)
                try:
                    _trash=os.path.join(workdir,".mingbird_trash"); os.makedirs(_trash,exist_ok=True)
                    _dst=os.path.join(_trash, f"{os.path.basename(p)}.{time.strftime('%H%M%S')}.trash")
                    os.replace(p,_dst)
                    return f"[deleted {args['path']} → 已移入 .mingbird_trash/(可恢复)]"
                except OSError:
                    os.remove(p)
                    return f"[deleted {args['path']}]"
            return f"[not found: {args['path']}]"
        if name=="list_dir":
            _sigkey = (name, json.dumps(args, sort_keys=True, ensure_ascii=False))
            if _sigkey in _SIG_BANNED:
                return (f"[该列目录调用已被封读(同一段内容重复读取): 本次任务内不再返回。"
                        f"推进任务请用 create_file 写产物,或换一个完全不同的动作。]")
            d=os.path.join(workdir,args.get("path","."))
            return "\n".join(sorted(os.listdir(d))) if os.path.isdir(d) else f"[not a dir: {d}]"
        if name=="search_files":
            d=os.path.join(workdir,args.get("path") or ".")
            raw_pat = str(args["pattern"])
            try:
                pat = re.compile(raw_pat)
            except re.error:
                pat = re.compile(re.escape(raw_pat))
            def _scan_dir(rx):
                hits = []
                if os.path.isfile(d):
                    for i, line in enumerate(open(d, encoding="utf-8", errors="ignore"), 1):
                        if rx.search(line):
                            hits.append(f"{os.path.basename(d)}:{i}: {line.strip()[:120]}")
                        if len(hits) >= 30:
                            break
                    return hits
                for root, dirs, files in os.walk(d):
                    # 允许显式搜索 .mingbird/scratch(C档指针化输出 grep-first 回捞),
                    # 默认遍历工作区时跳过 .git/__pycache__ 等噪声目录
                    dirs[:] = [x for x in dirs if x not in (".git", "__pycache__", "node_modules")]
                    for f in files[:200]:
                        fp = os.path.join(root, f)
                        try:
                            for i, line in enumerate(open(fp, encoding="utf-8", errors="ignore"), 1):
                                if rx.search(line):
                                    hits.append(f"{os.path.relpath(fp, d)}:{i}: {line.strip()[:120]}")
                                if len(hits) >= 30:
                                    break
                        except Exception:
                            pass
                        if len(hits) >= 30:
                            break
                    if len(hits) >= 30:
                        break
                return hits
            out = _scan_dir(pat)
            if not out and not (pat.flags & re.IGNORECASE):
                # 大小写敏感无命中时自动回退大小写不敏感(小模型常写错符号大小写)
                try:
                    out = _scan_dir(re.compile(raw_pat, re.IGNORECASE))
                except re.error:
                    out = _scan_dir(re.compile(re.escape(raw_pat), re.IGNORECASE))
            return "\n".join(out) or "(no matches)"
        if name=="run_python":
            # v1.9.1:冻结解释器直跑 Python(用户机器无需装 Python)。
            # 场景:office_word/office_excel/image_batch 等通用 skill 的执行底座;
            # pandas/numpy/PIL 随包可用。安全模型与 run_bash 同款:危险子串硬拦 +
            # 破坏性分级,工作目录沙箱;进程隔离 + 300s 超时进程树杀。
            code = str(args["code"]) if "code" in args else str(args["script"])
            low = code.lower()
            if any(d in low for d in _DANGER_CMD):
                return "[安全门拦截:代码含危险操作,已拒绝执行。]"
            if os.environ.get("AGENT_UNSAFE") != "1":
                _risk = _risk_classify(code, workdir)
                if _risk:
                    return _risk
            import tempfile as _tf
            fd, script = _tf.mkstemp(suffix=".py", prefix="mb_run_", text=True)
            with os.fdopen(fd, "w", encoding="utf-8") as _f:
                _f.write(code)
            try:
                _env = _pp.exec_env()   # v3.0.0:收敛到 platform_profile(UTF-8 内建)
                proc = subprocess.Popen(_python_hook_cmd(script),
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        cwd=workdir, env=_env,
                                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                try:
                    _ob, _eb = proc.communicate(timeout=BASH_TIMEOUT)
                    out_s, err_s = _decode_console(_ob), _decode_console(_eb)
                except subprocess.TimeoutExpired:
                    if os.name == "nt":
                        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                                       capture_output=True, shell=False, creationflags=NOWIN)
                    else:
                        import signal as _sig
                        try: os.killpg(os.getpgid(proc.pid), _sig.SIGKILL)
                        except Exception: proc.kill()
                    try:
                        _ob, _eb = proc.communicate(timeout=10)
                        out_s, err_s = _decode_console(_ob), _decode_console(_eb)
                    except Exception: out_s, err_s = "", ""
                    return _format_bash_out(proc.returncode or 1,
                                            (out_s or "")[:4000] + f"\n[已超时:{BASH_TIMEOUT} 秒上限,进程树已终止 · timed out after {BASH_TIMEOUT}s]",
                                            err_s or "", small_model=_SLIM_OUTPUT_MODE)
                return _format_bash_out(proc.returncode, out_s or "", err_s or "",
                                        small_model=_SLIM_OUTPUT_MODE)
            finally:
                try: os.remove(script)
                except Exception: pass
        if name=="run_bash":
            cmd = str(args["command"])
            cmd = re.sub(r"\\+n", "\n", cmd)
            cmd = re.sub(r"\\+t", "\t", cmd)
            cmd = re.sub(r'\\+"', '"', cmd)
            cmd = re.sub(r"\\+'", "'", cmd)
            # v2.0.3 shell 改写前置快照(issue #3):sed -i/> 重定向等就地改写
            # 此前完全绕开 .bak 安全网,执行前把命令点名的既有文件各备一份。
            _snapped = _bash_snapshot(cmd, workdir)
            # 子进程 UTF-8 内建(GBK 修复):交付版不依赖机器全局 hack(如 sitecustomize),
            # python 子进程的 stdout 编码由这里统一保证,否则含非 ASCII 输出的脚本在
            # GBK 控制台下 UnicodeEncodeError(批次 1 agent-mini 同型环境税的前车之鉴)
            # v3.0.0:环境拼装收敛到 platform_profile.exec_env(行为不变)
            _env = _pp.exec_env()
            # 读端编码健壮性(35b GAIA L1-03/04/05 三格毒杀实证):cmd 内建命令/
            # 非 python 程序在中文 Windows 上输出 GBK 字节,按 utf-8 硬解曾把
            # reader 线程炸死(run_bash 挂掉)。v2.0.0 起改为字节捕获 +
            # _decode_console(utf-8 优先,GBK 回退):GBK 报错原文可读,模型能
            # 看懂"系统找不到指定的路径"而不再瞎试;永不崩。
            proc = subprocess.Popen(cmd,shell=True,stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE,cwd=workdir,env=_env,
                                    creationflags=NOWIN,
                                    start_new_session=(os.name!="nt"))
            try:
                _ob, _eb = proc.communicate(timeout=BASH_TIMEOUT)
                out_s, err_s = _decode_console(_ob), _decode_console(_eb)
            except subprocess.TimeoutExpired:
                # 只杀 shell 会留孤儿孙进程(握住 stdout 管道让本调用永久挂住):
                # Windows 按进程树杀;POSIX 已设进程组,组杀。
                if os.name=="nt":
                    subprocess.run(["taskkill","/F","/T","/PID",str(proc.pid)],
                                   capture_output=True, shell=False, creationflags=NOWIN)
                else:
                    import signal as _sig
                    try: os.killpg(os.getpgid(proc.pid), _sig.SIGKILL)
                    except Exception: proc.kill()
                try:
                    _ob, _eb = proc.communicate(timeout=10)
                    out_s, err_s = _decode_console(_ob), _decode_console(_eb)
                except Exception: out_s, err_s = "", ""
                note = f"\n[已超时:{BASH_TIMEOUT} 秒上限,进程树已终止 · timed out after {BASH_TIMEOUT}s]"
                return _format_bash_out(proc.returncode or 1,
                                        (out_s or "")[:4000] + note,
                                        err_s or "", small_model=_SLIM_OUTPUT_MODE)
            rc = proc.returncode
            out = _format_bash_out(rc, out_s or "", err_s or "",
                                   small_model=_SLIM_OUTPUT_MODE)
            if _snapped:
                out += f"\n[已自动备份可回滚: {'、'.join(_snapped)} → 同名.bak]"
            # 常见 Linux 绝对路径幻觉(/workspace /data /tmp 等),给提示
            # 常见 Linux 绝对路径幻觉(/workspace /data /tmp 等),给提示。
            # 仅 Windows 注入:POSIX 上 ls /usr、cat /etc/hosts 是正常命令,
            # 这条提示会持续误导小模型改用 C:\ 路径(移植审查 P1)。
            if os.name == "nt" and (re.search(r"(^|\s)(cd|mkdir|ls|rm|cat|touch)\s+/(?!Users|home|[A-Za-z]:)", cmd) or "cd /workspace" in cmd):
                out += "\n[提示: 这是 Windows,不要用 /data /tmp /workspace 等 Linux 路径。工作目录已设定,直接用相对路径或本机盘符路径。]"
            # bash 风格 `time cmd` 在 Windows cmd 里不是计时(会提示改系统时间),给提示
            if os.name == "nt" and re.match(r"^\s*time\s+", cmd):
                out += "\n[提示: Windows 无 bash 的 time 命令。请在脚本内用 python time 模块计时,或用 python -c 执行计时。]"
            return out
        if name=="web_search": return web_search(args["query"])
        if name=="web_search_multi": return web_search_multi(args.get("queries", []), int(args.get("max_results", 3)))
        if name=="batch_tools": return batch_tools(args.get("calls", []), workdir, crawl_state=crawl_state)
        if name=="web_fetch": return web_fetch(args["url"], workdir)
        if name=="memory_store": return memory_store(args["text"])
        if name=="memory_recall": return memory_recall(args["query"], int(args.get("limit",3)))
        if name=="todo":
            act = args.get("action","list")
            if act=="create":
                # 参数宽容:小模型常用 plan/steps/items 等别名,或传整个字符串。
                items = args.get("items") or args.get("plan") or args.get("steps") or []
                if isinstance(items, str):
                    items = [ln.strip(" -0123456789.") for ln in items.splitlines() if ln.strip()]
                items = [str(i) for i in items if str(i).strip()]
                if not items:
                    return "[todo create: no items found. Pass items as a list of strings, e.g. items=[\"step 1\", \"step 2\"]]"
                save_todo(workdir,[{"item":i,"done":False} for i in items])
                return load_todo_str(workdir)
            if act=="update":
                t=load_todo(workdir)
                if not t:
                    return "[todo update: 计划为空。先调用 todo(action=create, items=[...]) 建计划。]"
                done_flag = bool(args.get("done", True))
                if args.get("all"):
                    # 批量勾选:任务收尾时一次性同步计划,给小模型一条便宜的退出路径
                    for x in t: x["done"]=done_flag
                    save_todo(workdir,t)
                    return load_todo_str(workdir)
                idx = args.get("index", 0)
                if isinstance(idx, (list, tuple)):
                    idx = [i for i in idx if isinstance(i, (int, float))]
                else:
                    idx = [idx]
                hit = 0
                for i in idx:
                    try:
                        j = int(i)
                    except (TypeError, ValueError):
                        continue
                    if 1 <= j <= len(t):
                        t[j-1]["done"]=done_flag; hit += 1
                save_todo(workdir,t)
                if not hit:
                    valid = ", ".join(str(k) for k in range(1, len(t)+1))
                    return (f"[todo update: index 无效(计划共 {len(t)} 项,可用 index: {valid})。"
                            f"要全部勾选请用 todo(action=update, all=true)。]")
                return load_todo_str(workdir)
            return load_todo_str(workdir)
        if name=="skills":
            return list_skills(workdir) if args.get("action","list")=="list" else load_skill(args.get("name",""), workdir)
        if name=="mcp_call": return mcp_call(args["server"], args["tool"], args.get("args",{}))
        if name=="list_ai_services":
            svcs = local_ai.public_services(kind=(args.get("kind") or None))
            if not svcs:
                return ("[当前未配置扩展本地 AI 服务。用户可在桌面「AI 工坊 → 服务管理」或 "
                        "~/.ollama_agent/config.json 的 ai_services 字段中添加生图/生视频/TTS/STT/翻译/自定义服务。"
                        "注:STT 语音转写默认支持内置 Sherpa-ONNX 离线转写 WAV。]")
            lines = []
            for s in svcs:
                mark = "★默认" if s.get("is_default") else ""
                st = "启用" if s.get("enabled") else "停用"
                lines.append(
                    f"- {s['id']} | {s['name']} | kind={s['kind']} | protocol={s['protocol']} "
                    f"| model={s.get('model') or '-'} | {st} {mark}".strip())
            return "已配置的本地/扩展 AI 服务:\n" + "\n".join(lines)
        if name in ("generate_image", "generate_video", "text_to_speech",
                    "speech_to_text", "translate_text", "call_ai_service"):
            kind_map = {
                "generate_image": "image",
                "generate_video": "video",
                "text_to_speech": "tts",
                "speech_to_text": "stt",
                "translate_text": "translate",
                "call_ai_service": None,
            }
            # 校验必填参数以触发统一 KeyError 缺参引导
            for rk in _REQ_ARGS.get(name, []):
                _ = args[rk]
            params = dict(args)
            svc_ref = params.pop("service", None)
            extra_params = params.pop("params", None)
            if isinstance(extra_params, dict):
                for ek, ev in extra_params.items():
                    params.setdefault(ek, ev)
            try:
                res = local_ai.invoke_service(
                    kind=kind_map[name], service_ref=svc_ref, workdir=workdir, **params)
                return local_ai.format_result_for_agent(res)
            except local_ai.LocalAIError as le:
                return f"[tool error: {le}]"
        if name=="enable_tools": return enable_advanced_tools(args.get("tools",[]))
        if name=="finish": return "[TASK_COMPLETE] " + args.get("summary","")
    except KeyError as e:
        # 缺参数是本地小模型最常见的失败模式,给可操作的提示;写类工具附最小正确示例
        # (WF-08 e2b 取证:连续 3 次 create_file 丢 path,抽象提示不足以矫正)
        req = _REQ_ARGS.get(name, [])
        got = list(args.keys())
        missing = req if not got else [k for k in req if k not in args]
        _ex = ""
        if name == "create_file":
            _ex = ' 正确示例: create_file(path="app.py", content="...文件内容...")'
        elif name in ("edit_file", "append_file"):
            _kv = 'old="旧文本", new="新文本"' if name == "edit_file" else 'content="追加内容"'
            _ex = ' 正确示例: ' + name + '(path="文件名", ' + _kv + ')'
        return (f"[tool error: {name} 缺少参数 {e}。必须提供参数: {missing or req}。"
                f"你实际传了: {got}。{_ex}请补全参数后原样重试(内容不变,只补上缺失的参数)。]")
    except Exception as e:
        return f"[tool error: {e}]"
    return "[unknown tool]"

# ---------------- API 调用 ----------------
_THINK_CAP_CACHE = {}   # model -> True/False/None(探测失败);进程内缓存,/api/show 每模型只查一次

def _model_can_think(model):
    """查模型是否具备 thinking 能力(/api/show capabilities)。探测失败返回 None(未知)。
    v1.7.0 起不再参与载荷构造(三态思考显式下发 + 400 去参重试兜底),保留供诊断/测试。
    v2.1.1:OpenAI 兼容引擎无 /api/show,思考能力由服务端决定 → 直接未知。"""
    if appconfig.backend_openai():
        return None
    if model not in _THINK_CAP_CACHE:
        try:
            req = urllib.request.Request(f"{appconfig.ollama_host()}/api/show",
                data=json.dumps({"model": model}).encode(),
                headers={"Content-Type": "application/json"})
            with appconfig.local_open(req, timeout=10) as r:
                caps = json.load(r).get("capabilities") or []
            _THINK_CAP_CACHE[model] = "thinking" in caps
        except Exception:
            _THINK_CAP_CACHE[model] = None
    return _THINK_CAP_CACHE[model]

# ---------------- v1.8.0 云端 provider(OpenAI 兼容端点) ----------------
class _LocalToolTurn(dict):
    """Only dict keys reach JSON sessions, transcripts, checkpoints and Ollama."""
    def __init__(self, message, target, reasoning):
        super().__init__(message)
        self.target = target
        self.reasoning = reasoning

    def for_history(self):
        # Leave the normalized response (including its display channel) intact.
        fields = {k: self[k] for k in ("role", "content", "tool_calls")}
        return _LocalToolTurn(fields, self.target, self.reasoning)


def _end_tool_replay(messages):
    """Interactive mode reuses this list for the next task."""
    for i, message in enumerate(messages):
        if isinstance(message, _LocalToolTurn):
            messages[i] = dict(message)
    return messages


def _with_tool_reasoning(message, target, reasoning):
    # Only the explicit wire field is replayable. Display text may also include inline <think>.
    if (target and message.get("tool_calls") and isinstance(reasoning, str)
            and reasoning.strip()):
        return _LocalToolTurn(message, target, reasoning)
    return message


def _cloud_to_openai_messages(messages, *, replay_to=None):
    """ollama 形态 messages → OpenAI 形态。tool 角色按相邻 assistant.tool_calls
    顺序配对 tool_call_id(2026-09-20 探针代理同款逻辑,已实测四 harness 通)。"""
    out, last_ids, pending_ids = [], [], []
    for m in messages:
        role = m.get("role")
        if role == "system":
            out.append({"role": "system", "content": m.get("content", "")})
        elif role == "user":
            c = m.get("content", "")
            out.append({"role": "user", "content": c if isinstance(c, str)
                        else json.dumps(c, ensure_ascii=False)})
        elif role == "assistant":
            tcs = m.get("tool_calls") or []
            om = {"role": "assistant", "content": m.get("content") or None}
            ids = []
            if tcs:
                if replay_to and isinstance(m, _LocalToolTurn) and m.target == replay_to:
                    om["reasoning_content"] = m.reasoning
                otcs = []
                for i, tc in enumerate(tcs):
                    fn = tc.get("function", {})
                    args = fn.get("arguments")
                    if not isinstance(args, str):
                        args = json.dumps(args or {}, ensure_ascii=False)
                    cid = tc.get("id") or (last_ids[i] if i < len(last_ids) else f"call_{len(out)}_{i}")
                    ids.append(cid)
                    otcs.append({"id": cid, "type": "function",
                                 "function": {"name": fn.get("name"), "arguments": args}})
                om["tool_calls"] = otcs
            out.append(om)
            last_ids = ids
            pending_ids.extend(ids)          # tool 消息按序消耗(FIFO)
        elif role == "tool":
            cid = m.get("tool_call_id")
            if not cid and pending_ids:
                cid = pending_ids.pop(0)
            out.append({"role": "tool", "tool_call_id": cid or "call_0",
                        "content": str(m.get("content", ""))})
    return out

# ---------------- v3.3.2 思考深度:OpenAI 兼容方言阶梯 ----------------
# 思考开关的请求字段写法市面不统一(2026-12-08/09 实测,用户 Strata 服务端 12 组
# 对照 + 本机 Ollama 0.35.1 字段探测):
#   reasoning_effort: "off"|"low"|"medium"|"high"  Strata✓(off→0/low→54/medium→182
#     reasoning 字符) OpenAI 标准✓;Strata 服务端 medium→high 映射
#   chat_template_kwargs:{enable_thinking:bool}    Strata✓ vLLM/SGLang/Qwen3 系✓
#   顶层 enable_thinking:bool                      Strata 静默忽略(选 off 思考仍
#     277 字符!v1.8.0 云端默认发的正是它,等于从没关过);DashScope/Qwen 官方系✓
#   Ollama /api/chat                               只认顶层 think 布尔;ctk/options/
#     顶层 reasoning_effort 全部静默忽略(实测),think:"high" 字符串接受但与 true 不可辨
# 策略:按阶梯序下发,服务端回 400/422 且报错点名思考字段 → 降下一档重试;成功档
# 按端点缓存(后续请求直接命中,不再探)。全部被拒 → 不带思考字段跟随服务端默认
# (每端点如实打一次日志,不静默)。"静默忽略"型服务器(收字段但不生效)无法在带
# 内检测,阶梯不为此兜底——实测 Strata 认 effort,主流自托管认 ctk,已覆盖。
_THINK_DIALECT = {}     # base_url → 上次成功的档位下标
_THINK_DEGRADED = set() # 已警告过"全被拒"的端点(每端点只说一次)

def _think_rungs(level):
    """规范档位 → 候选字段组阶梯(default→[{}] 不带字段)。下标即缓存键。"""
    if level not in ("off", "low", "medium", "high"):
        return [{}]
    _off = level == "off"
    return [
        {"reasoning_effort": "off" if _off else level},
        {"chat_template_kwargs": {"enable_thinking": not _off}},
        {"enable_thinking": not _off},
        {},
    ]

_THINK_400_EVIDENCE = ("reasoning_effort", "chat_template_kwargs", "enable_thinking",
                       "unrecognized", "unsupported", "unknown", "unexpected", "extra")

def _think_candidates(level, base_url):
    """[(档位下标, 字段组)] 探测序:缓存档优先,其余按阶梯序。"""
    rungs = _think_rungs(level)
    order = list(range(len(rungs)))
    k = _THINK_DIALECT.get(base_url)
    if isinstance(k, int) and 0 <= k < len(order):
        order.remove(k)
        order.insert(0, k)
    return [(i, rungs[i]) for i in order]

def _think_send(url, base_body, headers, level, base_url, opener, timeout):
    """带思考档位方言阶梯的 OpenAI 兼容 /chat/completions 发送。
    opener(req)→响应(调用方传 appconfig.local_open 或 urllib.request.urlopen,
    云端按设计走代理、本地回环直连)。400/422 且报错点名思考字段 → 下一档;
    其余错误原样抛(不是方言问题,重试只会浪费)。成功回写方言缓存。"""
    import urllib.error as _ue
    cands = _think_candidates(level, base_url)
    last_err = None
    for n, (idx, patch) in enumerate(cands):
        body = dict(base_body)
        body.update(patch)
        r = urllib.request.Request(url, data=json.dumps(body).encode(),
                                   headers=dict(headers))
        try:
            resp = opener(r, timeout=timeout)
        except _ue.HTTPError as e:
            if e.code in (400, 422) and n + 1 < len(cands):
                try:
                    err_body = e.read().decode("utf-8", "replace")
                except Exception:
                    err_body = ""
                if any(k in err_body.lower() for k in _THINK_400_EVIDENCE):
                    last_err = e
                    continue
            raise
        else:
            _THINK_DIALECT[base_url] = idx
            # 降级警告只在用户显式选了档位(off/low/medium/high)却全被拒时说;
            # default/非法值本来就不带字段,没什么可警告的。
            if (idx == len(cands) - 1 and level in ("off", "low", "medium", "high")
                    and base_url not in _THINK_DEGRADED):
                _THINK_DEGRADED.add(base_url)
                print(f"[think] {level} 档:服务端拒收全部已知字段写法,"
                      f"跟随服务端默认(本端点不再重复提示)", flush=True)
            return resp
    raise last_err

def _call_cloud(cloud, model, messages, tools, stream, on_token, on_think):
    """云端 OpenAI 兼容端点调用;返回结构与 call_chat 本地路径一致。
    offline_mode 已在 appconfig.cloud_provider() 层拦截(断网=本地)。
    v3.3.2:移除 v1.8.0 的无条件顶层 enable_thinking:False——实测该写法被 Strata
    式服务器静默忽略(思考从未关成),严格 OpenAI 式服务器还会 400 拒收未知字段。
    现在 default 档不带任何思考字段(跟随服务端默认),显式档位走方言阶梯。
    v3.3.2(用户需求):云端真流式——stream=True 时请求 SSE,思考/回答随到随回调
    (旧版固定 stream:False 憋到结尾一次性吐,GUI 看不到云端模型的流式过程)。
    SSE 消费与本地 openai 路径共享 _openai_stream_sse。"""
    req = {"model": cloud["model"],
           "messages": _cloud_to_openai_messages(messages),
           "stream": bool(stream)}
    if NUM_PREDICT and NUM_PREDICT > 0:
        req["max_tokens"] = NUM_PREDICT       # -1=不限:OpenAI 兼容端点无负值语义,省略字段用 provider 默认
    if TEMP is not None:
        req["temperature"] = TEMP
    if tools:
        req["tools"] = tools
        req["tool_choice"] = "auto"
    headers = {"Content-Type": "application/json",
               "Authorization": "Bearer " + cloud.get("api_key", "")}
    resp = _think_send(
        cloud["base_url"].rstrip("/") + "/chat/completions", req, headers,
        THINK, cloud["base_url"], urllib.request.urlopen,
        900 if not stream else API_TIMEOUT_OPEN)
    if not stream:
        with resp:
            d = json.loads(resp.read())
        msg = d["choices"][0]["message"]
        om = {"role": "assistant", "content": msg.get("content") or ""}
        if msg.get("reasoning_content"):
            om["reasoning_content"] = msg["reasoning_content"]
        if msg.get("tool_calls"):
            om["tool_calls"] = [{"id": tc.get("id"), "type": "function",
                                 "function": {"name": tc["function"]["name"],
                                              "arguments": json.loads(tc["function"]["arguments"] or "{}")}}
                                for tc in msg["tool_calls"]]
        usage = d.get("usage") or {}
        # 非流式:回调一次性触发(压缩/问答等内部调用不带回调,guard 即跳过)
        c = om.get("content") or ""
        if c and on_token:
            on_token(c)
        rc = om.get("reasoning_content")
        if rc and on_think:
            on_think(rc)
    else:
        with resp:
            om, usage = _openai_stream_sse(resp, on_token, on_think)
    res = {"model": cloud["model"], "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
           "message": om, "done": True,
           "done_reason": "tool_calls" if om.get("tool_calls") else "stop",
           "prompt_eval_count": usage.get("prompt_tokens"),
           "eval_count": usage.get("completion_tokens"),
           "cached_prompt_tokens": ((usage.get("prompt_tokens_details") or {}).get("cached_tokens")
                                    or usage.get("prompt_cache_hit_tokens"))}
    return res

# ---------------- v2.1.1 OpenAI 兼容本地引擎(LM Studio / llama.app / llama-server / Jan / vLLM) ----------------
# llama.app(llama.cpp 官方桌面应用)本地服务在 :9931/v1、LM Studio 在 :1234/v1、
# llama-server 在 :8080/v1,全部说 OpenAI 协议 → 一个自定义 base_url 全覆盖。
_THINK_TAG_RE = re.compile(r"<think>(.*?)</think>", re.S)

def _split_inline_thinking(content):
    """非流式:把混在 content 里的 <think>...</think> 剥出来。服务端没配 reasoning
    解析器时 Qwen 系就这样吐。返回 (正文, 思考)。未闭合的尾随 <think> 整段算思考
    (输出被 max_tokens 截断时的形态)。"""
    if not content or "<think>" not in content:
        return content or "", ""
    thinks = _THINK_TAG_RE.findall(content)
    body = _THINK_TAG_RE.sub("", content)
    if "<think>" in body:                       # 残留 = 未闭合的开标签
        _pre, _, _post = body.partition("<think>")
        thinks.append(_post)
        body = _pre
    return body.strip(), "".join(thinks).strip()

class _InlineThinkSplitter:
    """流式版行内 <think> 分流器。开标签未闭合期间扣住正文回调,闭合后整段转
    思考通道,保证 GUI 正文流不闪现思考文本;跨 chunk 撕裂的半个标签
    ("<th"+"ink>")扣在缓冲里等下一个 chunk 再判。"""
    def __init__(self):
        self._buf = ""
        self._in_think = False

    @staticmethod
    def _hold(buf, tag):
        """buf 尾部有多少字符可能是撕裂标签的前缀(须扣住不下发)。"""
        for k in range(min(len(tag) - 1, len(buf)), 0, -1):
            if tag.startswith(buf[-k:]):
                return k
        return 0

    def feed(self, s):
        """吃一个增量,返回 (正文增量, 思考增量)。"""
        self._buf += s
        body, think = [], []
        while True:
            tag = "</think>" if self._in_think else "<think>"
            i = self._buf.find(tag)
            if i >= 0:
                (think if self._in_think else body).append(self._buf[:i])
                self._buf = self._buf[i + len(tag):]
                self._in_think = not self._in_think
                continue
            h = self._hold(self._buf, tag)
            (think if self._in_think else body).append(self._buf[:len(self._buf) - h])
            self._buf = self._buf[len(self._buf) - h:] if h else ""
            return "".join(body), "".join(think)

    def finish(self):
        """流结束:剩余缓冲归位(未闭合的思考整段算思考;疑似半个标签的尾巴按
        原文归正文——它本来就不是标签)。"""
        rest, self._buf = self._buf, ""
        if self._in_think:
            self._in_think = False
            return "", rest
        return rest, ""

def _openai_normalize_message(msg, *, replay_to=None):
    """OpenAI chat.completions message → ollama /api/chat 同构形态。
    工具参数兼容 str/dict 两种回传(标准是 JSON 字符串,LM Studio 偶发已解析对象);
    解析不了的字符串包成 {"_raw": ...} 保住现场,让工具侧给可纠正的报错。"""
    om = {"role": "assistant", "content": msg.get("content") or ""}
    rc = msg.get("reasoning_content") or msg.get("reasoning") or ""
    body, inline = _split_inline_thinking(om["content"])
    om["content"] = body
    _th = ((rc or "") + (inline or "")).strip()
    if _th:
        om["thinking"] = _th                # 与本地流式分支同字段名,主循环 3454 行同款读取
    if msg.get("tool_calls"):
        tcs = []
        for tc in msg["tool_calls"]:
            fn = tc.get("function") or {}
            _a = fn.get("arguments")
            if isinstance(_a, str):
                if not _a.strip():
                    _a = {}
                else:
                    try:
                        _a = json.loads(_a)
                    except Exception:
                        _fixed, _ = _normalize_tool_args(fn.get("name", ""), _a)
                        _a = _fixed if isinstance(_fixed, dict) else {"_raw": _a}
            elif not isinstance(_a, dict):
                _a = {}
            tcs.append({"id": tc.get("id"), "type": "function",
                        "function": {"name": fn.get("name"), "arguments": _a}})
        om["tool_calls"] = tcs
    return _with_tool_reasoning(om, replay_to, msg.get("reasoning_content"))

def _openai_tc_args_from_str(s):
    """流式拼装完成的工具参数字符串 → dict(口径与 _openai_normalize_message 一致)。"""
    if not s or not s.strip():
        return {}
    try:
        return json.loads(s)
    except Exception:
        fixed, _ = _normalize_tool_args("", s)
        return fixed if isinstance(fixed, dict) else {"_raw": s}

def _openai_stream_sse(resp, on_token, on_think, *, replay_to=None):
    """消费 OpenAI 兼容 SSE 流(v3.3.2 起云端与本地 openai 路径共享,勿再分叉):
    delta.content 走行内 <think> 分流,delta.reasoning_content/reasoning 直入思考
    通道,工具增量按 index 拼装(参数字符串跨 delta 撕裂)。返回 (message, usage)。
    回落守卫:部分服务器无视 stream=true 仍回整个 JSON 体(Content-Type 非
    event-stream)——按非流式口径解析并一次性触发回调,好过静默返回空。"""
    ctype = ""
    try:
        ctype = str(resp.headers.get("Content-Type", "") or "")
    except Exception:
        pass
    if "json" in ctype.lower() and "event-stream" not in ctype.lower():
        d = json.loads(resp.read())
        ch0 = (d.get("choices") or [{}])[0]
        om = _openai_normalize_message(ch0.get("message") or {}, replay_to=replay_to)
        if om["content"] and on_token:
            on_token(om["content"])
        if om.get("thinking") and on_think:
            on_think(om["thinking"])
        return om, (d.get("usage") or {})
    parts, thinks = [], []
    reasoning = []
    splitter = _InlineThinkSplitter()
    tc_acc = {}                               # index -> {"id","name","args"}
    usage = {}
    for raw in resp:
        line = raw.decode("utf-8", "replace").strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            break
        try:
            chunk = json.loads(payload)
        except Exception:
            continue
        if chunk.get("usage"):
            usage.update(chunk["usage"])
        for ch in chunk.get("choices") or []:
            delta = ch.get("delta") or {}
            c = delta.get("content")
            if c:
                b_inc, t_inc = splitter.feed(c)
                if b_inc:
                    if on_token: on_token(b_inc)
                    parts.append(b_inc)
                if t_inc:
                    if on_think: on_think(t_inc)
                    thinks.append(t_inc)
            rc = delta.get("reasoning_content") or delta.get("reasoning")
            if replay_to and isinstance(delta.get("reasoning_content"), str):
                reasoning.append(delta["reasoning_content"])
            if rc:
                if on_think: on_think(rc)
                thinks.append(rc)
            for dtc in delta.get("tool_calls") or []:
                a = tc_acc.setdefault(dtc.get("index", 0),
                                      {"id": None, "name": "", "args": ""})
                if dtc.get("id"):
                    a["id"] = dtc["id"]
                fn = dtc.get("function") or {}
                if fn.get("name"):
                    a["name"] += fn["name"]
                if fn.get("arguments"):
                    a["args"] += fn["arguments"]
    b_fin, t_fin = splitter.finish()
    if b_fin:
        parts.append(b_fin)
    if t_fin:
        thinks.append(t_fin)
    m = {"role": "assistant", "content": "".join(parts)}
    if thinks:
        m["thinking"] = "".join(thinks)
    if tc_acc:
        m["tool_calls"] = [
            {"id": tc_acc[i]["id"], "type": "function",
             "function": {"name": tc_acc[i]["name"],
                          "arguments": _openai_tc_args_from_str(tc_acc[i]["args"])}}
            for i in sorted(tc_acc)]
    return _with_tool_reasoning(m, replay_to, "".join(reasoning)), usage

def _call_openai_local(lb, model, messages, tools, stream, on_token, on_think):
    """v2.1.1 OpenAI 兼容本地引擎调用;返回结构与 call_chat 本地路径一致。
    与云端 _call_cloud 的差异(均为实测口径差异,勿"统一"):
    - api_key 可空:本地服务普遍无鉴权,空 Bearer 头反而会被严格服务判 401;
    - 思考档位(v3.3.2)与云端同走方言阶梯:default 档不带任何思考字段(行内
      <think> 由分流器兜底剥离),显式档位按服务端方言下发;
    - 真流式 SSE:本地模型首 token 秒级,憋到结尾再吐会退化体验;工具增量按
      index 拼装(OpenAI 流式口径,参数字符串跨 delta 撕裂)。
    ollama 专属字段(keep_alive/num_ctx/think 布尔)不适用,本路径一律不下发;
    上下文预算仍按 AGENT_CTX 在 harness 侧裁剪(与引擎无关)。"""
    replay_to = None
    if lb.get("replay_reasoning") is True and appconfig.is_loopback_url(lb["base_url"]):
        replay_to = (lb["base_url"], model)
    req = {"model": model,
           "messages": _cloud_to_openai_messages(messages, replay_to=replay_to),
           "stream": bool(stream)}
    if NUM_PREDICT and NUM_PREDICT > 0:
        req["max_tokens"] = NUM_PREDICT       # -1=不限:省略字段用服务端默认
    if TEMP is not None:
        req["temperature"] = TEMP
    if tools:
        req["tools"] = tools
        req["tool_choice"] = "auto"
    headers = {"Content-Type": "application/json"}
    if lb.get("api_key"):
        headers["Authorization"] = "Bearer " + lb["api_key"]
    _timeout = 900 if not stream else API_TIMEOUT_OPEN
    resp = _think_send(lb["base_url"] + "/chat/completions", req, headers,
                       THINK, lb["base_url"], appconfig.local_open, _timeout)
    if not stream:
        with resp:
            d = json.loads(resp.read())
        ch0 = (d.get("choices") or [{}])[0]
        om = _openai_normalize_message(ch0.get("message") or {}, replay_to=replay_to)
        usage = d.get("usage") or {}
        res = {"model": model,
               "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               "message": om, "done": True,
               "done_reason": ch0.get("finish_reason")
                              or ("tool_calls" if om.get("tool_calls") else "stop"),
               "prompt_eval_count": usage.get("prompt_tokens"),
               "eval_count": usage.get("completion_tokens"),
               "cached_prompt_tokens": ((usage.get("prompt_tokens_details") or {}).get("cached_tokens")
                                        or usage.get("prompt_cache_hit_tokens"))}
        if om["content"] and on_token:
            on_token(om["content"])
        if om.get("thinking") and on_think:
            on_think(om["thinking"])
        return res
    # 流式:SSE 消费与云端共享 _openai_stream_sse(v3.3.2 起单一实现,勿分叉)
    with resp:
        m, usage = _openai_stream_sse(resp, on_token, on_think, replay_to=replay_to)
    return {"model": model, "message": m,
            "prompt_eval_count": usage.get("prompt_tokens"),
            "eval_count": usage.get("completion_tokens"),
            "cached_prompt_tokens": ((usage.get("prompt_tokens_details") or {}).get("cached_tokens")
                                     or usage.get("prompt_cache_hit_tokens"))}

def probe_openai_backend(lb=None, timeout=3):
    """探测 OpenAI 兼容引擎是否就绪(GET /models)。启动自检/报错文案用。"""
    import urllib.request as _ur
    lb = lb or appconfig.backend_openai()
    if not lb:
        return False
    try:
        appconfig.local_open(lb["base_url"] + "/models", timeout=timeout)
        return True
    except Exception:
        return False

def call_chat(model, messages, ctx=None, tools=None, stream=False, on_token=None, on_think=None):
    """调用 ollama /api/chat。stream=True 时逐 token 回调(on_token=回答, on_think=思考),
    返回结构与非流式一致(message.content / tool_calls / prompt_eval_count / eval_count)。
    v1.8.0: 配置了云端 provider 且非 offline 时,走 OpenAI 兼容端点。"""
    ctx = ctx or CTX_BUDGET
    _cloud = appconfig.cloud_provider()
    if _cloud:
        return _call_cloud(_cloud, model, messages, tools, stream, on_token, on_think)
    _lb = appconfig.backend_openai()
    if _lb:
        return _call_openai_local(_lb, model, messages, tools, stream, on_token, on_think)
    # 三态温度:未设置 → options 完全不带 temperature 字段(ollama 用模型 manifest
    # 烤入值/默认);显式设置(含 0)→ 按设置下发。
    _opts = {"num_ctx":ctx,"num_predict":NUM_PREDICT}
    if TEMP is not None:
        _opts["temperature"] = TEMP
    payload = {"model":model,"messages":messages,
               "tools": active_tool_defs() if tools is None else tools,
               "stream":stream, "options":_opts,
               # v2.0.0:keep_alive 是 /api/chat 顶层字段(进 options 会被静默忽略),
               # 防长工具链期间模型被 ollama 5 分钟默认值卸载重载。
               "keep_alive": KEEP_ALIVE}
    # 思考深度五档(v3.3.2):think 必须是 /api/chat 的顶层字段,放进 options 会被
    # ollama 静默丢弃(2026-09-02 运行时复现实锤:options 形态 thinking=1102/
    # content=0,顶层形态 content 正常)。2026-12-09 实测 Ollama 0.35.1 只认顶层
    # 布尔:ctk/options/顶层 reasoning_effort 全部静默忽略,think:"high" 字符串
    # 接受但与 true 不可辨 → low/medium/high 一律折叠为 think:true(如实映射,
    # 不做无效花样),off→false,default→不带字段(ollama 出厂默认:具备 thinking
    # 能力的模型默认开思考)。思考烧光 NUM_PREDICT 且 content 为空的空轮由主循环
    # 空轮防护梯接管(3 提醒/6 硬复位/额度用尽优雅退出)。
    if THINK != "default":
        payload["think"] = THINK != "off"

    def _build_request(p):
        return urllib.request.Request(f"{appconfig.ollama_host()}/api/chat",
            data=json.dumps(p).encode(), headers={"Content-Type":"application/json"})

    req = _build_request(payload)
    try:
        if stream:
            resp = appconfig.local_open(req, timeout=API_TIMEOUT_OPEN)
        else:
            return json.loads(appconfig.local_open(req, timeout=900).read())
    except Exception as e:
        import urllib.error as _ue
        if not (("think" in payload) and isinstance(e, _ue.HTTPError) and e.code == 400):
            raise
        # 非 thinking 模型可能拒收 think 字段:去掉后重试一次(显式开/关都走此兜底)
        payload.pop("think", None)
        req = _build_request(payload)
        if stream:
            resp = appconfig.local_open(req, timeout=API_TIMEOUT_OPEN)
        else:
            return json.loads(appconfig.local_open(req, timeout=900).read())
    if stream:
        parts, thinks, tool_calls = [], [], None
        prompt_ev, eval_ev = None, None
        # resp 已在上方 try/except 中打开(流式只发一次请求;此前的二次 urlopen 会
        # 让同一 prompt 推理两遍并泄漏第一个连接)
        for line in resp:
            line = line.strip()
            if not line: continue
            try: chunk = json.loads(line)
            except Exception: continue
            msg = chunk.get("message", {}) or {}
            c = msg.get("content")
            if c:
                if on_token: on_token(c)
                parts.append(c)
            rc = msg.get("reasoning_content") or msg.get("thinking")
            if rc:
                if on_think: on_think(rc)
                thinks.append(rc)
            if msg.get("tool_calls"):
                tool_calls = msg["tool_calls"]
            if chunk.get("prompt_eval_count") is not None: prompt_ev = chunk["prompt_eval_count"]
            if chunk.get("eval_count") is not None: eval_ev = chunk["eval_count"]
            if chunk.get("done"): break
        content = "".join(parts)
        m = {"role": "assistant", "content": content}
        if thinks:
            # 思考内容随返回结构上交:content 为空时主循环据此如实上报,不静默丢失
            m["thinking"] = "".join(thinks)
        if tool_calls: m["tool_calls"] = tool_calls
        return {"message": m, "prompt_eval_count": prompt_ev, "eval_count": eval_ev}
    return json.loads(appconfig.local_open(req, timeout=900).read())

# ---------------- A档(2026-11-29):上下文-内存账本 ----------------
# 背景:默认 131072 是 32GB UMA 机实测甜点(35B@128K 26 tok/s),但绝大多数本地
# 用户的内存/显存远小于此——实测(本机 Vulkan 核显 UMA,size 差分法):qwen3.5:4b
# @128K footprint≈8.1GB(权重2.7+KV增速39.7KiB/tok);gemma4:e2b 权重 6.2GB
# +KV增速10.1KiB/tok(5:1 SWA 把 KV 钉死,稠密公式估 70KiB/tok 完全失效)。
# 账本按 /api/show 的模型真实 KV 布局估占用:全注意力层给斜率(bytes/token),
# 滑窗层给常数项;预算按运行形态取——CUDA=空闲显存(nvidia-smi),Vulkan/UMA=
# 系统内存(size_vram=0 是后端不报数,不是没 GPU,KV 落共享内存)。
# AUTO 档(AGENT_CTX 未显式设置)推荐安全窗口并回写;显式设置只对账+警告,
# 不接管(用户定案不被静默改写)。校准:qwen 斜率公式 32KiB/tok vs 实测 39.7
# (差=计算缓冲,×1.25 余量覆盖);gemma 斜率 14 vs 10.1(偏保守=推荐偏小,安全向)。

_CTX_LADDER = [8192, 16384, 32768, 65536, 131072, 262144]
# AUTO 地板 8192(2026-11-29 实跑实锤:4K 下出厂 prefill 估算已占 ~97%,L3 在
# 第 0 轮就触发并反复摘要新鲜工具结果,模型从未读到摘录即幻觉——4K 物理不可用);
# AUTO 封顶 131072:账本是安全降档机制,不越默认往上扩(扩窗走显式设置)。
_CTX_LADDER_AUTO = [8192, 16384, 32768, 65536, 131072]
_CTX_EXPLICIT = bool((os.environ.get("AGENT_CTX") or "").strip())
_KV_MARGIN = 1.25          # 计算缓冲+分配器余量(qwen 实测/公式 = 1.24)
_LEDGER_FIXED = 1 << 30    # 引擎/运行时固定开销 1GiB


def _ollama_json(path, payload, timeout=600):
    import urllib.request as _ur
    req = _ur.Request(f"{appconfig.ollama_host()}{path}",
                      data=json.dumps(payload).encode("utf-8"),
                      headers={"Content-Type": "application/json"})
    return json.loads(appconfig.local_open(req, timeout=timeout).read())


def _kv_layout(mi):
    """/api/show model_info → (斜率 bytes/token, SWA 常数 bytes) 或 None。
    三种形态:①gemma4 式逐层 pattern(sliding_window_pattern True=滑窗层 +
    key_length_swa + sliding_window);②qwen35 式逐层 head_count_kv 数组
    (非 0=全注意力层;0 值层的窗口大小未暴露,常数按 0 计——只影响常数项,
    斜率不受影响,偏小=推荐偏小,方向安全);③稠密标量。"""
    arch = mi.get("general.architecture") or ""
    layers = int(mi.get(f"{arch}.block_count") or 0)
    if not arch or not layers:
        return None
    per_kv = 4   # K+V 两份 × fp16 两字节
    klen = mi.get(f"{arch}.attention.key_length")
    hkv = mi.get(f"{arch}.attention.head_count_kv", 0)
    if not klen:
        heads = mi.get(f"{arch}.attention.head_count") or 1
        klen = (mi.get(f"{arch}.embedding_length") or 0) // max(int(heads), 1)
        if not klen:
            return None
    if isinstance(hkv, list):
        return int(per_kv * klen * sum(int(h) for h in hkv)), 0
    heads = int(hkv or 1)
    pattern = mi.get(f"{arch}.attention.sliding_window_pattern")
    if isinstance(pattern, list):
        window = int(mi.get(f"{arch}.attention.sliding_window") or 0)
        klen_swa = mi.get(f"{arch}.attention.key_length_swa") or klen
        n_full = sum(1 for p in pattern if not p)
        n_swa = layers - n_full
        slope = n_full * per_kv * heads * klen
        swa = (n_swa * per_kv * heads * klen_swa * window) if window else 0
        return int(slope), int(swa)
    return int(layers * per_kv * heads * klen), 0


def _kv_est_bytes(mi, ctx):
    lay = _kv_layout(mi)
    if lay is None:
        return None
    slope, swa = lay
    return int(slope * ctx + swa)


def _mem_budget_bytes():
    """(可用预算 bytes, 来源标签) 或 (None, 原因)。CUDA: nvidia-smi 空闲显存;
    其余(Vulkan/UMA/CPU):系统内存可用量。"""
    import shutil as _sh
    _nsmi = _sh.which("nvidia-smi")
    if _nsmi:
        try:
            out = subprocess.run([_nsmi, "--query-gpu=memory.free",
                                  "--format=csv,noheader,nounits"],
                                 capture_output=True, timeout=5, creationflags=NOWIN)
            free_mb = max(int(out.stdout.decode(errors="replace").strip().splitlines()[0]), 0)
            if free_mb > 0:
                return free_mb * 2 ** 20, "VRAM"
        except Exception:
            pass
    try:
        if os.name == "nt":
            import ctypes
            class _MEM(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
            st = _MEM(); st.dwLength = ctypes.sizeof(_MEM)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st))
            return int(st.ullAvailPhys), "RAM(UMA)"
        return int(os.sysconf("SC_AVPHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")), "RAM"
    except Exception as e:
        return None, f"不可测({type(e).__name__})"


def _weights_bytes(model, mi):
    """权重驻留量:优先解析本地 GGUF manifest(文件大小≈驻留,零加载);
    失败 → 微载探测(num_ctx=2048、keep_alive=0 即卸,size−KV_est(2048))。"""
    try:
        mdir = (os.environ.get("OLLAMA_MODELS")
                or appconfig.ollama_env().get("OLLAMA_MODELS")
                or os.path.expanduser("~/.ollama/models"))
        base, _, tag = model.partition(":")
        tag = tag or "latest"
        if "/" in base:
            cand = os.path.join(mdir, "manifests", base, tag)
        else:
            cand = os.path.join(mdir, "manifests", "registry.ollama.ai", "library", base, tag)
        if os.path.exists(cand):
            m = json.load(open(cand, encoding="utf-8"))
            # mediaType 是 application/vnd.ollama.image.model(不是 ...gguf 后缀);
            # config 层(container.image.v1+json)几 KB,排除之。
            total = sum(int(l.get("size", 0)) for l in m.get("layers", [])
                        if "image.model" in str(l.get("mediaType", "")))
            if total > 0:
                return int(total), "manifest"
    except Exception:
        pass
    try:   # 探测兜底:微载读 /api/ps(keep_alive 给 1m 窗口,读完成功卸载)
        _ollama_json("/api/chat", {"model": model,
                                   "messages": [{"role": "user", "content": "hi"}],
                                   "stream": False, "keep_alive": "1m",
                                   "options": {"num_ctx": 2048, "num_predict": 1}})
        for m in _ollama_json("/api/ps", {}).get("models", []):
            if model in (m.get("model"), m.get("name")):
                kv = _kv_est_bytes(mi, 2048) or 0
                w = int(m.get("size", 0)) - kv
                _ollama_json("/api/chat", {"model": model,
                                           "messages": [{"role": "user", "content": "hi"}],
                                           "stream": False, "keep_alive": 0,
                                           "options": {"num_predict": 1}})
                return w, "probe"
    except Exception:
        pass
    return None, "unavailable"


def _ctx_ledger(model):
    """A档账本入口。AUTO 档(AGENT_CTX 未显式设置):推荐安全窗口,改写
    CTX_BUDGET 并回写 os.environ["AGENT_CTX"](并行子代理经 dict(os.environ)
    继承解析值,不再各自重复探测);显式设置:只对账+警告,不接管。任何失败
    静默跳过(保持默认行为,账本绝不把会话搞挂)。子代理沙箱直接跳过。
    v3.3.2(issue:2026-12-08 用户实机报告):云端/OpenAI 兼容引擎下模型名在本地
    ollama 无权重,/api/show 必 404 → 每任务开头一行"[ctx-ledger] 跳过: HTTPError"
    噪声。账本本来就是给本地 ollama KV 定窗的,这两种引擎不适用,直接跳过。"""
    if os.environ.get("AGENT_CHILD_SANDBOX") == "1":
        return
    if appconfig.cloud_provider() or appconfig.backend_openai():
        return
    try:
        mi = _ollama_json("/api/show", {"model": model}).get("model_info", {})
        if not mi or _kv_layout(mi) is None:
            return   # 非标模型/OpenAI 兼容引擎:不评估,零行为变化
        weights, wsrc = _weights_bytes(model, mi)
        budget, bsrc = _mem_budget_bytes()
        if weights is None or budget is None:
            return

        def _need(ctx):
            return weights + int((_kv_est_bytes(mi, ctx) or 0) * _KV_MARGIN) + _LEDGER_FIXED

        rec = _CTX_LADDER_AUTO[0]        # 全不满足 → 地板档兜底+靠警告提示
        for c in _CTX_LADDER_AUTO:       # 升序,取最后一个满足预算的档(地板 8K/封顶 128K)
            if _need(c) <= budget * 0.85:
                rec = c
        cur = CTX_BUDGET
        if _CTX_EXPLICIT:
            if _need(cur) > budget * 0.85:
                print(f"[ctx-ledger] ⚠️ 显式窗口 {cur} 需 ~{_need(cur)/2**30:.1f}GB"
                      f"(权重{weights/2**30:.1f}+KV×{_KV_MARGIN}+1G),{bsrc} 可用 "
                      f"{budget/2**30:.1f}GB —— 有撑死风险,建议 {rec}", flush=True)
            else:
                print(f"[ctx-ledger] 显式窗口 {cur} 对账通过({bsrc} 可用 {budget/2**30:.1f}GB)", flush=True)
            return
        if rec != cur:
            globals()["CTX_BUDGET"] = rec
            os.environ["AGENT_CTX"] = str(rec)
            print(f"[ctx-ledger] AUTO: {model} 权重~{weights/2**30:.1f}GB({wsrc}) "
                  f"{bsrc} 可用 {budget/2**30:.1f}GB → 窗口 {cur}→{rec}", flush=True)
        else:
            print(f"[ctx-ledger] AUTO: {model} 维持 {cur}({bsrc} 可用 {budget/2**30:.1f}GB)", flush=True)
    except Exception as e:
        print(f"[ctx-ledger] 跳过: {type(e).__name__} {str(e)[:80]}", flush=True)

# ---------------- 上下文事前估算 ----------------
def _estimate_tokens(text):
    """粗略估算文本 token 数。
    v2.1.4 校准:中文按 ~2 token/字(Qwen 系实测 1.5~2;宁可高估——高估只是提前
    压缩,低估会放行超限请求→首调 500→错误路径只重试不压缩,续跑大会话直接
    爆死,2026-10-09 实锤),其他按 ~3 字符/token。"""
    try:
        if not text:
            return 0
        cjk = sum(1 for ch in text if '一' <= ch <= '鿿' or '㐀' <= ch <= '䶿')
        other = len(text) - cjk
        return int(cjk * 2 + other / 3) + 1
    except Exception:
        return len(str(text)) // 3

def _message_text_tokens(m):
    total = _estimate_tokens(str(m.get("content", "")))
    if isinstance(m, _LocalToolTurn):
        total += _estimate_tokens(m.reasoning)
    return total


def _estimate_messages_tokens(messages, tools=None):
    """估算消息+工具 schema 的总 token 数。"""
    total = 0
    for m in messages or []:
        total += _message_text_tokens(m)
        total += sum(len(b) for b in (m.get("images") or [])) // 4   # base64 图片按 ~4 字符/token 计入
        for tc in (m.get("tool_calls") or []):
            total += _estimate_tokens(str(tc.get("function", {}).get("name", "")))
            total += _estimate_tokens(str(tc.get("function", {}).get("arguments", "")))
    for t in (tools or []):
        total += _estimate_tokens(str(t.get("function", {}).get("name", "")))
        total += _estimate_tokens(str(t.get("function", {}).get("description", "")))
        total += _estimate_tokens(str(t.get("function", {}).get("parameters", {})))
    return total

def _workdir_files_text(workdir, limit=30):
    """工作目录文件清单快照(压缩重注/空轮复位共用)。失败返回 "(空)"。"""
    try:
        return "\n".join(sorted(os.listdir(workdir))[:limit]) or "(空)"
    except Exception:
        return "(空)"

def _cap_summary_text(text):
    """L2/L3 摘要载荷总量封顶(2026-11-05 Paper B 611 格日志实锤):单条 400 字符
    ×条数无上界,长会话的摘要请求自己就能超过目标窗口被服务端 400 拒绝(实测
    8~13K token)。窗口取 min(CTX_BUDGET, 32768)——CTX_BUDGET 默认 131072 是客户端
    预算,服务端常按 32K 档实配,取小者才有保护意义。截尾保近:最近的决策和
    产物名才有摘要价值,最早的先丢。"""
    win = min(CTX_BUDGET, 32768)
    budget = max(int(win * 0.75), 2048)      # 极小窗口也保留可摘要空间
    est = _estimate_tokens(text)
    if est <= budget:
        return text
    max_chars = max((budget - 64) // 2, 512) # 按最坏比例(CJK 2 token/字)逆推,留标记行余量
    print(f"[压缩载荷封顶: 估算 {est} token 超预算 {budget},截尾保近]", flush=True)
    return "[更早的消息已省略]\n" + text[-max_chars:]

def _summary_text(to_zip):
    """L2/L3 共用的摘要载荷:单条 400 字符 + 总量封顶。"""
    return _cap_summary_text("\n".join(
        f"[{m.get('role')}]: {str(m.get('content',''))[:400]}" for m in to_zip))

# ---------------- B1/B2(2026-11-29):压缩可逆化 + 结构化摘要 ----------------
# 调研收敛结论的落点:①"留一个可重取的指针,内容就可以丢"(Manus)——旧工具输出
# 全文落盘 .mingbird/scratch/,上下文只留 摘录+指针,模型用 read_file 回捞;
# 此前的 L1 是 120 字符盲截断,信息焚毁不可逆。②摘要有损→近期轮次保持原文
# (keep-tail,OpenCode 同思路),摘要改固定五段 checklist(Claude Code 9 段的
# 小模型适配版:防漏桶+Pending 只许摘抄防编造)。

_KEEP_TAIL_TOK_L2 = 1200   # L2 保留的近期原文 token 预算
_KEEP_TAIL_TOK_L3 = 800    # L3 更激进的保留预算
_PTR_MIN = 240             # 工具输出超过此字符数才落盘留指针(短的直接截断即可)
_COMPACT_PROMPT = ("用中文压缩以下 agent 对话,输出固定五段、每段一行、总长≤350字:\n"
                   "目标:<用户原始要求,尽量原话>\n"
                   "已决定:<关键决定与参数>\n"
                   "产物:<已写出的文件与状态>\n"
                   "教训:<报错与修复方式,避免重复犯错>\n"
                   "待办:<未完成事项与下一步>")
_SCRATCH_SEQ = 0


def _tool_call_before(messages, idx):
    """idx 处 tool 消息对应的 (工具名, 参数 dict)(向前找携带该 tool_call_id
    的 assistant)。找不到 → ("tool", {})。"""
    tid = messages[idx].get("tool_call_id") if isinstance(messages[idx], dict) else None
    for j in range(idx - 1, -1, -1):
        for tc in (messages[j].get("tool_calls") or []):
            if tid and tc.get("id") == tid:
                fn = tc.get("function", {}) or {}
                try:
                    args = fn.get("arguments") or {}
                    if isinstance(args, str):
                        args = json.loads(args)
                except Exception:
                    args = {}
                return str(fn.get("name", "")) or "tool", args if isinstance(args, dict) else {}
    return "tool", {}


def _pointerize_tool_output(content, source="tool"):
    """全文落盘 .mingbird/scratch/,返回相对路径;写盘失败返回 None
    (调用方退回原截断行为,压缩不因指针失败而失败)。"""
    global _SCRATCH_SEQ
    try:
        base = _TASK_WORKDIR or os.getcwd()
        d = os.path.join(base, ".mingbird", "scratch")
        os.makedirs(d, exist_ok=True)
        _SCRATCH_SEQ += 1
        safe = "".join(ch if ch.isalnum() else "_" for ch in source)[:24] or "tool"
        p = os.path.join(d, f"out_{_SCRATCH_SEQ:04d}_{safe}.txt")
        with open(p, "w", encoding="utf-8", errors="replace") as f:
            f.write(content)
        return os.path.relpath(p, base)
    except Exception:
        return None


def _tail_by_tokens(messages, budget_tok, min_keep):
    """从尾部按 token 预算保留原文轮次;至少 min_keep 条,至多留到还剩
    head+1 条(to_zip 不为空,否则压缩无意义)。"""
    total = 0
    k = 0
    for m in reversed(messages[1:]):
        total += _message_text_tokens(m)
        k += 1
        if k >= min_keep and total >= budget_tok:
            break
    k = min(k, len(messages) - 2)   # 至少给 to_zip 留 1 条
    # A retained result needs its assistant turn, including any local replay data.
    start = len(messages) - k
    while 2 < start < len(messages) and messages[start].get("role") == "tool":
        start -= 1
    if start < len(messages) - k and isinstance(messages[start], _LocalToolTurn):
        return messages[start:]
    return messages[-k:]


def compact_history(model, messages, level=3, todo_text=None, files_text=None):
    """分层压缩上下文(符合 context-rot 经验:本地模型 ~60% 就开始退化,应分级提前压缩)。

    level 1(轻):  丢弃/精简旧工具输出——把较早 tool 消息的长结果截断为一行标注,
                  保留结构(assistant 的决策/结论),不动 system 和最近轮次。
    level 2(中):  摘要更早的轮次为一段摘要,保留 system + 最近 5 条(比 level3 温和)。
    level 3(重):  全量摘要 + 重建工作集:system + 摘要 + 最近 3 条(原有行为)。

    todo_text: 当前计划(todo)的原文。L2/L3 的摘要由小模型生成且限 150 字,计划清单
    极易在摘要中失真/丢失——这里把 todo.json 里的实时计划原样附在摘要后,压缩不丢进度。
    files_text: 工作目录文件清单(压缩状态重注,P3 backlog)。35b WF-08 取证实锤:压缩
    级联后模型失去"已产出什么"的坐标,围绕已存在的文件反复空转/重建——摘要后附真实
    文件清单,模型才知道哪些产物已在、下一步该写什么。

    保留原则(无论哪级):目标、已做决定、当前产物文件、未完成事项;丢弃:旧日志、
    已被替换的计划、已读过的文件全文。"""
    if len(messages) <= 4: return messages
    head = messages[0]
    if level <= 1:
        # level 1(B1 指针化):旧 tool 长输出全文落盘+指针,短的仍原地截断;
        # 最近 4 条(两轮工具往返)保持原文——刚发生的内容模型可能还要引用。
        _MAX_TOOL = 120   # 上下文内摘录长度
        out = [head]
        for i, m in enumerate(messages[1:], 1):
            if not isinstance(m, _LocalToolTurn):
                m = dict(m)
            is_recent = i >= len(messages) - 4   # 按下标判"最近",dict 拷贝后 identity 必 False
            if m.get("role") == "tool" and not is_recent:   # 旧 tool 结果处理
                c = str(m.get("content", ""))
                if len(c) > _PTR_MIN:
                    tname, targs = _tool_call_before(messages, i)
                    if tname == "read_file" and targs.get("path"):
                        # 源文件仍在工作目录:指针指向原文件的分段重读,不落盘副本
                        # (小模型按"重读全文"行事会再次撑爆窗口,必须给分段/搜索
                        # 两条明确出路——与爬行守卫的话术同一模式)
                        m["content"] = (c[:_MAX_TOOL]
                            + f"\n…[已读取 {targs['path']} 全文(共 {len(c)} 字符),上下文空间有限已收起原文。"
                              f"需要定位细节时:①read_file 带 start_line/end_line 分段重读该文件;"
                              f"②或 run_bash 用 grep/python 一次完成搜索统计。]")
                    else:
                        rel = _pointerize_tool_output(c, tname)
                        if rel:
                            m["content"] = (c[:_MAX_TOOL]
                                            + f"\n…[本工具输出共 {len(c)} 字符,全文已存到 {rel}。"
                                              f"需要细节时先 read_file 该文件;大文件请用 run_bash grep 定位。]")
                        else:
                            m["content"] = c[:_MAX_TOOL] + f"…(已截断,原 {len(c)} 字符)"
                elif len(c) > _MAX_TOOL:
                    m["content"] = c[:_MAX_TOOL] + f"…(已截断,原 {len(c)} 字符)"
            out.append(m)
        print(f"[上下文压缩 L1: 旧工具输出指针化/截断]", flush=True)
        return out
    if level <= 2:
        # level 2:摘要更早的轮次,保留 system + token 预算内的近期原文(B2 keep-tail)
        if len(messages) <= 6: return messages
        tail = _tail_by_tokens(messages, _KEEP_TAIL_TOK_L2, 3)
        to_zip = messages[1:-len(tail)]
        if not to_zip: return messages
        text = _summary_text(to_zip)
        try:
            req = [{"role":"system","content":_COMPACT_PROMPT},
                   {"role":"user","content": text}]
            r = call_chat(model, req, tools=[])   # 不另设 num_ctx:骑主循环同 ctx 的
            # resident runner——ollama 按 (模型,options) 起 runner,ctx 不同=再载一份模型
            summary = r.get("message",{}).get("content","") or "(summary failed)"
            if todo_text:
                summary += "\n\n[当前计划(todo),以此为准继续]\n" + todo_text
            if files_text:
                summary += "\n\n[工作目录已有文件(已完成的产物,不要重复创建)]\n" + files_text
            out = [head, {"role":"user","content":"[先前上下文摘要] " + summary}, *tail]
            print(f"[上下文压缩 L2: {len(messages)} → {len(out)} 条消息]", flush=True)
            _tl_mark_compacted()   # 转录层:缩短由压缩引起
            return out
        except Exception as e:
            # 压缩失败不能静默:调用方无论成败都会消耗压缩阶梯(_compact_lvl 只升不
            # 降),失败必须留痕,否则就是"超上下文但不触发压缩"的无声复发。
            print(f"[上下文压缩 L2 失败,本层跳过: {type(e).__name__} {str(e)[:120]}", flush=True)
            # 2026-11-05:失败也不许"原样返回就当压过"——退回 L1 机械截断,保证
            # 上下文确实下降、可续跑(Paper B 611 格实锤:压完还是原样=长会话无声爆死)。
            print("[上下文压缩 L2 失败,退回 L1 机械截断兜底]", flush=True)
            return compact_history(model, messages, level=1)
    # level 3(最重):全量摘要 + 重建工作集(keep-tail 预算更紧)
    if len(messages) <= 4: return messages
    tail = _tail_by_tokens(messages, _KEEP_TAIL_TOK_L3, 2)
    to_zip = messages[1:-len(tail)]
    if not to_zip: return messages
    text = _summary_text(to_zip)
    try:
        req = [{"role":"system","content":_COMPACT_PROMPT},
               {"role":"user","content": text}]
        r = call_chat(model, req, tools=[])   # 同 L2:不另设 num_ctx,避免第二个 runner
        summary = r.get("message",{}).get("content","") or "(summary failed)"
        if todo_text:
            summary += "\n\n[当前计划(todo),以此为准继续]\n" + todo_text
        if files_text:
            summary += "\n\n[工作目录已有文件(已完成的产物,不要重复创建)]\n" + files_text
        out = [head, {"role":"user","content":"[先前上下文摘要] " + summary}, *tail]
        print(f"[上下文压缩 L3: {len(messages)} → {len(out)} 条消息]", flush=True)
        _tl_mark_compacted()       # 转录层:缩短由压缩引起
        return out
    except Exception as e:
        print(f"[上下文压缩 L3 失败,本层跳过: {type(e).__name__} {str(e)[:120]}", flush=True)
        print("[上下文压缩 L3 失败,退回 L1 机械截断兜底]", flush=True)
        return compact_history(model, messages, level=1)

# ---------------- 会话(JSON + 侧车元数据) ----------------
def load_session(name):
    if not name: return None
    p = os.path.join(SESSIONS_DIR, name + ".json")
    try: return json.load(open(p, encoding="utf-8"))
    except Exception: return None
def sanitize_ckpt(msgs):
    """续跑前清理检查点:末尾若为带 tool_calls 但无 tool 结果的悬空 assistant(崩溃点),
    去掉其 tool_calls(保留正文);末尾空内容/损坏内容(response:unknown{...} 等)的
    assistant 直接删。否则模型面对悬空 tool_call 会输出垃圾。"""
    _GARBAGE = ("response:unknown", "<|endoftext|>", "`$`")
    changed = True
    while changed:
        changed = False
        while msgs and msgs[-1].get("role") == "assistant" and msgs[-1].get("tool_calls"):
            last = msgs[-1]; last.pop("tool_calls", None)
            if not str(last.get("content","") or "").strip():
                msgs.pop()
            changed = True
        while msgs and msgs[-1].get("role") == "assistant" \
                and not str(msgs[-1].get("content","") or "").strip():
            msgs.pop(); changed = True
        while msgs and msgs[-1].get("role") == "assistant" and not msgs[-1].get("tool_calls") \
                and any(g in str(msgs[-1].get("content","") or "") for g in _GARBAGE):
            msgs.pop(); changed = True
    return msgs

def _load_session_meta(name):
    try:
        return json.load(open(os.path.join(SESSIONS_DIR, name + ".meta.json"), encoding="utf-8"))
    except Exception:
        return {}

def _merge_session_meta(name, extra):
    """合并写 meta:保住已有字段(如外部写入的 title/status),不做整体覆盖。"""
    try:
        meta = _load_session_meta(name)
        meta.update(extra)
        _atomic_write_json(os.path.join(SESSIONS_DIR, name + ".meta.json"), meta)
    except Exception:
        pass

# ---------------- v2.1.4 会话完整转录(与模型上下文解耦) ----------------
# 压缩/硬复位此前就地改写 messages 且改写后被存盘——用户取回的历史是被截断/
# 摘要过的残缺版。转录层把"每条消息发生时"原样追加到 <session>.transcript.jsonl,
# 压缩只作用于模型上下文,GUI 历史从转录渲染。
_TL_NEXT = 0          # 已写入转录的 messages 游标
_TL_SESSION = None
_TL_COMPACTED = False # 最近一次缩短由压缩/复位引起(区别于 dedupe 清理)

def _transcript_flush(session, messages):
    """把 messages 的新增段实时追加到会话转录文件。三类游标动作:
    增长→追加新消息;压缩性缩短(带 _TL_COMPACTED 旗标)→补写新摘要(index 1)
    后对齐;无旗标缩短(dedupe 清掉悬空 assistant)→静默对齐(内容已在转录中)。"""
    global _TL_NEXT, _TL_SESSION, _TL_COMPACTED
    if not session or messages is None:
        return
    p = os.path.join(SESSIONS_DIR, session + ".transcript.jsonl")
    try:
        if _TL_SESSION != session:
            _TL_SESSION = session
            # 游标=转录文件实际行数,不能取 len(messages):--append 在 loop 之前
            # 就把新用户消息拼进列表,按"已载入即已写过"起算会把它吞进基线
            # (v3.1.4 实锤:多轮对话每条追问都从转录消失,上下文 33 条 vs 转录
            # 30 条)。派生事实源的游标必须来自事实源自身,不是内存假设;压缩后
            # 续跑(转录比上下文长)也由文件行数游标天然保住完整历史。
            if os.path.exists(p):
                with open(p, encoding="utf-8") as _f:
                    _TL_NEXT = sum(1 for _ in _f)
            else:
                _TL_NEXT = 0
        if len(messages) > _TL_NEXT:
            with open(p, "a", encoding="utf-8") as f:
                for m in messages[_TL_NEXT:]:
                    f.write(json.dumps(m, ensure_ascii=False) + "\n")
            _TL_NEXT = len(messages)
        elif len(messages) < _TL_NEXT:
            if _TL_COMPACTED and len(messages) > 1:
                with open(p, "a", encoding="utf-8") as f:
                    f.write(json.dumps(messages[1], ensure_ascii=False) + "\n")
            _TL_COMPACTED = False
            _TL_NEXT = len(messages)
        else:
            _TL_COMPACTED = False
    except Exception:
        pass

def _tl_mark_compacted():
    """硬复位/压缩外的一次性缩短标记(供转录层区分缩短原因)。"""
    global _TL_COMPACTED
    _TL_COMPACTED = True

def save_session(name, msgs, workdir=None):
    if not name: return
    _transcript_flush(name, msgs)   # 转录先落盘(上下文 json 与转录同点位保存)
    _atomic_write_json(os.path.join(SESSIONS_DIR, name + ".json"), msgs)
    # v2.0.0 todo 会话绑定:存会话时把当前计划快照到会话目录;GUI 续跑该会话
    # 时写回工作目录。旧版 todo.json 按工作目录共享,恢复老对话会串到别的任务
    # 留下的计划(或啥都没有)。会话无计划时顺手删旧快照,防串档。
    try:
        _snap = os.path.join(SESSIONS_DIR, name + ".todo.json")
        _tj = os.path.join(workdir, "todo.json") if workdir else None
        if _tj and os.path.exists(_tj):
            import shutil
            shutil.copyfile(_tj, _snap)
        elif os.path.exists(_snap):
            os.remove(_snap)
    except Exception:
        pass
    try:
        task = next((str(m.get("content","")) for m in msgs if m.get("role")=="user" and not m.get("tool_calls")), "")
        status = "running"
        for m in reversed(msgs):
            c = str(m.get("content",""))
            if "TASK_COMPLETE" in c: status = "done"; break
            if "MAX ITERATIONS" in c: status = "max-iter"; break
            for tc in m.get("tool_calls", []):
                if tc.get("function",{}).get("name") == "finish":
                    status = "done"; break
            if status == "done": break
        meta = _load_session_meta(name)   # 合并写:外部写入的标题等旧字段不丢(v2.0.1)
        _meta_upd = {"updated": time.strftime("%Y-%m-%d %H:%M"), "task": task[:200],
                "status": status, "msgs": len(msgs)}
        # v2.1.3:工作目录随会话保存——GUI 载入历史会话时恢复它(会话绑定工作目录;
        # 新对话仍回默认目录)。旧会话无此字段,载入时保持当时的目录不动。
        if workdir:
            _meta_upd["workdir"] = os.path.abspath(workdir)
        meta.update(_meta_upd)
        _atomic_write_json(os.path.join(SESSIONS_DIR, name + ".meta.json"), meta)
    except Exception:
        pass
    print(f"[session saved: {name}]", flush=True)

# ---------------- 主循环 ----------------
_CLI_USAGE = """Mingbird CLI

用法:
  python ollama_agent.py <model> <taskfile> <workdir> [选项]   一次性任务
  python ollama_agent.py <model> --chat <workdir> [选项]      交互式对话
  python agent_gui.py                                         图形界面(推荐)

选项:
  --chat                   交互式对话模式
  --session <name>         载入/保存到指定会话
  --time-budget <时长>     任务时限,接受 40 / 1.5h / 90m / 半小时
  --new                    忽略工作目录里的断点续跑状态,从头开始
  -h, --help               显示本帮助

示例:
  python ollama_agent.py qwen3.5:4b task.md ./work
  python ollama_agent.py qwen3.5:4b --chat ./work --time-budget 30m"""


def main():
    args = sys.argv[1:]
    # --help / 无参数:打用法退出(此前直接掉进位置参数解包,抛 IndexError 堆栈)
    if not args or "-h" in args or "--help" in args or args[0] == "help":
        print(_CLI_USAGE, flush=True)
        return
    # 守护系统:允许目录白名单(AGENT_ALLOW_DIRS 分号分隔,追加到工作目录之外)
    global _allow_dirs
    _extra = os.environ.get("AGENT_ALLOW_DIRS", "")
    if _extra:
        _allow_dirs = set(os.path.abspath(d.strip()) for d in _extra.split(";") if d.strip())
    if appconfig.backend_openai():
        # v2.1.1 OpenAI 兼容引擎:拉不起别人的服务,只做就绪探测+人话报错
        if not probe_openai_backend():
            _lb = appconfig.backend_openai()
            print(f"⚠️ OpenAI 兼容引擎未就绪: {_lb['base_url']} — "
                  f"请先启动 LM Studio / llama.app / llama-server 后重试。", flush=True)
    elif not ensure_ollama():
        print("⚠️ 未能自动启动 ollama,请手动运行 ollama serve 后重试。", flush=True)
    session = None; interactive = False
    if "--session" in args: session = args[args.index("--session")+1]
    if "--chat" in args: interactive = True
    # 任务时限(Task #73):--time-budget <分钟> ,也接受带单位写法(1.5h / 90m / 半小时)
    _cli_tb = None
    _cli_tb_given = False
    for _k, _a in enumerate(args):
        if _a == "--time-budget" and _k + 1 < len(args):
            _cli_tb, _cli_tb_given = parse_duration_str(args[_k + 1]), True
        elif _a.startswith("--time-budget="):
            _cli_tb, _cli_tb_given = parse_duration_str(_a.split("=", 1)[1]), True
    if _cli_tb_given:
        if _cli_tb is None:
            print("[time-budget] 无法解析 --time-budget 的值,已忽略(示例: 40 / 1.5h / 90m / 半小时)", flush=True)
        else:
            print(f"[time-budget] CLI 时限 {_fmt_hm(_cli_tb)}", flush=True)
    if "--new" in args and len(args)>=3 and os.path.exists(os.path.join(args[2],".agent_state.json")):
        os.remove(os.path.join(args[2],".agent_state.json"))
        _meta = _elapsed_meta_path(args[2])   # 全新任务:累计用时 sidecar 一并清零
        if os.path.exists(_meta):
            os.remove(_meta)

    if interactive:
        model = args[0]; workdir = os.path.abspath(args[args.index("--chat")+1])
        os.chdir(workdir)
        _ctx_ledger(model)   # A档:AUTO 档按内存账本定窗/显式档对账(失败静默)
        msgs = load_session(session) or [{"role":"system","content":system_prompt()}]
        print("[交互模式] 输入 exit 退出。", flush=True)
        while True:
            try: user = input("你> ").strip()
            except EOFError: break
            if user.lower() in ("exit","quit"): break
            msgs.append({"role":"user","content":user})
            msgs = agent_loop(model, msgs, workdir, session,
                              budget_sec=_cli_tb * 60.0 if _cli_tb else None)
    else:
        if len(args) < 3:
            print(_CLI_USAGE, flush=True)
            return
        model, taskfile, workdir = args[0], args[1], args[2]
        taskfile = os.path.abspath(taskfile)
        workdir = os.path.abspath(workdir)
        os.makedirs(workdir, exist_ok=True)
        os.chdir(workdir)
        global _TASK_WORKDIR
        _TASK_WORKDIR = os.path.abspath(workdir)   # v2.1.3:system_prompt/聊天提示动态注入
        # 并行派发的子进程:安装子 agent 安全模型(权限严格小于主 agent,default-deny)
        if os.environ.get("AGENT_CHILD_SANDBOX") == "1":
            install_child_mode(workdir)
        _ctx_ledger(model)   # A档:AUTO 档按内存账本定窗/显式档对账(子代理跳过,失败静默)
        task = read_text(taskfile)
        # 任务指令语言:动态行注入(检测不出=空串,什么都不加);AGENT_LANG=en 时
        # _lang_line 返回空,显式英文契约优先。与工作目录同一模式:不进出厂钉。
        global _TASK_LANG_NOTE
        _TASK_LANG_NOTE = _lang_line("task", task)
        # 任务时限(Task #73):提示词 > CLI > env;解析命中时明说(透明度)
        _tb_min, _tb_src = resolve_time_budget(cli_minutes=_cli_tb, task_text=task)
        if _tb_min:
            print("[time-budget] " + _TB_SRC_LABEL.get(_tb_src, "{v} 分钟").format(v=f"{_tb_min:g}")
                  + f" — {_fmt_hm(_tb_min)}", flush=True)
        _budget_sec = _tb_min * 60.0 if _tb_min else None
        ckpt = os.path.join(workdir, ".agent_state.json")
        append_text = task if "--append" in sys.argv else None
        if "--new" in sys.argv:
            msgs = [{"role":"system","content":system_prompt()},{"role":"user","content":task}]
        elif append_text:
            # 对话延续:优先已保存会话,其次检查点,都没有则新建;新消息必须追加
            msgs = load_session(session)
            if not msgs and os.path.exists(ckpt):
                try:
                    msgs = sanitize_ckpt(json.load(open(ckpt, encoding="utf-8")))
                except Exception:
                    os.replace(ckpt, ckpt + ".corrupt")   # 留证并回退全新会话
                    msgs = []
            if msgs:
                print(f"[RESUMED: {len(msgs)} msgs + 追加新消息]", flush=True)
                msgs.append({"role":"user","content":append_text})
            else:
                msgs = [{"role":"system","content":system_prompt()},{"role":"user","content":append_text}]
        elif os.path.exists(ckpt):
            try:
                msgs = sanitize_ckpt(json.load(open(ckpt, encoding="utf-8")))
            except Exception:
                os.replace(ckpt, ckpt + ".corrupt")
                msgs = []
            print(f"[RESUMED checkpoint: {len(msgs)} msgs]", flush=True)
        elif session and load_session(session):
            msgs = load_session(session)
            print(f"[RESUMED session: {session} ({len(msgs)} msgs)]", flush=True)
            msgs.append({"role":"user","content":"继续之前的对话,完成或回答当前需求。"})
        else:
            msgs = [{"role":"system","content":system_prompt()},{"role":"user","content":task}]
        if msgs and len(msgs) == 2 and msgs[0].get("role") == "system" and msgs[1].get("role") == "user":
            # 全新任务(非续跑):清掉上一任务遗留的 todo.json,否则 GUI 计划面板
            # 一直显示旧任务的清单,直到模型恰好重建计划为止。
            try:
                if os.path.exists(todo_file(workdir)): os.remove(todo_file(workdir))
            except Exception:
                pass
        agent_loop(model, msgs, workdir, session, budget_sec=_budget_sec)

_FAIL_MARKERS = ("[edit failed", "[tool error", "[not found", "[web_search error",
                 "[web_fetch error", "[mcp_call error", "not found in", "error:",
                 "cannot find the path", "no such file", "is not recognized",
                 "command not found", "not recognized as", "access is denied",
                 "did not match", "fatal:", "unknown option",
                 # 安全环拒绝也是"动作未发生"→计入失败阶梯(2026-09-22 minicpm 试点实锤:
                 # 越界路径拒绝此前不计入,升级阶梯永不触发,模型换着路径无限重试)
                 "[安全门拦截", "[安全垫", "[安全门:", "[子agent安全门拦截", "[覆盖防护")
_TASK_HINTS = ("写","建","改","创建","修改","删","删除","运行","执行","实现","编写","重构","修复",
               "生成","统计","翻译","总结","对比","测试","调试","安装","下载","部署","搭建","配置",
               "启动","停止","整理","转换","爬取","优化","检查","分析","设计","代码","程序","脚本","帮我做",
               # English imperative/task verbs (benchmark + international users)
               "write ", "create ", "build ", "implement", "fix ", "debug", "analyze", "analyse",
               "clean ", "optimize", "optimise", "refactor", "generate", "design ", "audit ",
               "review ", "compute", "convert", "export", "import ", "plot ", "profile ",
               "implement ", "produce ", "research ", "search for", "find all", "list all",
               "step 1", "required steps", "plan at least", "todo(action")
_QA_HINTS = ("什么","怎么","为什么","如何","解释","说明","介绍","区别","原理","能否","可以吗","能不能",
             "吗","呢","?","？","你好","hi","hello","在吗","谢谢","再见","早安","晚安","你是谁",
             # English question patterns
             "what is ", "what are ", "how do i", "how does ", "why is ", "why does ",
             "can you explain", "tell me about", "who is ", "when was ")
_MUTATE = ("create_file","edit_file","append_file","delete_file","run_bash",
           "generate_image","generate_video","text_to_speech","call_ai_service")
# 无证据短句的兜底走向:qa=软任务模式(出厂默认,见 _is_soft_intent),task=纯任务模式
# (实验对照臂:实测 4B 对闲聊 33 轮/270 秒加戏,故不作默认)。AGENT_INTENT_SHORT 可翻,
# 两臂走同一份代码。
_INTENT_FALLBACK_QA = os.environ.get("AGENT_INTENT_SHORT", "qa").strip().lower() != "task"
# issue #8(2026-12-07 实锤):"调用工具,做一个鹅鹕骑自行车的svg"——无任务词、≤40 字,
# 落进"短消息→问答"兜底,换聊天提示 + 只发只读工具,模型如实答"没有文件写入的工具"
# (与后端无关,本地引擎同样中招)。两条补充规则,只收窄兜底那一格:
# ① 点名要工具=任务(用户原话里最强的动手信号);"如何使用工具"这类真问句除外;
# ② 产出动词 + 产物名词=任务("做一个svg/做个logo");"做个自我介绍/说个笑话"
#    没有产物名词,照旧问答。_INTERROG=真疑问词,命中则维持原问答判定;
#    "吗/能否/能不能"是请求的客气形式,不算疑问。
_TOOL_REQUEST = ("调用工具", "使用工具", "用工具", "调用一下工具", "使用一下工具", "调用你的工具",
                 "use tools", "use tool", "use your tools", "using tools", "using your tools",
                 "call tools", "call the tool", "call a tool")
_MAKE_VERBS = ("做", "画", "绘制", "制作", "生成", "设计", "编写", "开发", "创建",
               "build", "make", "create", "draw", "design", "generate", "implement", "develop")
_ARTIFACT_NOUNS = ("svg", "png", "jpg", "jpeg", "gif", "webp", "html", "css", "js", "py", "json", "csv",
                  "xml", "sql", "yaml", "yml", "md", "txt", "pdf", "docx", "doc", "xlsx", "pptx",
                  "zip", "mp3", "wav", "mp4", "webm", "logo", "app", "bot", "ppt", "excel",
                  "文件", "网页", "网站", "页面", "海报", "图标", "表情包", "图片", "照片", "插图", "插画",
                  "表格", "文档", "幻灯片", "图表", "程序", "脚本", "应用", "小程序", "游戏", "软件",
                  "按钮", "动画", "视频", "音频", "配音", "语音", "名片", "简历", "贺卡", "模板", "报表", "计算器",
                  "时钟", "爬虫", "插件", "机器人", "思维导图", "流程图", "架构图", "示意图")
_INTERROG = ("什么", "为什么", "为何", "如何", "怎么", "怎样", "区别", "原理", "谁", "哪", "多少", "几",
             "what is ", "what are ", "how do i", "how does ", "how to ", "why is ", "why does ",
             "who is ", "when was ", "where ")

def _noun_hit(low):
    """产物名词命中。ASCII 词按"两侧不是字母/数字"判邻接——通用 _hint_hit 的 \\b 在
    这里失效(Python 的 \\w 含 CJK,"的svg"之间没有词边界,issue #8 原句正是这个形态)。"""
    for n in _ARTIFACT_NOUNS:
        if n.isascii():
            if re.search(r"(?<![a-z0-9])" + re.escape(n) + r"(?![a-z0-9])", low):
                return True
        elif n in low:
            return True
    return False

def _make_hit(low):
    """产出动词与产物名词同时出现("做一个svg")。"""
    return (any(_hint_hit(h, low) for h in _MAKE_VERBS) and _noun_hit(low))

def _hint_hit(hint, low):
    """提示词命中:中文/含非 ASCII 用子串;纯 ASCII 用词边界(防 "hi" 命中 "this"、
    "fix" 命中 "prefix" 这类子串误伤)。大小写由调用方统一 lower。"""
    if not hint.isascii():
        return hint in low
    return re.search(r"\b" + re.escape(hint.strip()) + r"\b", low) is not None

_DISPATCH_NOTE_MARK = "[parallel-dispatch]"
"""并行派发回执消息的标记前缀(harness 注入消息识别用,定义见 _maybe_parallel_dispatch)。"""

_HARNESS_NOTE_PREFIXES = ("⚠️", "Continue:", "[已拦截", "回答已经足够", "⏱", "提示:", "继续之前的对话", _DISPATCH_NOTE_MARK)
"""harness 注入的用户消息统一前缀:问答判定/类别路由/原文回注都跳过它们,
只认真实用户输入。不变式:任何新注入的 user 消息必须以表内前缀开头——
v3.1.4 实锤:⏱ 预算提示/「提示:」教学/失败重定向提示曾漏带前缀,交付自查
改取"最近一条真实输入"后它们立刻被误当任务原文回注。"""

def _has_task_progress(messages):
    """本会话此前是否已经产生过"实际工作"(产出型工具调用)。
    用途:进行中任务里一条短且无关键词的后续指令(如"你还有别的工具可以读这类文件
    你找找")不应把整段续跑误判成问答——那会换上聊天提示、
    卸掉 todo 工具、开始拦截写文件/跑命令,任务直接退化。
    只认产出型工具(_MUTATE)与 MCP 产出型工具;read_file/list_dir/web_search
    在问答里也可能出现,不算工作证据。"""
    for m in messages:
        if m.get("role") != "assistant":
            continue
        for tc in (m.get("tool_calls") or []):
            n = str(((tc or {}).get("function") or {}).get("name", ""))
            if n in _MUTATE or is_mcp_tool(n):
                return True
    return False

def _intent_reason(text):
    """单条用户文本的意图依据:"task"=有任务证据,"qa"=有问句/寒暄证据,
    "fallback"=两边都没证据(短句兜底那一格)。只看文本本身,不管会话进度。"""
    low = text.lower()
    # 任务词命中 → 任务(优先,避免把"帮我写代码"当问答)
    if any(_hint_hit(h, low) for h in _TASK_HINTS):
        return "task"
    # 点名要工具 / 产出动词+产物名词 → 任务(真疑问词在身则不认,维持原判定)
    _interrog = any(_hint_hit(h, low) for h in _INTERROG)
    if not _interrog and (any(_hint_hit(h, low) for h in _TOOL_REQUEST)
                          or _make_hit(low)):
        return "task"
    # 问句/寒暄命中 → 问答
    if any(_hint_hit(h, low) for h in _QA_HINTS):
        return "qa"
    # 短消息(≤40字)无动作词 → 无证据;更长的按任务
    return "fallback" if len(text) <= 40 else "task"

def _last_user_text(messages):
    """最近一条真实用户输入(harness 注入/摘要/压缩消息跳过);没有则 None。"""
    for m in reversed(messages):
        if m.get("role") == "user":
            text = str(m.get("content","") or "").strip()
            if not text:
                continue
            if (any(text.startswith(p) for p in _HARNESS_NOTE_PREFIXES)
                    or "[先前上下文摘要]" in text or "上下文已压缩" in text):
                continue
            return text
    return None

def _is_qa(messages, has_progress=False):
    """判断最近一条用户消息是"问答"(问句/寒暄)还是"任务"(要动手干活)。
    问答 → 回答一次即收尾,拦写文件/跑命令;任务 → 正常用工具,绝不强制收尾。
    跳过 harness 注入的消息,只认真正的用户输入。大小写不敏感(英文任务常以大写开头)。
    has_progress: 会话里已经出现过产出型工具调用。此时"短且无关键词"的后续指令
    按任务延续处理(默认兜底规则"≤40 字 → 问答"会把进行中任务的追加指令误判成寒暄)。
    v3.3.3:无证据短句("fallback")在 agent_loop 里走软任务模式(见 _is_soft_intent),
    本函数对它仍返回历史口径的 True,供只问"是不是问答"的调用方与存量钉使用。"""
    text = _last_user_text(messages)
    if text is None:
        return False
    if _intent_reason(text) == "qa":
        return True
    if _intent_reason(text) == "fallback":
        return (not has_progress) and _INTENT_FALLBACK_QA
    return False

def _is_soft_intent(messages, has_progress=False):
    """软任务模式(v3.3.3,issue #8 一类问题的结构性修法):
    用户这句话两边证据都没有——既不是问句/寒暄,也没有任务词/产物/"调用工具"。
    历史行为=当问答处理:换聊天提示、卸掉全部产出工具,判错了(实际是任务)模型当轮
    无法自救,只能答"没有写入工具"。实测又不能简单翻成任务:4B 在任务模式下对闲聊
    每轮文字回答后被 "Continue" 推着换个说法再答,33 轮/270 秒才被重复检测拦下。
    所以这类句子走中间道:任务提示 + 全套工具(模型自己决定要不要动手),但本轮
    纯文字回答且还没调过工具 = 已答完,直接收尾不推 Continue。
    有正面问答证据的("你好"/"这是什么")不在此列,照旧问答模式。"""
    text = _last_user_text(messages)
    return (_child_sandbox is None and text is not None and not has_progress
            and _intent_reason(text) == "fallback" and _INTENT_FALLBACK_QA)

def _task_routing_text(messages):
    """类别路由用的任务文本 = 最近一条"真实用户输入"(跳过 harness 注入消息)。
    并行派发回执带 _DISPATCH_NOTE_MARK 前缀,在这里被跳过 —— 否则派发完成后
    主任务会按回执文本重新路由工具面,偏离原始任务的类别需求。"""
    return next((str(m.get("content","")) for m in reversed(messages)
                 if m.get("role") == "user" and not str(m.get("content","")).startswith(
                     _HARNESS_NOTE_PREFIXES)), "")


def _task_original_text(messages, max_chars=2000):
    """任务原文 = 本次交付所响应的那条指令 = 最近一条"真实用户输入"(跳过
    harness 注入/摘要/压缩标记)。交付自查门禁在 finish 放行前回注它,让模型
    对照自查。v3.1.4 改定:此前取第一条,多轮对话里会把"你好"这类开场当题面
    回注,真正要交付的指令反而被丢掉——单任务场景首条=末条不受影响;多轮场景
    本次 finish 响应的恰恰是最后一条。超过 max_chars 取首尾各一半加中略标记:
    格式要求句几乎总在题面首尾,全量回注对超长任务是数千 token 的一次性开销。"""
    for m in reversed(messages):
        if m.get("role") == "user":
            text = str(m.get("content","") or "").strip()
            if not text:
                continue
            if (text.startswith(_HARNESS_NOTE_PREFIXES)
                    or "[先前上下文摘要]" in text or "上下文已压缩" in text):
                continue
            if len(text) <= max_chars:
                return text
            half = max_chars // 2
            return text[:half] + "\n...(中略)...\n" + text[-half:]
    return ""


def _dedupe_trailing_assistant(messages):
    """修复对话结构:删除末尾连续的空 assistant 消息(保留最后一条)。
    连续 assistant(无 tool_calls)会让 ollama 报 400 'Cannot have 2 or more
    assistant messages at the end of the list'。空内容 + 无 tool_calls 的
    assistant 是无效的(模型没输出也没调工具),应被合并掉。"""
    if not messages:
        return messages
    # 只在末尾处理连续 assistant:合并空的无调用 assistant,保留最后一条有内容的
    while len(messages) >= 2 and messages[-1].get("role") == "assistant" and \
          messages[-2].get("role") == "assistant":
        # 若末条为空且无 tool_calls,丢弃它;否则保留末条丢弃前一条空的
        last = messages[-1]; prev = messages[-2]
        last_empty = not (last.get("content") or "").strip() and not last.get("tool_calls")
        prev_empty = not (prev.get("content") or "").strip() and not prev.get("tool_calls")
        if last_empty:
            messages.pop()
        elif prev_empty:
            messages.pop(-2)
        else:
            # 两条都有内容/调用:合并内容到后一条,删前一条
            merged = dict(prev)
            merged["content"] = (prev.get("content") or "") + "\n" + (last.get("content") or "")
            merged["tool_calls"] = last.get("tool_calls") or prev.get("tool_calls")
            messages[-2:] = [merged]
    return messages

_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>|</?think>", re.IGNORECASE | re.DOTALL)

def _semantically_empty(text):
    """content 去掉 think 标签块后无实质正文 = 语义空轮。
    fp-0902 验证批实证(2026-09-02 WF-08 4b):think:false 下残余思考训练让模型把
    字面 `<think>\\n\\n</think>` 当 content 输出,content.strip() 判非空 → 空轮硬复位
    永不触发,模型以满额 NUM_PREDICT/轮烧思考直到重复探测器强制收尾(0.571)。
    未闭合形态(WF-08/4b 2026-09-13 二次实证):生成在 think 中途被长度截断,
    `</think>` 没来得及输出,旧正则剥不掉 → 该轮判"有正文"把空轮计数器清零,
    空轮与残骸轮交替出现,计数器永远到不了 3,全部空轮救护失效。判定:整段以
    <think> 开头且全文无闭合标签 = 截断残骸,计空轮;正文在前、think 在后者
    含实质内容,不算空。"""
    t = text or ""
    _s = t.lstrip()
    if _s.lower().startswith("<think>") and not re.search(r"</think>", _s, re.IGNORECASE):
        return True
    return not _THINK_BLOCK_RE.sub("", t).strip()

def _similar(a, b, thresh=0.75):
    """判断两段文本是否高度相似(用于重复输出死循环检测)。"""
    a = "".join(a.split()); b = "".join(b.split())
    if not a or not b:
        return False
    try:
        from difflib import SequenceMatcher
        return SequenceMatcher(None, a[:200], b[:200]).ratio() > thresh
    except Exception:
        return a == b

def _pytest_hint(output):
    """从 pytest 失败输出里提取精确调试信息(失败文件/行号/错误/断言),注入给模型帮它自修。
    治小模型"修自己 bug"弱的问题。"""
    lines = output.splitlines()
    hint = []
    for i, ln in enumerate(lines):
        if ln.startswith("FAILED "):
            hint.append(ln[7:].strip()[:120])
            break
    for ln in lines:
        m = re.search(r'File "([^"]+)", line (\d+)', ln)
        if m:
            hint.append(f"位于 {os.path.basename(m.group(1))}:{m.group(2)}")
            break
    for ln in lines:
        if ln.startswith("E "):
            hint.append(ln[2:].strip()[:160])
            break
    if hint:
        return " | ".join(hint)
    return (lines[-1] if lines else "").strip()[:120]

# ---------------- v2.1.2 测试守护(issue #4:无 pytest 环境误判+空转) ----------------
_TEST_ENV_ERR_MARKS = (
    "no module named pytest",      # python 在、pytest 不在(stderr)
    "is not recognized as",        # Windows cmd:python 不在(exit 9009)
    "command not found",           # posix sh:python 不在(exit 127)
)

def _test_env_broken(pr, out):
    """判定测试运行失败是"环境缺件"还是"测试真没过"。缺件=不可验证,不是失败;
    pr=None(超时)不算缺件(可能是死循环测试,按失败口径处理)。"""
    if pr is None:
        return False
    if pr.returncode in (127, 9009):
        return True
    low = (out or "").lower()
    return any(m in low for m in _TEST_ENV_ERR_MARKS)

def _run_test_guard(workdir):
    """finish 门测试守护的执行体。返回 (verdict, hint):
    verdict ∈ "pass" / "fail" / "skip"(环境不可验证,不拦)。
    三段降级:python -m pytest → 输出表明缺 pytest/缺 python 时回退
    python -m unittest(标准库;pytest 风格文件 discover 收 0 用例=exit 0 放行)
    → 连 python 都不可用则 skip。判定读 stdout+stderr 合流(issue #4:
    "No module named pytest" 走 stderr,旧版只读 stdout 导致精确失败恒空)。"""
    def _run(cmd):
        return subprocess.run(cmd, shell=True, capture_output=True, cwd=workdir,
                              timeout=300, encoding="utf-8", errors="replace",
                              creationflags=NOWIN)
    def _out(pr):
        return ((pr.stdout or "") + "\n" + (pr.stderr or "")) if pr is not None else ""
    try:
        pr = _run("python -m pytest -q")
    except subprocess.TimeoutExpired:
        return "fail", "pytest 超时(>300s,可能有死循环或等待输入的测试)"
    out = _out(pr)
    if _test_env_broken(pr, out):
        try:
            pr = _run('python -m unittest discover -p "test_*.py"')
        except subprocess.TimeoutExpired:
            return "fail", "unittest 超时(>300s)"
        out = _out(pr)
        if _test_env_broken(pr, out):
            return "skip", ""            # python 本身不可用:不可验证,不拦
        if pr.returncode == 0:
            return "pass", ""
        return "fail", _pytest_hint(out)
    if pr.returncode == 0:
        return "pass", ""
    return "fail", _pytest_hint(out)

def _is_tool_error(res):
    r = res[:200].lower()
    return any(m in r for m in _FAIL_MARKERS)

# 格式泄漏谱系第三形态(2026-09-05 GAIA e2b L1-05 实锤):普通引号函数式纯文本
# finish(summary="0")——前两形态(JSON / 占位符引号)都不接,三连重复撞强收尾,
# 交付文件从未落盘。按"整段输出是一个函数调用表达式"的结构特征统一识别,
# 不按引号形态逐个枚举;单引号/占位符/未来变体自动全覆盖。
# 防误伤三闸:①全串必须整体是 name(args)(任何散文包裹即拒绝);
# ②value 仅接受引号字符串/数字/布尔/null(嵌套结构拒绝);③name 必须已知
# (内置全集或 MCP 扁平名 "server.tool")。解析失败一律返回 None 走纯文本路径。
_KNOWN_TOOL_NAMES = frozenset(
    t["function"]["name"] for t in list(CORE_TOOLS) + list(ADVANCED_TOOLS))
_FUNC_CALL_RE = re.compile(r'^([a-zA-Z_][a-zA-Z0-9_.]*)\s*\((.*)\)$', re.S)
_FUNC_ARG_RE = re.compile(
    r'([a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*'
    r'(<\|"\|>.*?<\|"\|>|"[^"]*"|\'[^\']*\'|-?\d+(?:\.\d+)?|true|false|null)', re.S)

def _parse_func_call_expr(c):
    """整段文本就是一个工具调用表达式时解析为调用,否则 None(见上方三闸注释)。"""
    m = _FUNC_CALL_RE.match(c)
    if not m:
        return None
    name, argstr = m.group(1), m.group(2).strip()
    if name not in _KNOWN_TOOL_NAMES and "." not in name:
        return None
    args, pos = {}, 0
    if argstr:
        for am in _FUNC_ARG_RE.finditer(argstr):
            if am.start() != pos:
                return None          # 未覆盖碎片(嵌套/散文/杂讯) → 拒绝
            k, v = am.group(1), am.group(2)
            if v.startswith('<|"|>'):
                v = v[5:-5]
            elif v[:1] in ('"', "'"):
                v = v[1:-1]
            elif v in ("true", "false"):
                v = (v == "true")
            elif v == "null":
                v = None
            else:
                try:
                    v = int(v)
                except ValueError:
                    v = float(v)
            args[k] = v
            pos = am.end()
            while pos < len(argstr) and argstr[pos] in ', \t\r\n':
                pos += 1
        if pos != len(argstr):
            return None
    return [(name, args)]

def _parse_xml_function_calls(c):
    """v3.4.1:解析 Qwen3/3.5/3.6/3-Coder 与 llama-server 偶发泄漏的 XML 函数标签:
    <function=name><parameter=key>value</parameter></function>（可嵌套于 <tool_call>）。
    只接受已知内置工具或带点号的 MCP 工具名,防止误伤普通 HTML/XML 正文。"""
    if "<function=" not in c:
        return []
    calls = []
    for fm in re.finditer(r"<function=([a-zA-Z_][a-zA-Z0-9_.]*)>(.*?)</function>", c, re.S):
        fname = fm.group(1).strip()
        if fname not in _KNOWN_TOOL_NAMES and "." not in fname:
            continue
        body = fm.group(2)
        args = {}
        for pm in re.finditer(r"<parameter=([a-zA-Z_][a-zA-Z0-9_]*)>(.*?)</parameter>", body, re.S):
            k = pm.group(1).strip()
            v = pm.group(2)
            # 去掉首尾各一个由格式化引入的换行(保留内部缩进与多行代码)
            if v.startswith("\n"):
                v = v[1:]
            if v.endswith("\n"):
                v = v[:-1]
            args[k] = v
        calls.append((fname, args))
    return calls


def _extract_json_calls_from_block(block):
    """把单个 JSON 文本块(允许轻微语法修复)解析为 [(name, args), ...]。"""
    b = (block or "").strip()
    if not b:
        return []
    data = None
    if b.startswith(("{", "[")):
        try:
            data = json.loads(b)
        except Exception:
            if b.startswith("{"):
                fixed, _ = _normalize_tool_args("", b)
                if isinstance(fixed, dict):
                    data = fixed
    if data is None:
        return []
    items = data if isinstance(data, list) else [data]
    if not isinstance(items, list):
        return []
    calls = []
    for it in items:
        if not isinstance(it, dict):
            continue
        if "name" in it and ("arguments" in it or "parameters" in it):
            raw_a = it.get("arguments") if "arguments" in it else it.get("parameters")
            if isinstance(raw_a, str):
                fixed, _ = _normalize_tool_args(str(it["name"]), raw_a)
                raw_a = fixed if isinstance(fixed, dict) else {}
            calls.append((it["name"], raw_a if isinstance(raw_a, dict) else {}))
        elif len(it) == 1:
            name = next(iter(it)); v = it[name]
            if isinstance(v, dict):
                calls.append((name, v))
    return calls


def try_parse_tool_calls(content):
    """小模型常把工具调用写成文本 JSON 而非 tool_call(格式泄漏)。尝试解析成工具调用。
    支持: {"todo": {...}} / {"name":"todo","arguments":{...}} / [{"todo":{...}},...]
          多块 <tool_call>...</tool_call> (v3.4.1:提取全部块,不再丢失 2..N);
          XML 函数式 <function=name><parameter=k>v</parameter></function> (v3.4.1);
          占位符引号函数式: finish(summary:<|"|>...<|"|>);
          整段函数调用表达式: finish(summary="0");
          围栏/标签壳 ```json / <tool_call> 内含轻微坏 JSON 的自动修复。
    返回 [(name, args), ...] 或 None。"""
    c = (content or "").strip()
    if not c:
        return None
    # 1. 多块 <tool_call>...</tool_call>(同时兼容内部 JSON 与 XML <function=...>)
    if "<tool_call>" in c:
        tc_blocks = re.findall(r"<tool_call>\s*(.*?)\s*</tool_call>", c, re.S)
        if tc_blocks:
            multi = []
            for blk in tc_blocks:
                xml_c = _parse_xml_function_calls(blk)
                if xml_c:
                    multi.extend(xml_c)
                else:
                    multi.extend(_extract_json_calls_from_block(blk))
            if multi:
                return multi
    # 2. 裸 XML <function=name><parameter=k>v</parameter></function>
    xml_direct = _parse_xml_function_calls(c)
    if xml_direct:
        return xml_direct
    # 3. 围栏壳 ```json / ```tool
    if not c.startswith(("{", "[")) and "```" in c:
        _f = re.search(r"```(?:json|tool)?\s*(.*?)\s*```", c, re.S)
        if _f:
            c = _f.group(1).strip()
    # 4. JSON 对象或数组(含轻微坏 JSON 修复)
    jcalls = _extract_json_calls_from_block(c)
    if jcalls:
        return jcalls
    # 5. 占位符引号函数式(单参数;括号形态兼容圆括号与花括号)
    calls = []
    for m in re.finditer(
            r"\b([a-zA-Z_][a-zA-Z0-9_.]*)[\({]\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*:"
            r"\s*<\|\"\|>(.*?)<\|\"\|>\s*[\)}]", c, re.S):
        calls.append((m.group(1), {m.group(2): m.group(3).strip()}))
    if calls:
        return calls
    return _parse_func_call_expr(c)

_ARTIFACT_EXTS = (".md", ".txt", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".csv", ".py", ".json", ".docx",
                  ".xlsx", ".pdf", ".html", ".yaml", ".yml", ".svg", ".tex", ".tsv", ".log",
                  ".mp3", ".wav", ".ogg", ".flac", ".m4a", ".mp4", ".webm", ".mov")
_FILE_TOKEN = re.compile(r"[A-Za-z0-9_\-一-鿿][A-Za-z0-9_\-一-鿿]*\.[A-Za-z0-9]{2,5}")

def _model_params_b(model):
    """从模型名解析参数量(单位:B): gemma4:e2b→2.0 / qwen3.5:4b→4.0 / ornith-1.5:35b→35.0。
    解析失败返回 None(调用方按大模型处理)。"""
    m = re.search(r"(\d+(?:\.\d+)?)b\b", str(model).lower())
    return float(m.group(1)) if m else None

def _missing_files_in_text(text, workdir):
    """从文本中提取产物文件名,返回工作目录中不存在的。
    判定存在:按声称路径(相对 workdir)查 → 按文件名递归搜 → 现有文件名是 token
    后缀也算(兼容中文动词前缀粘连,如"生成了温度分布图.png")。"""
    toks = set()
    for m in _FILE_TOKEN.finditer(text or ""):
        tok = m.group(0).strip()
        if tok.lower().endswith(_ARTIFACT_EXTS):
            toks.add(tok)
    if not toks:
        return []
    all_bn = [os.path.basename(f).lower()
              for f in glob.glob(os.path.join(workdir, "**", "*"), recursive=True)
              if os.path.isfile(f)]
    missing = []
    for tok in sorted(toks):
        rel = tok.replace("\\", "/").lstrip("./")
        if os.path.isfile(os.path.join(workdir, rel)):
            continue
        base = os.path.basename(rel).lower()
        if base in all_bn or any(base.endswith(bn) for bn in all_bn):
            continue
        missing.append(tok)
    return missing


def _claimed_missing_files(summary, workdir):
    """finish 产物核对:summary 声称的文件逐一对照 workdir,返回不存在的。"""
    return _missing_files_in_text(summary, workdir)


def _ws_note(workdir):
    """v2.0.3(issue #3 Critical-1):小模型把"工作区"猜成用户主目录或不存在的
    /workspace,产物写错地方后 finish 门只说"文件缺失"、不说工作区在哪——模型
    无处可问,三档模型全部原地打转。拒绝词必须直接给出真实绝对路径。"""
    return (f"你的工作目录(绝对路径)是 {os.path.abspath(workdir)};"
            f"所有产物必须写在这个目录内,优先用相对路径(如 create_file(path=\"options.md\"))。")


def _disabled_tool_message(name, workdir=None):
    """反循环禁用话术(工具回执/三连强提示/硬复位尾句共用,防止三处各自漂移)。

    话术纪律(两轮实测校准):
    - 不推荐 enable_tools 解锁:小模型会解锁后原样重发同一条被拒命令,把一条
      死胡同变成"解锁→再撞墙"的无限循环。解锁通道仍在(enable_tools),
      但只在模型自己想起时才走,且次数有上限(见 enable_advanced_tools)。
    - create_file 对文档类产物是并列的一号出路(绝大多数交付物本来就是文档);
      必须由代码算出的产物(数值/测试结果/图表数据)仍必须换代码重跑——
      不回到"一律建议手写"的旧话术,那会教模型伪造计算结果。
    - 附进度快照(计划+已有文件):小模型靠它重建方向。
    """
    snap = ""
    if workdir:
        try:
            snap = ("\n当前进度快照:\n计划:\n" + load_todo_str(workdir)
                    + "\n工作目录已有文件:\n" + _workdir_files_text(workdir))
        except Exception:
            snap = ""
    if name in ("run_bash", "run_python"):
        # 出路必须落在消息前 120 字符内:上下文压缩 L1 会把旧 tool 消息截到
        # _MAX_TOOL=120,快照若在前会把两条出路整体截掉(实测:模型只看到
        # "二选一:"后面全没了,原地重发撞帽)。快照保留,挪到末尾。
        return (f"[tool {name} 已被禁用(同一段代码/命令连续重复,结果不会变)。"
                f"下一步二选一:"
                f"1) 写文档类产物→create_file(path=\"相对路径\")直接写完整内容;"
                f"2) 需代码算出(数值/测试结果/图表数据)→换一段不同的代码重跑"
                f"(改实现、改路径、先 print 中间量定位失败点)。"
                f"不要重发同一条命令。"
                + snap + "]")
    return (f"[tool {name} 已被禁用(连续重复调用保护)。"
            f"不要用其他工具绕道读同一内容:需要看已有产物就用 read_file/list_dir;"
            f"要推进任务,换一个不同的动作(如 create_file 写产物、run_bash 执行验证)。]")


def _bash_snapshot(cmd, workdir):
    """v2.0.3(issue #3 Critical-2)shell 改写前置快照:edit_file/create_file 自带
    .bak,但 sed -i / > 重定向 / cp 覆盖等就地改写完全绕开它。命令疑似改写且点名
    了工作区内既有文件时,先各复制一份 <file>.bak。误报代价=一次多余复制;漏报
    兜底=delete_file 的 .mingbird_trash 与全程日志。返回备份成功的文件名列表。"""
    try:
        low = " " + str(cmd) + " "
        suspects = ("sed -i", "sed --in-place", ">", ">>", " tee ", "cp ", "mv ",
                    "truncate ", "dd ", "perl -pi", "python -m fileinput")
        if not any(s in low for s in suspects):
            return []
        import shutil
        wd_rp = os.path.realpath(workdir)
        out = []
        for tok in re.findall(r'[A-Za-z0-9_\-./\\]+\.[A-Za-z0-9]{1,8}', str(cmd)):
            base = os.path.basename(tok)
            if base.endswith(".bak") or base.startswith("."):
                continue
            try:
                p = tok if os.path.isabs(tok) else os.path.join(workdir, tok)
                rp = os.path.realpath(p)
                if not rp.startswith(wd_rp + os.sep) or not os.path.isfile(rp):
                    continue
                shutil.copy2(rp, rp + ".bak")
                if base not in out:
                    out.append(base)
                if len(out) >= 20:
                    break
            except Exception:
                continue
        return out
    except Exception:
        return []


def _plan_named_missing(workdir):
    """finish 计划完成度核对:模型自建计划(todo)里点名的产物文件,不在工作目录的列表。
    数据源只有 agent 自产 todo.json + 文件系统,无任何测量装置信息(公平试金石)。"""
    t = load_todo(workdir)
    if not t:
        return []
    return _missing_files_in_text("\n".join(str(x.get("item", "")) for x in t), workdir)


def _artifact_content_problems(workdir, max_bytes=8 * 1024 * 1024):
    """finish 前的内容校验:只查机器能判定为坏的结构问题(非法 JSON),不判内容
    对错——判对错是评分器/用户的事,harness 越权会造成新的不公平。存在性通过
    ≠ 产物可用:两段 JSON 首尾相接的文件任何程序都读不了,必须打回让模型用
    脚本重新生成。返回 [(相对路径, 原因), ...];空列表 = 通过。

    只查 .json:.csv 列数可能合法地不同(不同任务不同表),误报代价高于收益;
    跳过 harness/评分器自己的文件与超过 max_bytes 的大文件。
    """
    import json as _json
    problems = []
    skip = {".agent_state.json", "todo.json", "score.json"}
    for root, dirs, files in os.walk(workdir):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for fn in files:
            if fn in skip or fn.startswith("."):
                continue
            path = os.path.join(root, fn)
            if not fn.lower().endswith(".json"):
                continue
            try:
                if os.path.getsize(path) > max_bytes:
                    continue
                with open(path, encoding="utf-8") as fh:
                    _json.load(fh)
            except UnicodeDecodeError:
                continue   # 非 UTF-8 文本/二进制,不属于"结构判死"范围
            except Exception as e:
                rel = os.path.relpath(path, workdir)
                problems.append((rel, f"{type(e).__name__}: {e}"))
    return problems


def _norm_p(p):
    """路径归一(用于"同一文件"判定):反斜杠→正斜杠、去 ./、normpath、小写(Windows 不区分大小写)。"""
    return os.path.normcase(os.path.normpath(str(p or "").replace("\\", "/").lstrip("./")))


class _EditConvergenceGuard:
    """Task #72 霰弹枪编辑守护:同一文件连续"成功"编辑但目标不收敛 → 注入策略提示。

    证据(12b LH-03 双 timeout,m1 transcript):34 次编辑全部成功、仅 1 次失败,
    卡在 m08"成功编辑 → 测试仍挂 → 换写法再编辑"19+ 轮燃尽 90min。现有护栏全不覆盖:
    fail_count 只数失败;tool_streak+same_sig_streak 需同参数(这里 edit/run/read 交替);
    ≤4B 的 edit_file 预降级与 12b 无关。

    原则(吸取 LH-01 4b 误缴械教训):编辑在"成功",所以**不禁用、不限流**,只注入
    改变策略的提示;每文件最多 2 条,第二条升级为"先根因假设后编辑"的强约束。
    只统计 agent_loop 传入的成功编辑(res 以 "[edited" 开头),跨 read_file/run_bash 不清零。
    """

    def __init__(self, threshold=4, max_hints=2):
        self.threshold = int(threshold)
        self.max_hints = int(max_hints)
        self.streak = 0
        self.last_path = None
        self.hints = {}          # 归一路径 -> 已注入提示次数

    def observe(self, path):
        """记录一次对 path 的成功编辑;返回提示文案(无提示返回 None)。"""
        p = _norm_p(path)
        if not p:
            self.streak = 0
            self.last_path = None
            return None
        if p == self.last_path:
            self.streak += 1
        else:
            self.streak = 1
            self.last_path = p
        if self.streak < self.threshold:
            return None
        if self.hints.get(p, 0) >= self.max_hints:
            return None
        self.hints[p] = self.hints.get(p, 0) + 1
        if self.hints[p] == 1:
            return ("⚠️ 你已对 {p} 连续成功编辑 {n} 次,但目标仍未达成。停止继续猜测性微调:"
                    "先完整阅读 run_bash 的失败输出定位根因(必要时临时加 print 打印中间值);"
                    "若确认当前思路不通,可用 .bak 备份恢复,或用 create_file 重写该文件的这一部分。"
                    ).format(p=p, n=self.streak)
        return ("⚠️ 仍是 {p} 的同点反复修改(第 {n} 次成功编辑)。规则:这次编辑前必须先说出根因假设,"
                "并用一次 run_bash 验证假设;禁止在没读新报错前再次 edit_file。"
                "若连续两个假设都不成立,恢复 .bak 备份并换实现思路。"
                ).format(p=p, n=self.streak)


# ---- 时间预算节奏(agent_loop 注入;默认关闭) ----
_BUDGET_MARKS = (
    (0.50, "⏱ 时间预算:已用约 50%,剩约 {m} 分钟。先核对剩余工作量:优先完成核心产出;"
           "若某个问题反复修不好,记录现状并跳到下一步,不要在一处死磨。"),
    (0.75, "⏱ 时间预算:已用约 75%,剩约 {m} 分钟。停止探索性尝试:完成必须交付的产物,"
           "并预留时间做验证(跑测试/检查文件确实存在)。"),
    (0.90, "⏱ 时间预算:已用约 90%,即将耗尽(剩约 {m} 分钟)。立即收尾:只声称真实存在的产物文件,"
           "然后调用 finish。不要开始新的子任务。"),
)


def _budget_nudge(budget_sec, elapsed_sec, fired):
    """返回刚跨越的最高预算档提示文案(无则 None)。fired 就地更新,保证每档只注入一次。

    追赶语义:kill-resume 第二阶段若第一阶段已用 80%,首轮直接补发 75% 档
    (不把 50% 档再补一遍,避免一次注入两条)。
    """
    try:
        budget_sec = float(budget_sec or 0)
    except Exception:
        return None
    if budget_sec <= 0:
        return None
    ratio = float(elapsed_sec) / budget_sec
    hit = None
    for frac, tmpl in _BUDGET_MARKS:
        if ratio >= frac and frac not in fired:
            hit = (frac, tmpl)          # 升序遍历 → 命中最高未发档
    if hit is None:
        return None
    for frac, _tmpl in _BUDGET_MARKS:
        if ratio >= frac:
            fired.add(frac)             # 低档一并视为已发
    remain_min = max(0, int(round((budget_sec - float(elapsed_sec)) / 60.0)))
    return hit[1].format(m=remain_min)


def _elapsed_meta_path(workdir):
    """跨进程累计用时 sidecar(kill-resume 第二阶段续接第一阶段的时钟)。"""
    return os.path.join(workdir, ".agent_state.meta.json")


def _load_elapsed(workdir):
    try:
        d = json.load(open(_elapsed_meta_path(workdir), encoding="utf-8"))
        v = float(d.get("elapsed_sec", 0) or 0)
        return v if v > 0 else 0.0
    except Exception:
        return 0.0


def _save_elapsed(workdir, sec):
    try:
        _atomic_write_json(_elapsed_meta_path(workdir), {"elapsed_sec": round(float(sec), 1)})
    except Exception:
        pass


def _format_bash_out(returncode, stdout, stderr, small_model=False):
    """run_bash 结果格式化。命令输出精简(上下文预算紧张时)只保留末尾——
    测试摘要/报错通常在末尾,可显著降低长流水线的上下文成本,并给出取全文的逃生通道。"""
    out = f"[exit {returncode}]\nSTDOUT:\n{stdout[-5000:]}\nSTDERR:\n{stderr[-2000:]}"
    # exit 9009 + 零输出 = Windows 找不到该命令。典型:python3 是应用执行别名桩,
    # 静默退出 9009 且 stdout/stderr 全空——不解释就是 7 连败空转(WF-08 12b 实证:
    # 交付物 100% 写完后死在验证步)。
    if returncode == 9009 and not stdout.strip() and not stderr.strip():
        out += ("\n[提示: exit 9009 = 本机找不到这个命令(无任何输出)。"
                "Windows 上没有 python3,运行 Python 请用 python;"
                "heredoc/cat/grep 等 bash 专用语法在此也不可用,写文件请用 create_file 工具。]")
    if small_model and (len(stdout) > 2500 or len(stderr) > 1200):
        out = (f"[exit {returncode}]\nSTDOUT(末尾):\n{stdout[-2500:]}\nSTDERR(末尾):\n{stderr[-1200:]}"
               "\n[超长命令输出已精简(只保留末尾的摘要/报错;上下文预算紧张时的保护)。"
               "需要完整输出时:run_bash 执行 `命令 > out.txt 2>&1` 再 read_file 分段读。]")
    return out


# ---- 任务时限(Task #73):解析用户自述的时间预算 ----
# 产品定位:真实用户给自己设表完全合法("本地模型慢 + 用户时间敏感"是真痛点)。
# 比拼段(与竞品同表的基准批次)必须整体关闭:环境变量 AGENT_TIME_BUDGET_PARSE=0
# 可禁用提示词解析(不解析则只剩显式 env/CLI,行为与未上线版本一致)。
TIME_BUDGET_PARSE = os.environ.get("AGENT_TIME_BUDGET_PARSE", "1") != "0"

_CN_NUM = {"零": 0, "一": 1, "壹": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
           "六": 6, "七": 7, "八": 8, "九": 9}
_EN_NUM = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
           "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13,
           "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18,
           "nineteen": 19, "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
           "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90}
_EN_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60,
            "seventy": 70, "eighty": 80, "ninety": 90}
_NUM_ALT = (r"(?:\d+(?:\.\d+)?"
            r"|[一二两三四五六七八九十]{1,3}"
            r"|(?:twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)(?:-(?:one|two|three|four|five|six|seven|eight|nine))?"
            r"|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|"
            r"fifteen|sixteen|seventeen|eighteen|nineteen)")
_HU = r"(?:小时|钟头|hours?\b|hrs?\b|h\b)"
_MU = r"(?:分钟|minutes?\b|mins?\b)"
# 序数/频率/相对位置的数字不是时限(第X分钟、前5分钟、每10分钟、every 10 minutes)
_TB_SKIP_BEFORE = ("第", "最前", "最后", "前", "后", "开头", "首", "每",
                   "per", "every", "next", "last", "first", "final")


def _tb_compile():
    pats = []
    _pre = r"(?<![A-Za-z0-9.])"
    # 复合:X个半小时 / X小时半(优先,避免"一个半小时"被拆成"半小时")
    pats.append((re.compile(_pre + rf"(?P<n>{_NUM_ALT})\s*个?\s*半\s*{_HU}"), "half_h"))
    pats.append((re.compile(_pre + rf"(?P<n>{_NUM_ALT})\s*个?\s*{_HU}\s*半(?![\d一-九])"), "half_h"))
    pats.append((re.compile(_pre + rf"(?P<n>{_NUM_ALT})\s*个?\s*{_HU}"), "h"))
    pats.append((re.compile(r"半\s*个?\s*(?:小时|钟头)"), "fixed30"))
    pats.append((re.compile(r"half\s+an?\s+hours?\b"), "fixed30"))
    pats.append((re.compile(r"an?\s+half\s+hours?\b"), "fixed30"))
    pats.append((re.compile(r"\ban?\s+hours?\b"), "fixed60"))
    pats.append((re.compile(_pre + rf"(?P<n>{_NUM_ALT})\s*{_MU}"), "m"))
    return pats


_TB_PATTERNS = _tb_compile()


def _cn_num_value(s):
    """中文数字串 → float(支持 0-99:十/二十三/四十)。非法返回 None。"""
    s = str(s or "").strip()
    if not s:
        return None
    if "十" in s:
        a, _, b = s.partition("十")
        if (a and a not in _CN_NUM) or (b and b not in _CN_NUM):
            return None
        return (_CN_NUM.get(a, 1) if a else 1) * 10 + (_CN_NUM.get(b, 0) if b else 0)
    if len(s) == 1 and s in _CN_NUM:
        return float(_CN_NUM[s])
    return None


def _tb_value(m, kind):
    """正则命中 → 分钟数。kind: half_h/h(小时类)、fixed30/60、m(分钟类)。"""
    if kind == "fixed30":
        return 30.0
    if kind == "fixed60":
        return 60.0
    raw = (m.group("n") or "").strip()
    v = None
    if raw[:1].isdigit():
        try:
            v = float(raw)
        except Exception:
            return None
    elif raw[:1] in _CN_NUM or raw[:1] == "十":
        v = _cn_num_value(raw)
    else:
        low = raw.lower()
        if low in _EN_NUM:
            v = float(_EN_NUM[low])
        elif "-" in low:
            a, _, b = low.partition("-")
            if a in _EN_TENS and b in _EN_NUM:
                v = float(_EN_TENS[a] + _EN_NUM[b])
    if v is None:
        return None
    if kind == "h":
        return v * 60.0
    if kind == "half_h":
        return (v + 0.5) * 60.0
    return v


def _fw_normalize(text):
    """全角数字/句点 → 半角(１０分钟 → 10分钟),逐字符等长替换。"""
    out = []
    for ch in str(text or ""):
        o = ord(ch)
        if 0xFF10 <= o <= 0xFF19:
            out.append(chr(o - 0xFF10 + 0x30))
        elif ch == "．":
            out.append(".")
        else:
            out.append(ch)
    return "".join(out)


def parse_time_budget(text):
    """从任务文本解析用户自述的时间预算,返回分钟数(float)或 None。

    覆盖:40分钟 / 四十分钟 / 半小时 / 一个半小时 / 1.5小时 / 两小时 /
    尽量在30分钟内 / within 40 minutes / 30 min / forty-five minutes /
    half an hour / an hour / １０分钟(全角)。
    规则:
    - 必须带明确时间单位(中文"分"单独可能表示得分,如"得30分",不认);
    - 取文本中最早出现的命中;重叠时取起点更早、跨度更长的复合形式
      (如"一个半小时"整体命中 90,不拆成"半小时"30);
    - 序数/频率/相对位置(第X分钟、前5分钟、每10分钟、every 10 minutes)、
      路径片段、以及 <0.5 分钟或 >24 小时的值一律忽略。
    """
    if not text:
        return None
    low = _fw_normalize(text).lower()
    cands = []
    for pat, kind in _TB_PATTERNS:
        for m in pat.finditer(low):
            cands.append((m.start(), m.end(), kind, m))
    cands.sort(key=lambda t: (t[0], -(t[1] - t[0])))
    for s, e, kind, m in cands:
        prev = low[max(0, s - 6):s].rstrip()
        if prev and any(b in prev for b in _TB_SKIP_BEFORE):
            continue                       # 序数/频率(第X分钟/前5分钟/每10分钟),不是时限
        if s > 0 and low[s - 1] in "/\\_":
            continue                       # 路径片段
        v = _tb_value(m, kind)
        if v is None or v < 0.5 or v > 1440:
            continue
        return round(v, 2)
    return None


def parse_duration_str(s):
    """时限输入框 / --time-budget 的值 → 分钟数。纯数字按分钟;带单位/自然语言复用解析器。
    示例: 40 → 40 / 1.5h → 90 / 90m → 90 / 1小时 → 60 / 半小时 → 30 / abc → None。"""
    t = str(s or "").strip().lower()
    if not t:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", t):
        v = float(t)
        return v if 0 < v <= 1440 else None
    v = parse_time_budget(t)
    if v is not None:
        return v
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*m", t)   # 90m(单独 "m" 在自然语言里不认,这里显式收)
    if m:
        return float(m.group(1))
    return None


def resolve_time_budget(cli_minutes=None, task_text=None, env_seconds=None):
    """时限来源优先级:**任务提示词 > CLI > 环境变量**。返回 (分钟数|None, 来源)。
    来源 ∈ {"prompt","cli","env","off"};提示词解析可用 AGENT_TIME_BUDGET_PARSE=0 关闭。"""
    if TIME_BUDGET_PARSE and task_text:
        try:
            p = parse_time_budget(task_text)
        except Exception:
            p = None
        if p:
            return p, "prompt"
    try:
        c = float(cli_minutes or 0)
    except Exception:
        c = 0.0
    if c > 0:
        return c, "cli"
    e = BUDGET_SEC if env_seconds is None else env_seconds
    try:
        e = float(e or 0)
    except Exception:
        e = 0.0
    if e > 0:
        return e / 60.0, "env"
    return None, "off"


def budget_env_value(minutes):
    """UI/内部管道值 → AGENT_TIME_BUDGET_SEC 字符串(整秒);无时限返回 None(不设置该变量)。"""
    try:
        m = float(minutes or 0)
    except Exception:
        return None
    if m <= 0:
        return None
    return str(int(round(m * 60)))


_TB_SRC_LABEL = {
    "prompt": "已从任务描述识别时限 {v} 分钟(提示词优先,覆盖输入框/--time-budget/环境变量)",
    "cli": "任务时限 {v} 分钟(--time-budget)",
    "env": "任务时限 {v} 分钟(AGENT_TIME_BUDGET_SEC)",
}


def _fmt_hm(minutes):
    """分钟数 → 人类可读(40 → '40 分钟' / 90 → '90 分钟(1.5 小时)')。"""
    v = float(minutes or 0)
    txt = f"{v:g} 分钟"
    if v >= 60 and abs(v / 60.0 - round(v / 60.0, 2)) < 1e-9:
        txt += f"({v / 60.0:g} 小时)"
    return txt


def _maybe_parallel_dispatch(model, messages, workdir, session):
    """并行派发 hook(harness 层,零 prefill 税):任务量大 + 有一批简单条目 + 硬件放得下
    小模型时,把那批简单条目派给 headless 子 agent 并行做。

    - 模型不需要预先知道子 agent 机制存在:系统提示一字不改,触发判定全在这里(代码层);
      派发发生后才注入一条运行中消息(动态成本,非 prefill 税)。
    - 任何派发层异常都被吞掉并降级为串行 —— 派发层故障不允许让主任务失败。
    - 子 agent 深度锁:子进程带 AGENT_CHILD_SANDBOX=1 + AGENT_PARALLEL=0,永不递归。
    - 回执带 _DISPATCH_NOTE_MARK 前缀:类别路由/问答判定跳过它;恢复场景看到它就
      不再派第二次(极端情况:派发完成后、主模型第一次工具调用前进程死掉)。
    """
    try:
        if _child_sandbox is not None:
            return messages                      # 子 agent 永不派发(深度锁之三,防御)
        if os.environ.get("AGENT_PARALLEL", "") in ("0", "false", "off", "no"):
            return messages
        # 只在"全新任务"评估:对话里还没有任何工具结果(续跑/恢复不打扰)
        if any(m.get("role") == "tool" for m in messages):
            return messages
        # 派发回执幂等闸:极端恢复场景(派发后、主模型第一次工具调用前进程死掉)
        # 续跑时对话里已有回执但还没有 tool 消息 —— 不再派第二次,避免双发。
        if any(str(m.get("content", "")).startswith(_DISPATCH_NOTE_MARK)
               for m in messages):
            return messages
        if len(messages) < 2:
            return messages
        import parallel_config as PC
        import parallel_probe as PP
        import parallel_todo as PT
        import parallel_dispatch as PD
        cfg = PC.get_parallel_config()
        if not cfg.get("enabled"):
            return messages
        provider = PT.make_provider(workdir)
        probe = PP.ResourceProbe(ollama_host=appconfig.ollama_host())
        plan = PT.should_dispatch(probe, provider, cfg)
        if not plan.should:
            print("[parallel] 不派发: " + " | ".join(plan.reasons[:3]), flush=True)
            return messages
        model_tag = cfg.get("child_model")
        print(f"[parallel] 触发: {plan.n_items} 条简单条目 -> 派给 {model_tag} 并行做 "
              f"(max_parallel={plan.capacity.get('max_parallel')})", flush=True)
        dispatcher = PD.ParallelDispatcher(cfg=cfg, progress_cb=lambda ev: PD.emit_progress_line(ev))
        result = dispatcher.run(plan.items, workdir, probe, child_model=model_tag,
                                todo_provider=provider)
        integrator = PD.ResultIntegrator(cfg=cfg, provider=provider)
        integrated, conflicts, notes = integrator.integrate(result, workdir)
        note = PD.summary_for_parent(result, integrated)
        if notes:
            print("[parallel] " + notes.replace("\n", " | "), flush=True)
        if note:
            # 回执带标记前缀:路由/问答判定跳过它,恢复时也不会再派第二次
            messages.append({"role": "user", "content": _DISPATCH_NOTE_MARK + " " + note})
        return messages
    except Exception as _pe:
        try:
            print(f"[parallel] 派发层异常,已降级为串行: {_pe}", flush=True)
        except Exception:
            pass
        return messages


def agent_loop(model, messages, workdir, session, budget_sec=None):
    global _active_tools
    global _SLIM_OUTPUT_MODE   # v3.0.0:命令输出精简在下方按"开关/档位"赋值;
                               # 子 agent 派发路径不经此行(其自身走 agent_loop)
    _allow_all.clear()   # "允许全部(本轮)"以任务为界:新任务重新计数
    # 读循环守护同样按任务隔离(模块级=进程级;GUI 每任务新进程天然隔离,
    # CLI 同进程续跑时在这里显式清,不让上一个任务的封读/封签名漏进来)。
    _SIG_WINDOW.clear()
    _CRAWL_BANNED.clear()
    _SIG_BANNED.clear()
    fails = 0
    fail_count = {}           # 工具名 -> 连续失败次数(同工具无成功则累计)
    redirect_warns = 0
    last_tool = None
    last_sig = None            # 上一次工具调用签名(严格不重复同一命令)
    same_sig_streak = 0        # 同工具+同参数连续次数(长任务批处理 args 在变,不该升级禁用)
    last_sig_now = None        # 上一轮 (name, args) 签名,供 same_sig_streak 用
    dup_warns = 0
    disabled_recall = {}     # 已禁用工具仍被调用的次数(拒绝循环升级用)
    tool_streak = 0
    streak_warns = 0
    # 爬行守卫:同一文件被重复 read_file 的计数(path -> [次数, 已注入纠正数])。
    # 合法批量处理应该用 run_bash 脚本聚合,而不是逐段把大文件读进对话。
    _crawl = {}
    research_streak = 0     # 连续调研类工具(web_search/web_fetch)计数
    research_warns = 0
    # (_RESEARCH 旧二元列表已并入 _RESEARCH_ALL,含 web_search_multi)
    todo_streak = 0         # 累计 todo 调用(仅产出型工具清零)
    _PRODUCTIVE = ("create_file", "edit_file", "append_file", "finish", "run_bash",
                   "generate_image", "generate_video", "text_to_speech", "call_ai_service")
    productive_used = False  # 是否调用过产出型工具
    _RESEARCH_ALL = ("web_search", "web_fetch", "web_search_multi")  # 签名级调研守护覆盖面
    _research_seen = set()  # streak 周期内的查询指纹(新查询=推进=清零)
    fake_finish_warns = 0
    finish_claim_warns = 0   # finish 产物核对拒绝次数(≥2 放行,防死锁)
    finish_reread_used = False  # 交付自查门禁:任务原文回注只发生一次(防自查循环烧预算)
    plan_gate_warns = 0      # finish 计划完成度核对拒绝次数(≥2 放行,防死锁)
    content_gate_warns = 0   # finish 产物内容核对拒绝次数(≥2 放行,防死锁)
    bash_teach_warns = 0     # 小模型 run_bash 教学提示次数
    empty_turns = 0          # 连续空文本输出计数
    _len_truncated = False   # 上轮为 done_reason=length 截断空轮(针对性反馈只发一次/段)
    empty_resets = 0         # 空轮硬复位已用次数(上限 3)
    empty_total = 0          # 累计空轮数(transcript 观测用)
    test_guard_warns = 0
    if _child_sandbox is not None:
        # 子 agent 派发的都是确定性机械任务,永不按"问答"处理:问答路径会换掉沙箱
        # 系统提示(_CHILD_SYSTEM)、卸掉产出工具。命令输出精简是上下文预算
        # 开关,与问答/子 agent 判定无关。子 agent 的分类只取决于自身任务文本,不能依赖提示模板里恰好
        # 含有任务动词(TASK_TEMPLATE 的英文约束句)这种脆弱事实。
        qa = False
    else:
        qa = _is_qa(messages, has_progress=_has_task_progress(messages))
                                       # 用户最近消息是"问答"还是"任务";会话已有实际工作时
                                       # 短后续指令按任务延续(否则进行中的任务会被误判成寒暄,
                                       # 换聊天提示 + 卸掉 todo 工具 + 拦截写文件/跑命令)
    # v3.3.3 软任务:两边都没证据的短句不按问答卸工具,按任务给全套工具,由模型自己
    # 决定动不动手;纯文字回答且尚未调用任何工具 = 已答完,收尾不推 Continue。
    soft = _is_soft_intent(messages, has_progress=_has_task_progress(messages))
    if soft:
        qa = False
    any_tool_ran = False            # 本次运行里是否真正执行过工具(软任务收尾判据)
    def _soft_idle():
        """软任务且尚未执行过任何工具:交付就是对话本身,各道 finish 门禁同问答豁免;
        模型一旦动过手(任务坐实),门禁照常生效。"""
        return soft and not any_tool_ran
    if not qa and not soft:
        # 并行派发 hook(harness 层;问答/子 agent/续跑一律跳过)。
        # 注意:_maybe_parallel_dispatch 自身还带 _child_sandbox 防御 + AGENT_PARALLEL
        # 显式关闭 + 无 tool 消息(续跑/恢复)+ 回执幂等四重闸门,这里不重复判断。
        messages = _maybe_parallel_dispatch(model, messages, workdir, session)
    casual_warns = 0
    casual_force = False            # 强制收尾标志(问答答完 / 重复死循环)
    last_text = ""                  # 上一次助手文本输出(重复检测)
    repeat_count = 0
    if qa:
        # 问答:换聊天级系统提示(根治:任务向 prefill 是"加戏"死循环的根源)
        _cs = CHAT_SYSTEM + (f"\n当前工作目录:{_TASK_WORKDIR}" if _TASK_WORKDIR else "") \
              + "\n" + _pp.prompt_block(full=False)   # v3.0.0:问答单行平台事实(路径分隔符)
        # 回复语言动态行(2026-11-11):按最近一条真实用户输入检测,指名语言;
        # 检测不出=空串(双语提示的镜像行兜底),用户消息零改写。
        _ln = _lang_line("qa", _task_routing_text(messages))
        if _ln:
            _cs += "\n" + _ln
        messages = [{"role": "system", "content": _cs}] + \
                   [m for m in messages if m.get("role") != "system"]
        cats = None
    else:
        # 任务:按类别路由,只暴露相关工具 → prefill 更小更快
        # 软任务例外:句子两边都没证据,关键词路由同样不可靠("今天天气不错"只因"天气"
        # 落到网络类,create_file 不在下发面里)——直接给宽默认,动手权交给模型。
        cats = ({"文件", "代码", "网络"} if soft
                else route_categories(_task_routing_text(messages)))
        mcp_manifest()   # 预热 MCP 探测缓存(实际工具由 tools_for_categories 扁平并入)
    # 小模型协议降级(≤4B):edit_file 的 old_text 精确匹配是 2-4B 模型失败重灾区,
    # 直接持久禁用,一律用 create_file 重写;run_bash 报错附教学提示(见错误处理段)。
    # 模型名解析参数量: gemma4:e2b→2 / qwen3.5:4b→4 / ornith-1.5:35b→35;解析失败视为大模型。
    _small_model = (not qa) and ((_model_params_b(model) or 99.0) <= 4.0)
    # v3.0.0 命令输出瘦身:自动条件=上下文档位 ≤32K,另有手动开关(slim_output/
    # AGENT_SLIM_OUTPUT)。不按模型大小自动——小模型配长上下文/大模型配短上下文
    # 都是常见搭配(10-21 用户定案:档位才反映真实预算);≤4B 的 edit_file 禁用等
    # 协议降级仍由 _small_model 驱动,不受影响。run_tool 读取:超长输出只留末尾。
    _slim_pref = appconfig.slim_output_mode()   # None=自动, True=强制开, False=强制关
    _SLIM_OUTPUT_MODE = (CTX_BUDGET <= 32768 if _slim_pref is None else _slim_pref)
    if _small_model:
        _disabled_tools.add("edit_file")
    # Task #72:霰弹枪编辑守护(同文件连续成功编辑但不收敛 → 策略提示,不禁用)
    _edit_guard = _EditConvergenceGuard()
    # 时间预算节奏(默认完全关闭;kill-resume 续跑时续接上一阶段时钟)
    # budget_sec 显式传入(CLI --time-budget / GUI 管道)优先于模块级 BUDGET_SEC(env)
    try:
        _budget_total = float(budget_sec) if budget_sec is not None else float(BUDGET_SEC or 0)
    except Exception:
        _budget_total = 0.0
    _t0 = time.time()
    _prev_elapsed = _load_elapsed(workdir) if _budget_total > 0 else 0.0
    if _prev_elapsed:
        print(f"[budget: 续接已用时 {_prev_elapsed/60.0:.0f}min / 预算 {_budget_total/60.0:.0f}min]", flush=True)
    _budget_fired = set()

    def _budget_elapsed():
        return _prev_elapsed + (time.time() - _t0)
    allowed_extra = set()   # 模型 enable_tools 补充的工具名
    _compact_lvl = 0        # 已执行的最高压缩级别(避免同级别重复触发)
    _restarts = 0           # ollama 重启次数(单任务上限 3 次,防无限重启)
    # 计划(todo)生命周期兜底:模型忘了勾选时,harness 主动提醒/拦截,列表才会在 UI 里动起来
    todo_stale = 0          # 自上次 todo create/update 以来完成的产出型工具调用数
    todo_nudge_warns = 0    # "记得更新计划"提醒次数(上限 2,防刷屏)
    todo_gate_warns = 0     # finish 时计划未同步的拒绝次数(上限 2,防死锁)
    _TODO_STALE_NUDGE = 4   # 每完成 4 步实际工作仍没更新计划 → 提醒一次

    def _plan_note():
        """当前计划文本(todo.json → "[x] n. 条目")。问答模式/无计划 → None。
        用途:L2/L3 压缩会把历史摘要成 ≤150 字,计划内容随史俱焚——压缩后必须把
        计划原样塞回上下文,否则模型(和用户)都失去进度坐标。"""
        if qa:
            return None
        t = load_todo(workdir)
        return format_todo_lines(t) if t else None
    for i in range(200):
        _transcript_flush(session, messages)   # v2.1.4:转录实时落盘(强杀也能取回完整历史)
        if casual_force:
            print("[收尾] 本轮已足够,强制结束(防问答重复/死循环)", flush=True)
            messages.append({"role":"tool","content":"[TASK_COMPLETE] 已回答,结束本轮"})
            break
        try:
            # 修复对话结构:连续 assistant 消息会让 ollama 返回 400
            # (Cannot have 2 or more assistant messages at the end)。
            # 删除末尾连续的空 assistant(保留最后一条),避免"可修复的 400"被误判为致命。
            messages = _dedupe_trailing_assistant(messages)
            if qa:
                ct = _chat_tool_defs()      # 问答:只读工具(根治加戏)
            elif cats and not _ABLATION.__contains__('flat_prefill'):
                ct = tools_for_categories(cats, extra=allowed_extra)   # 任务:按类别加载(扁平 prefill)
            else:
                ct = None                    # 全量(兜底)
            # v3.1.7:本轮下发给模型的工具名快照——执行校验只认这份(见派发处的可得性闸)
            _active_snapshot = {t["function"]["name"] for t in _active_tools}
            # 上下文事前估算:调用前估算消息+工具 token,超限主动压缩(不等 ollama 返回,
            # 500 时拿不到用量;opencode 同思路——请求前预算检查避免超限/错误)
            _est = _estimate_messages_tokens(messages, ct)
            if _est > CTX_BUDGET * 0.90 and _compact_lvl < 3:
                messages = compact_history(model, messages, level=3, todo_text=_plan_note(),
                                           files_text=_workdir_files_text(workdir)); _compact_lvl = 3
                print(f"[{i}] 事前估算 {_est} token 超限,已压缩(L3)", flush=True)
            elif _est > CTX_BUDGET * 0.75 and _compact_lvl < 2:
                messages = compact_history(model, messages, level=2, todo_text=_plan_note(),
                                           files_text=_workdir_files_text(workdir)); _compact_lvl = 2
                print(f"[{i}] 事前估算 {_est} token 超限,已压缩(L2)", flush=True)
            elif _est > CTX_BUDGET * 0.60 and _compact_lvl < 1:
                messages = compact_history(model, messages, level=1); _compact_lvl = 1
                print(f"[{i}] 事前估算 {_est} token 超限,已压缩(L1)", flush=True)
            # 多模态接线:待附图片挂载到最后一条消息(images 字段),并剥离历史旧图
            _n_img = _attach_pending_images(messages, workdir)
            if _n_img:
                print(f"[{i}] 🖼 已附载 {_n_img} 张图片(多模态输入)", flush=True)
            if STREAM:
                r = call_chat(model, messages, tools=ct, stream=True, on_token=_stream_tok, on_think=_stream_think)
            else:
                r = call_chat(model, messages, tools=ct)
            fails = 0
        except Exception as e:
            # verify-before-retry:区分"可修复的 4xx"(对话结构问题→清理后重试)
            # 与"不可修复的 4xx"(模型不存在/参数非法→停止)。
            body = ""
            try:
                import urllib.error as _ue
                if isinstance(e, _ue.HTTPError):
                    body = (e.read().decode("utf-8", "replace") if hasattr(e, "read") else "")[:300]
                    if 400 <= e.code < 500:
                        # 结构类 400(assistant 连续) → sanitize 后重试,不退出
                        if "assistant messages at the end" in body or "consecutive" in body.lower():
                            cleaned = _dedupe_trailing_assistant(messages)
                            if len(cleaned) != len(messages):
                                messages = cleaned
                                print(f"[{i}] 修复对话结构(连续 assistant),已清理重试", flush=True)
                                fails += 1
                                if fails >= 6:
                                    save_session(session, messages, workdir); sys.exit(1)
                                time.sleep(1)
                                continue
                        # 其他 4xx(模型/参数) → 不可修复,停止
                        print(f"[{i}] API 4xx 错误(重试无意义,已停止): {e} {body}", flush=True)
                        save_session(session, messages, workdir)
                        sys.exit(1)
            except Exception:
                pass
            # v2.1.4:上下文超限类错误 → 立即强制 L3 压缩,不走退避重试。
            # 根因链(2026-10-09 续跑大会话实锤):估算低估中文 → 超限请求被放行 →
            # 首调 500("prompt is too long"类) → 错误路径只重试,pt 永远拿不到 →
            # 压缩永不触发 → 重试到 8 次退出,用户看到"上下文爆炸且不压缩"。
            _low = (str(e) + " " + (body or "")).lower()[:600]
            if any(_k in _low for _k in ("prompt is too long", "too long",
                                         "exceeds context", "context length",
                                         "input is too long", "超过上下文",
                                         "context window")):
                print(f"[{i}] ⚠️ 上下文超限错误 → 强制 L3 压缩后重试", flush=True)
                messages = compact_history(model, messages, level=3,
                                           todo_text=_plan_note(),
                                           files_text=_workdir_files_text(workdir))
                _compact_lvl = 3
                fails = 0
                time.sleep(1)
                continue
            # 500 降级重试:连续 500(ollama 资源紧张/超限)时,先触发压缩缩小上下文再重试,
            # 而非纯退避等待。这直接缓解 ollama 压力,减少 500 恢复时间。
            _is_500 = False
            try:
                import urllib.error as _ue2
                _is_500 = isinstance(e, _ue2.HTTPError) and e.code == 500
            except Exception:
                pass
            fails += 1
            if _is_500 and fails >= 4 and _restarts < 3 and not appconfig.backend_openai():
                # ★ 治本:连续 ≥4 次 500 = ollama 进程级退化(temp=0 下同消息重走同坏路径,
                # 压缩/等待都无法逃逸)。重启 ollama 即恢复;检查点机制保证任务不丢。
                # v2.1.1:OpenAI 兼容引擎(LM Studio 等)我们无权重启,只走常规重试。
                _restarts += 1
                print(f"[{i}] 连续 {fails} 次 500 → 判定 ollama 进程退化,自动重启(第 {_restarts}/3 次)...", flush=True)
                try:
                    ok = restart_ollama()
                    if ok:
                        print(f"[{i}] ✓ ollama 已重启,继续任务", flush=True)
                    else:
                        print(f"[{i}] ⚠ ollama 重启未就绪,仍继续重试", flush=True)
                except Exception as _re:
                    print(f"[{i}] ⚠ ollama 重启异常: {_re}", flush=True)
                fails = 0   # 重启后重置连续错误计数
                time.sleep(3)
                continue
            if _is_500 and fails >= 2:
                # 连续 ≥2 次 500:①压缩缩小上下文;②注入继续提示打破 temp=0 的
                # 同路径死循环(相同 messages 在退化 runner 上必然复现同一坏输出)
                if _compact_lvl < 3:
                    lvl = min(3, _compact_lvl + 1)
                    _compact_lvl = lvl
                    try:
                        messages = compact_history(model, messages, level=lvl, todo_text=_plan_note(),
                                                   files_text=_workdir_files_text(workdir))
                        print(f"[{i}] 500 错误,已降级压缩上下文(L{lvl})再重试", flush=True)
                    except Exception:
                        pass
                # 打破路径:若无未答的继续提示,追加一条(user 角色改变消息序列 → 模型换生成路径)
                _last_user = next((m for m in reversed(messages) if m.get("role") == "user"), None)
                if not (str(_last_user.get("content", "")).startswith("⚠️") if _last_user else False):
                    messages.append({"role": "user", "content":
                        "⚠️ 系统提示:上一请求遇到服务错误。请基于当前已有进度继续完成任务,"
                        "可以从换一种写法或先做下一步开始。"})
                    print(f"[{i}] 500 错误,已注入继续提示(打破死循环路径)", flush=True)
                time.sleep(2)
                continue
            wait = min(3 * (2 ** (fails - 1)), 60)
            print(f"[{i}] API error: {e} (retry {fails}, wait {wait}s)", flush=True)
            time.sleep(wait)
            if fails >= 8:
                print("===== FAILED: ollama 连续错误(含重启后仍失败),已停止。修复后勾选'续跑'可从中断处继续 =====", flush=True)
                save_session(session, messages, workdir)
                sys.exit(1)
            continue
        pt = r.get("prompt_eval_count") or (r.get("usage") or {}).get("prompt_tokens", 0)
        if pt:
            pct = pt * 100 // CTX_BUDGET
            _cached = r.get("cached_prompt_tokens") or 0
            _cache_note = f", cache {_cached*100//pt}%" if (_cached and pt > 0) else ""
            print(f"[ctx: {pt}/{CTX_BUDGET} = {pct}%{_cache_note}]", flush=True)
            if pt < CTX_BUDGET * 0.60:
                _compact_lvl = 0   # v2.1.4:上下文回落→级别重新武装(长对话二次增长仍可再压)
            # 分层压缩(context-rot:本地模型早退化,分级提前压缩)
            # 60% → L1 截断旧工具输出;75% → L2 摘要早轮次;90% → L3 全量重建
            if pt > CTX_BUDGET * 0.90 and _compact_lvl < 3:
                messages = compact_history(model, messages, level=3, todo_text=_plan_note()); _compact_lvl = 3
            elif pt > CTX_BUDGET * 0.75 and _compact_lvl < 2:
                messages = compact_history(model, messages, level=2, todo_text=_plan_note()); _compact_lvl = 2
            elif pt > CTX_BUDGET * 0.60 and _compact_lvl < 1:
                messages = compact_history(model, messages, level=1); _compact_lvl = 1
        msg = r.get("message",{})
        content = msg.get("content","") or ""
        tcs = msg.get("tool_calls")
        if r.get("done_reason") == "length" and _semantically_empty(content) and not tcs:
            # 生成被 NUM_PREDICT 截断且无实质正文/调用 = 空响应死循环签名(取证插桩;
            # 判空用语义口径,think 标签壳不算正文)。置旗标:本轮空轮处理给针对性
            # 分块反馈(通用"别输出空文本"对此无效——模型不是不想干活,是单次
            # 发射装不下,WF-08/4b 70 轮空转烧穿 90 分钟实锤)。
            print(f"[{i}] ⚠️ done_reason=length 且无正文无调用(eval={r.get('eval_count')})——疑似生成预算被烧尽", flush=True)
            _len_truncated = True
        _think_txt = msg.get("thinking") or msg.get("reasoning_content") or ""
        if _think_txt and not tcs and _semantically_empty(content):
            # 思考非空但正文为空(v1.7.0 回归"ollama 默认开思考"后的正常形态之一:
            # 思考把生成预算烧光)。把思考摘录如实上报/记录,随后按正常空响应路径
            # 进入空轮防护梯(3 提醒/6 硬复位/额度用尽优雅退出)——不死循环、不崩溃;
            # GUI 思考流已实时上屏,用户可见思考并继续对话。
            print(f"[{i}] 💭 thinking {len(_think_txt)} 字符、正文为空。摘录: {_think_txt[:600]}", flush=True)
        if not tcs and not qa:
            # 抢救:模型把工具调用写成文本 JSON 时,尝试解析成真实调用(问答模式禁用,防加戏)
            salvaged = try_parse_tool_calls(content)
            if salvaged:
                tcs = [{"function": {"name": n, "arguments": a}} for n, a in salvaged]
                print(f"[{i}] ⚡ 抢救到文本工具调用: {', '.join(n for n,_ in salvaged)}", flush=True)
        if isinstance(msg, _LocalToolTurn):
            # Keep transient turns out of the caller's list even on abort or compaction.
            messages = [*messages, msg.for_history()]
        elif tcs: messages.append({"role":"assistant","content":content,"tool_calls":tcs})
        else: messages.append({"role":"assistant","content":content})
        _ckpt = os.path.join(workdir,".agent_state.json")
        try:
            with open(_ckpt + ".tmp","w",encoding="utf-8") as _f:
                json.dump(messages, _f, ensure_ascii=False)
            os.replace(_ckpt + ".tmp", _ckpt)   # 原子替换:强杀不会留下半截 JSON
        except Exception:
            pass
        if tcs:
            for tc in tcs:
                fn=tc["function"]; name=fn["name"]; args=fn.get("arguments",{})
                if isinstance(args,str):
                    # v3.1.6:归一化层替代旧的"坏 JSON→静默空 dict"——修复或拒绝,
                    # 拒绝时把原因回给模型,绝不空参硬跑。
                    args, _note = _normalize_tool_args(name, args)
                    if _note:
                        print(f"[{i}] ⚠️ 工具 {name} 参数归一化: {_note}", flush=True)
                    if args is None:
                        messages.append({"role":"tool","content":
                            f"[参数解析失败,该调用未执行。{_note}。"
                            "请重发这次工具调用:arguments 必须是一个合法的 JSON 对象。]"})
                        continue
                elif isinstance(args, dict) and list(args.keys()) == ["_raw"]:
                    # v3.4.1:OpenAI 兼容路径未修好的原始坏 JSON 不再拿去硬跑工具报缺参
                    _raw_s = str(args.get("_raw", ""))[:120]
                    messages.append({"role":"tool","content":
                        f"[参数解析失败,该调用未执行(arguments 不是合法 JSON: {_raw_s})。"
                        "请重发这次工具调用:arguments 必须是一个合法的 JSON 对象。]"})
                    continue
                # 禁用工具必须拒绝执行(模型可能幻觉调用已被禁用的工具)
                # MCP 扁平工具("服务器.工具名")不在 _active_tools 里,需放行(run_tool 会路由)
                # 别名优先:write_file/list_directory 等业界通名映射为内置工具,直接放行
                _alias = {"write_file": "create_file", "save_file": "create_file",
                          "read_text_file": "read_file", "cat": "read_file",
                          "list_directory": "list_dir", "ls": "list_dir",
                          "append_to_file": "append_file", "edit": "edit_file",
                          "search_code": "search_files", "grep": "search_files",
                          "delete": "delete_file", "bash": "run_bash", "shell": "run_bash"}
                if name in _alias:
                    print(f"[{i}] ⚡ 别名映射: {name} -> {_alias[name]}", flush=True)
                    name = _alias[name]
                    fn["name"] = name
                # v3.1.7:可得性校验以"本轮真正下发的工具表"为准,修两类错判:
                #   假阴性:问答模式下发 web_search/web_fetch(ADVANCED,不在 _active_tools)
                #          → 旧闸一律判"不可用",搜索/抓网页永远发不出去(用户实机撞到);
                #   假阳性:离线模式已把它们剔出下发列表,但 tools_for_categories 先
                #          append 进 _active_tools 再过滤 → 旧闸放行,零出站破功。
                # 收窄原则:只有"联网工具"要求本轮确实下发(断网红线);其余工具沿用
                # 原语义(_active_tools 为准),避免把问答收尾用的 finish 这类
                # 不在问答下发清单里的控制工具误伤。
                _offered = ({t["function"]["name"] for t in ct} if ct is not None
                            else {t["function"]["name"] for t in _active_tools})
                _offered |= ({t["function"]["name"] for t in _active_tools}
                             - _active_snapshot)   # 本轮 enable_tools 刚解锁的也算已下发
                _allowed = {t["function"]["name"] for t in _active_tools} | _offered
                _offline_blk = (appconfig.offline_mode() and name in _ONLINE_TOOLS
                                and name not in _offered)
                _blocked = name in _disabled_tools or name not in _allowed or _offline_blk
                if _blocked and not is_mcp_tool(name):
                    # 拒绝循环升级:被禁用工具仍被反复调用时,拒绝消息本身也在喂死循环
                    # (WF-08 4b 实证:todo 禁用后被拒 ~150 次,模型从未换动作烧满预算)。
                    # 3 次注入强提示,10 次硬复位上下文(复位后工具面不再含被禁工具)。
                    # v3.1.7:断网拦截不计入该梯——那是用户配置状态,不是模型滥用,
                    # 拿"硬复位清上下文"惩罚它只会白白烧掉用户的工作进度。
                    if not _offline_blk:
                        disabled_recall[name] = disabled_recall.get(name, 0) + 1
                    if not _offline_blk and disabled_recall[name] >= 10:
                        # 硬复位尾句共用话术;快照已在本消息上文(计划+文件清单),
                        # 传 workdir=None 避免同一消息里出现两份快照。
                        _resume = _disabled_tool_message(name)
                        _task0 = next((str(m.get("content", "")) for m in messages
                                       if m.get("role") == "user"), "")
                        messages = [messages[0],
                                    {"role": "user", "content":
                                     _task0 + "\n\n⚠️ [系统] 上下文已重置:工具 " + name
                                     + " 已被禁用,再次调用也不会执行,且不会再出现在你的工具列表里。"
                                     + "当前进度快照:\n计划:\n" + load_todo_str(workdir)
                                     + "\n工作目录已有文件:\n" + _workdir_files_text(workdir)
                                     + "\n" + _resume}]
                        disabled_recall[name] = 0
                        print(f"[{i}] ⚠️ {name} 被禁用后仍被调用 10 次,硬复位上下文", flush=True)
                        _tl_mark_compacted()
                        continue
                    if name in _disabled_tools:
                        # 反循环禁用:模型确曾滥用它,话术指向"换动作"。三处共用
                        # _disabled_tool_message;不推荐 enable_tools(小模型解锁后
                        # 会原样重发同一条命令,死胡同变无限循环)。
                        res = _disabled_tool_message(name, workdir)
                    else:
                        # v3.1.4:工具不在列表 ≠ 反循环惩罚——两种真实成因(名字是模型
                        # 幻觉的/名字真实但本次未装配该类别)都必须与"被禁用"区分:
                        # 混用会让模型以为被限流去绕道,也让读日志的人误判反循环误伤。
                        if appconfig.offline_mode() and name in _ONLINE_TOOLS:
                            # v3.1.7:断网模式是用户显式承诺的零出站,话术要把成因说清
                            res = (f"[工具 {name} 在断网模式下不可用(一键断网=零出站承诺,"
                                   f"联网工具本次不装配)。请用工作区已有信息和你的知识回答;"
                                   f"确需联网请用户关闭断网模式。]")
                        else:
                            res = (f"[工具 {name} 当前不可用(不在本次装配的工具列表里——"
                                   f"可能本次未装配该类别,也可能这个名字并不存在)。"
                                   f"不要发明工具名:产出文件用 create_file,改文件用 edit_file/create_file,"
                                   f"读文件用 read_file;完整可用列表见你的工具定义。]")
                    if disabled_recall.get(name, 0) == 3:
                        # 三连强提示:前缀句 + 共用话术正文(含进度快照)。
                        messages.append({"role": "user", "content":
                            f"⚠️ 工具 {name} 已不可用(被禁用或不在装配列表)且你已多次尝试调用它。"
                            f"再次调用也不会执行,该工具不会再出现在你的工具列表里。现在就换动作:"
                            + _disabled_tool_message(name, workdir)})
                elif name not in ("finish",) and last_sig == (name, json.dumps(args, sort_keys=True, ensure_ascii=False)) and dup_warns < 3:
                    # 严格不重复同一命令:完全相同签名连续调用 → 拦截并提醒换策略
                    dup_warns += 1
                    res = f"[已拦截:你刚调用过完全相同的 {name}(参数一致),结果不会变。请换策略:read_file 看真实情况/换实现方式。]"
                    print(f"[{i}] ⚠️ 重复调用拦截: {name}({dup_warns})", flush=True)
                    messages.append({"role":"tool","content":res})
                    # 拦截立刻前置提醒:tool 消息对小模型注意力弱,用 user 消息钉住"别原样重试"
                    messages.append({"role":"user","content":
                        "⚠️ 上一次调用被判定为重复(与此前完全一致),结果不会变。"
                        "不要原样重试:先用 read_file/list_dir 确认现状,或换一种实现方式继续推进。"})
                    continue
                elif qa and name in _MUTATE and casual_warns < 3:
                    # 问答守护:用户是问句/寒暄,拦住写文件/跑命令这类"加戏"
                    casual_warns += 1
                    if casual_warns >= 2:
                        casual_force = True   # 已提醒两次,下次迭代强制结束
                    res = f"[已拦截:用户是问答,无需 {name}。请直接用文字回答用户。]"
                    print(f"[{i}] ⚠️ 问答守护:拦截 {name}(问答消息,非任务)", flush=True)
                    messages.append({"role":"tool","content":res})
                    messages.append({"role":"user","content":
                        f"⚠️ 提醒(第 {casual_warns} 次):用户是在问答(问句/寒暄),不是要执行任务。"
                        f"你的文字回答已经足够。请【立即调用 finish(summary=你的回答)】结束本轮。"
                        f"不要重复输出同一段文字,不要调用任何工具。"})
                    continue
                else:
                    res = run_tool(name, args, workdir, crawl_state=_crawl)
                    if name != "finish":       # finish 自身不算动手(门禁在它之后才判)
                        any_tool_ran = True
                    last_sig = (name, json.dumps(args, sort_keys=True, ensure_ascii=False))
                if name == "enable_tools":
                    # 记录 enable_tools 请求的工具名 → 下一轮 tools_for_categories 的 extra 里纳入
                    # (修复:此前 enable_advanced_tools 只改 _active_tools,on-demand MCP 工具实际加载不上)
                    for _n in (args.get("tools") or []):
                        allowed_extra.add(str(_n))
                if name in ("create_file", "edit_file", "append_file", "run_bash"):
                    productive_used = True
                elif is_mcp_tool(name) and _is_mcp_producing(name):
                    productive_used = True   # MCP 产出型工具(create_docx/write_*/render_* 等)
                # 计划进度推进统计:模型做了实际工作却长期不更新计划 → 提醒
                # (列表只靠模型显式 update 才会动,小模型常"建了就忘",UI 侧因此永远静止)
                if name in _PRODUCTIVE or (is_mcp_tool(name) and _is_mcp_producing(name)):
                    todo_stale += 1
                elif name == "todo":
                    todo_stale = 0
                print(f"[{i}|+{int(time.time()-_t0)}s] ⚙ {name} {json.dumps(args,ensure_ascii=False)[:60]} -> {res[:90]}", flush=True)
                if name=="finish":
                    # 假完成守护:没做任何实际工作就 finish → 拒绝并强制继续。
                    # v2.0.3(issue #3 Medium):正文非空的 finish 不算假完成——分析/
                    # 问答类任务(读文件→讲解)的交付就是正文本身,产物门槛不该拦它。
                    # v3.1.4 两条通用化:①qa 会话豁免(问答的交付是对话本身,产出门
                    # 门槛属于任务模式);②门禁衡量"是否交付了任何东西",交付形态=
                    # 文件/命令(productive_used)/正文(content)/实质性 summary——
                    # 只查正文会把"把答案放进 summary"的讲解型交付误杀。
                    if (not _FG_OFF and not qa and not _soft_idle() and not productive_used
                            and _semantically_empty(content)
                            and _semantically_empty(str(args.get("summary", "") or ""))
                            and fake_finish_warns < 2):
                        fake_finish_warns += 1
                        print(f"[{i}] ⚠️ 拒绝假 finish:未使用任何产出型工具(create_file/edit_file/run_bash)", flush=True)
                        # 拒绝消息必须给下一步可执行动作(LH-01 教训):只说"为什么拒"不给
                        # "怎么继续",小模型会原地重复同一调用或漂移成不可解析文本形态
                        # (e2b GAIA L1-05 实锤:两次被拒后 finish(summary="0") 三连撞强收尾)。
                        messages.append({"role":"user","content":
                            "⚠️ 你的 finish 被拒绝:你还没有做任何实际工作(未创建/修改文件或运行命令)。"
                            "下一步三选一:\n"
                            "1. 若最终答案/交付内容已确定:先用 create_file 把它写成文件"
                            "(任务要求写 answer.txt 时就是: create_file(path=\"answer.txt\", "
                            "content=\"<你的最终答案>\")),然后重新 finish。\n"
                            "2. 若工作尚未完成:继续用工具推进(读写文件、运行命令、搜索),"
                            "完成后再调用 finish。\n"
                            "3. 若这是分析/讲解类任务、本就不该产出文件:把结论直接作为正文"
                            "输出给用户(不是放在 summary 里),然后重新 finish。"
                            + _ws_note(workdir)})
                        # 被拒绝的调用不得回填成功语义:res 含 [TASK_COMPLETE] 会同时
                        # 骗到模型("已完成了?")和 GUI 日志解析器(提前判 done)。
                        messages.append({"role":"tool","content":
                            "[finish 被拒绝:未检测到任何交付。按上面三选一行动后再 finish。]"})
                        continue
                    # 测试验证守护:目录有 test_*.py 时,harness 亲自跑测试,不过则拒绝 finish。
                    # v2.1.2(issue #4):不再假定环境有 pytest——pytest → 缺件回退
                    # python -m unittest(标准库) → 连 python 都缺则跳过不拦;
                    # 判定读 stdout+stderr 合流;拒绝词不再把路指死在 pytest,
                    # 并如实披露 3 次上限(防止小模型为"让 pytest 可用"烧光预算)。
                    if not qa and not _soft_idle() and not _FG_OFF and glob.glob(os.path.join(workdir, "test_*.py")) and test_guard_warns < 3:
                        verdict, thint = _run_test_guard(workdir)
                        if verdict == "skip":
                            print(f"[{i}] 测试守护跳过:环境无 pytest/python,无法自动验证测试", flush=True)
                        elif verdict == "fail":
                            test_guard_warns += 1
                            h = ("pytest 输出末行" if 'verify_feedback' in _ABLATION else thint)
                            bak_hint = ""
                            if "SyntaxError" in h or "IndentationError" in h:
                                baks = glob.glob(os.path.join(workdir, "*.py.bak"))
                                if baks:
                                    bak_hint = (f"检测到语法错误。可用备份回滚:先把对应 .bak 内容恢复"
                                                f"(如 copy {os.path.basename(baks[0])} 覆盖原文件),或重建文件。\n")
                            print(f"[{i}] ⚠️ 测试未通过,拒绝 finish(第 {test_guard_warns}/3 次,满 3 次后放行)", flush=True)
                            messages.append({"role":"user","content":
                                f"⚠️ 你的 finish 被拒绝:目录里的测试未通过。\n"
                                f"精确失败: {h}\n"
                                + bak_hint +
                                f"请 read_file 查看失败处代码,修复测试与实现使其一致。"
                                f"运行方式选环境可用的:python -m pytest -q;"
                                f"环境没有 pytest 就用 python -m unittest 或直接 python test_xxx.py。"
                                f"全绿后再 finish(第 {test_guard_warns}/3 次拒绝,满 3 次后 finish 将放行)。"})
                            messages.append({"role":"tool","content":
                                "[finish 被拒绝:测试未全绿。修复实现与测试后再 finish。]"})
                            continue
                    # 产物核对门禁:finish summary 声称的产物逐一对照 workdir,缺失则拒绝。
                    # (裸 finish 曾让模型谎报"已写入/已生成"直接收货——谎报是低分直接死因)
                    if not qa and not _soft_idle() and not _FG_OFF and finish_claim_warns < 2:
                        _missing = _claimed_missing_files(str(args.get("summary","")), workdir)
                        if _missing:
                            finish_claim_warns += 1
                            print(f"[{i}] ⚠️ 产物核对:summary 声称但缺失 {_missing},拒绝 finish", flush=True)
                            messages.append({"role":"user","content":
                                "⚠️ 你的 finish 被拒绝:summary 声称的以下产物在工作目录中不存在:\n"
                                + "\n".join("- " + f for f in _missing)
                                + "\n请用 create_file/run_bash 真正生成它们;"
                                "或修改 summary 只声称确实存在的文件,然后重新 finish。"
                                + _ws_note(workdir)})
                            messages.append({"role":"tool","content":
                                "[finish 被拒绝:summary 点名的文件缺失。先生成或修正 summary 后再 finish。]"})
                            continue
                    # 计划完成度门禁:模型自建计划(todo)里点名要产出的文件,finish 时必须
                    # 真实存在。实证(WF-02 e2b):todo.json 里躺着没写的 change_log.md,
                    # summary 不提它就直接穿过了只对 summary 核对的旧门禁。按文件存在性
                    # 核对而非勾选状态——all=true 一键勾选曾被用作绕行通道。
                    if not qa and not _soft_idle() and _child_sandbox is None and not _FG_OFF and plan_gate_warns < 2:
                        _p_missing = _plan_named_missing(workdir)
                        if _p_missing:
                            plan_gate_warns += 1
                            print(f"[{i}] ⚠️ 计划核对:计划点名但缺失 {_p_missing},拒绝 finish", flush=True)
                            messages.append({"role":"user","content":
                                "⚠️ 你的 finish 被拒绝:你的计划(todo)里点名了以下产物文件,"
                                "但它们在工作目录中不存在:\n"
                                + "\n".join("- " + f for f in _p_missing)
                                + "\n两条路二选一:"
                                "①用 create_file 真正生成它们;②若计划已不符合实际,"
                                "用 todo(action=create, items=[与实际一致的新计划]) 重建计划后重新 finish。"
                                + _ws_note(workdir)})
                            messages.append({"role":"tool","content":
                                "[finish 被拒绝:计划点名的产物缺失。生成产物或重建计划后再 finish。]"})
                            continue
                    # 产物内容门禁:结构上能判死的坏产物(非法 JSON)不放行。只查
                    # "能不能解析"这一层,内容对错由评分器/用户判;存在性通过 ≠ 可用。
                    # 上限 2 次防死锁;AGENT_CONTENT_GATE=0 整体关闭(消融口)。
                    if (not qa and not _soft_idle() and _child_sandbox is None and not _FG_OFF
                            and content_gate_warns < 2
                            and os.environ.get("AGENT_CONTENT_GATE", "1") != "0"):
                        _bad = _artifact_content_problems(workdir)
                        if _bad:
                            content_gate_warns += 1
                            print(f"[{i}] ⚠️ 产物内容核对:{len(_bad)} 个文件不是合法 JSON,拒绝 finish", flush=True)
                            messages.append({"role":"user","content":
                                "⚠️ 你的 finish 被拒绝:以下产物不是合法 JSON(任何程序都读不了):\n"
                                + "\n".join(f"- {r}: {why}" for r, why in _bad[:6])
                                + "\n请用脚本重新生成它们,不要手写。最常见的原因是把一个 JSON 对象"
                                  "追加到了另一个对象后面——应当在脚本里一次性写入完整内容。"
                                + _ws_note(workdir)})
                            messages.append({"role":"tool","content":
                                "[finish 被拒绝:产物不是合法 JSON。请用脚本重新生成后再 finish。]"})
                            continue
                    # 计划同步门禁:任务结束前必须把计划与实际进度对齐。否则 UI 的计划面板
                    # 永远停在"全部未勾",模型侧的计划也失去坐标(实证:e2b 8/8 格建了
                    # 计划却 0 勾选收尾)。上限 2 次,给小模型便宜的退出路径(all=true)。
                    # 子 agent 豁免:单条机械任务,不维护 todo 计划(它的退出契约是
                    # 产物文件 + finish/FAILED,由派发层核对;被门禁卡住只会白白烧完
                    # 自己的预算,然后被派发层当成 timeout 回退主模型)。
                    if not qa and not _soft_idle() and _child_sandbox is None and 'finish_gate_text_only' not in _ABLATION and todo_gate_warns < 2:
                        _t_done, _t_all = todo_progress(load_todo(workdir))
                        if _t_all and _t_done < _t_all:
                            todo_gate_warns += 1
                            print(f"[{i}] ⚠️ 计划未同步({_t_done}/{_t_all}),拒绝 finish", flush=True)
                            messages.append({"role":"user","content":
                                f"⚠️ 你的 finish 被拒绝:计划(todo)里还有 {_t_all - _t_done} 项未标记完成({_t_done}/{_t_all})。\n"
                                f"当前计划:\n{load_todo_str(workdir)}\n"
                                "请先把已完成的步骤逐个勾掉: todo(action=update, index=步骤号);"
                                "已全部完成可一次同步: todo(action=update, all=true)。"
                                "若仍有步骤没做,请继续执行后再 finish;"
                                "重新 finish 时务必在 summary 里用两三句话向用户总结成果"
                                "(完成了什么、产物是什么)。"})
                            messages.append({"role":"tool","content":
                                "[finish 暂缓:先把计划与实际进度同步(todo update)后再 finish。]"})
                            continue
                    # 交付自查门禁(语义漂移防护):finish 放行前把任务原文回注一次,
                    # 让模型逐条自查交付是否满足任务的全部要求。长任务执行到末尾,
                    # 模型注意力会漂移,常漏掉题面前的格式约束(GAIA-L1 实证:数值
                    # 算对但漏了"千小时"单位,存在性门禁全绿放行 0 分)。前面几道
                    # 门禁查"有没有撒谎/烂尾",这一道查"对不对题"——但格式语义
                    # 只有模型自己能判,harness 能做的是把题面拉回注意力前沿
                    # (提醒),不是代为校验。回注只发生一次,第二次 finish 直接
                    # 放行,否则自查-拒绝循环白烧预算。任务原文是用户给过的信息,
                    # 回注不引入任何测量侧状态。问答/子 agent 豁免(与计划门禁同款)。
                    if not qa and not _soft_idle() and _child_sandbox is None and not finish_reread_used:
                        finish_reread_used = True
                        _orig = _task_original_text(messages)
                        if _orig:
                            print(f"[{i}] ⚠️ 交付自查:回注任务原文({len(_orig)} 字符),要求自查后重新 finish", flush=True)
                            messages.append({"role":"user","content":
                                "⚠️ 交付前自查:结束前逐条核对以下【原始任务指令】,确认你的最终交付"
                                "完全满足其中每一条要求——特别是:答案/产物的格式(单位、小数位、"
                                "取整方式)、命名、数值范围,以及任务明确点名的每一个子项。"
                                "长任务执行到末尾容易遗忘题面细节。\n"
                                "若发现任何一条不满足:先修正交付物,再重新 finish;"
                                "若全部满足:重新 finish,并在 summary 里用两三句话"
                                "向用户总结成果(完成了什么、产物/答案是什么)。\n"
                                "--- 原始任务指令 ---\n" + _orig + "\n--- 原始任务指令结束 ---"})
                            messages.append({"role":"tool","content":
                                "[finish 待自查:按上方要求核对原始任务指令后重新 finish。]"})
                            continue
                    # v2.0.2 收尾可见性:finish 附带的正文此前从不打印(工具轮的
                    # content 被 GUI 静默跳过),连过数道门后的"裸 finish"更是
                    # summary/正文全空——用户只能翻思考过程才知道任务结束了
                    # (2026-10-07 实测)。这里保证放行时必有一条面向用户的收尾:
                    # ①有附带正文 → 直接以 ✍ 上屏;②summary 为空且无正文 →
                    # 补一次无工具小调用,让模型给用户几句总结(以 ✍ 上屏并存档)。
                    if content and not _semantically_empty(content):
                        # STREAM 下本轮 content 已逐 token 上屏;再打 ✍ 会让 GUI
                        # 重复渲染,并把之后的协议行并进同一气泡。非流式才补发。
                        if not STREAM:
                            print(f"[{i}] ✍ {content[:2000]}", flush=True)
                    elif not str(args.get("summary","") or "").strip() \
                            and not qa and not _soft_idle() and _child_sandbox is None and not _FG_OFF:
                        try:
                            _wm = messages + [{"role":"tool","content":res},
                                              {"role":"user","content":
                               "任务已收尾。请直接用文字向用户总结(不要调用任何工具):"
                               "完成了什么、关键产物/结论是什么。不超过 5 句话。"}]
                            _wr = call_chat(model, _wm, tools=[])
                            _wt = ((_wr.get("message") or {}).get("content") or "").strip()
                            if _wt:
                                messages.append({"role":"assistant","content": _wt})
                                print(f"[{i}] ✍ {_wt[:2000]}", flush=True)
                        except Exception:
                            pass
                    print("\n===== TASK COMPLETE =====", flush=True); print(res, flush=True)
                    save_session(session, messages, workdir)
                    return _end_tool_replay(messages)
                # 重复失败检测:同工具连续失败(只有同工具成功才清零)→ 强制换策略/禁用
                if _is_tool_error(res):
                    # 小模型教学:把 Python 代码直接喂给 cmd 是 e2b 的头号浪费
                    # ('import' is not recognized)——首次命中即教正确姿势,最多 2 次
                    if _small_model and name == "run_bash" \
                            and "not recognized" in res.lower() and bash_teach_warns < 2:
                        bash_teach_warns += 1
                        messages.append({"role":"user","content":
                            "提示:run_bash 执行的是 Windows shell 命令(cmd),不能直接运行 Python 代码。"
                            "正确做法:先用 create_file 把代码写入 .py 文件,再用 run_bash 运行:python 文件名.py"})
                    fail_count[name] = fail_count.get(name, 0) + 1
                    if fail_count[name] >= 3:
                        if name == "edit_file":
                            # edit_file 是小模型最易卡死的工具:连续 3 次失败直接禁用,强推 create_file
                            _disabled_tools.add("edit_file")
                            _active_tools = [t for t in _active_tools
                                             if t["function"]["name"] != "edit_file"]
                            messages.append({"role":"user","content":
                                "⚠️ edit_file 已连续 3 次失败,已被禁用。以后一律用 create_file 写入完整文件内容来修改文件。"})
                            fail_count[name] = 0
                        elif redirect_warns < 4:
                            redirect_warns += 1
                            _path_refused = ("在工作目录之外" in res) or ("越界" in res)
                            if _path_refused:
                                # 越界路径族专项教学(2026-09-22 试点):小模型凭直觉
                                # 去 C:\home\user\... 找输入文件,被拒后换路径重试。
                                # 明确告诉它输入就在 cwd,并给一条可立即执行的动作。
                                hint = ("⚠️ 被拒绝的路径在工作目录之外。任务的全部输入文件都已经在你的"
                                        "工作目录里:立即执行 list_dir(path='.') 列出当前目录,"
                                        "直接读取列出的文件;不要再访问工作目录以外的任何路径。")
                            elif name == "run_bash":
                                hint = ("⚠️ 不要 cd 到 /workspace 等绝对路径——工作目录已设定,直接运行命令或用相对路径;"
                                        "先用 list_dir 确认目录内容,用 read_file/pwd 确认实际情况。")
                            else:
                                hint = ("⚠️ 先用 list_dir / read_file 确认实际情况,重新构造参数;"
                                        "或换一个实现方式。")
                            messages.append({"role":"user","content":
                                f"⚠️ 你已连续 {fail_count[name]} 次调用 {name} 失败。立刻停止重试,必须换策略:{hint}"})
                            fail_count[name] = 0
                elif fail_count.get(name):
                    fail_count[name] = 0   # 仅同工具成功清零
                # 重复成功检测:同一工具连续调用过多次(如 web_search 反复搜)→ 提示推进
                _sig_now = (name, json.dumps(args, sort_keys=True, ensure_ascii=False))
                if _sig_now == last_sig_now:
                    same_sig_streak += 1
                else:
                    same_sig_streak = 1
                last_sig_now = _sig_now
                # 读循环窗口检测:只看只读工具(_READ_LOOP_TOOLS 注释里写了为什么)。
                # 已封签名的拒绝不入窗——否则顽固重读会在窗口里堆满同签名反复触发。
                if name in _READ_LOOP_TOOLS:
                    _sigkey = (name, json.dumps(args, sort_keys=True, ensure_ascii=False))
                    _wskip = (_sigkey in _SIG_BANNED
                              or (name == "read_file" and os.path.normcase(os.path.normpath(
                                  os.path.join(workdir, str(args.get("path", ""))))) in _CRAWL_BANNED))
                    if not _wskip:
                        _SIG_WINDOW.append(_sig_now)
                        _banned_sigs = None
                        if _SIG_WINDOW.count(_sig_now) >= 6:
                            # 同签名阈值 6:12 窗口里一半是同一读取才判——给
                            # "上下文被压缩后重读同段"留足余量;封涉事的这 1 个签名。
                            _banned_sigs = {_sig_now}
                            _trig = "同一读取反复出现"
                        elif len(_SIG_WINDOW) >= 10 and len(set(_SIG_WINDOW)) <= 2:
                            # 周期 2(A→B→A→B):窗口几乎被两个签名填满——两个都封。
                            _banned_sigs = set(_SIG_WINDOW)
                            _trig = "两个调用互相打转"
                        if _banned_sigs:
                            _SIG_BANNED.update(_banned_sigs)
                            messages.append({"role": "user", "content":
                                f"⚠️ 检测到你在重复读取同一段内容({_trig})。"
                                f"已封读这些读取区间:本次任务内完全相同的读取不再返回内容。"
                                f"换其他区间或其他文件照常可读——那是进展;推进必须换动作:"
                                f"用 run_bash 跑脚本一次完成统计/搜索/聚合,"
                                f"或直接用 create_file 写产物。"
                                + _ws_note(workdir)})
                            _SIG_WINDOW.clear()
                            print(f"[{i}] ⚠️ 读循环判定({_trig}),已封涉事签名", flush=True)
                if name == last_tool:
                    tool_streak += 1
                else:
                    last_tool = name; tool_streak = 1
                if tool_streak >= 5 and streak_warns < 3:
                    streak_warns += 1
                    messages.append({"role":"user","content":
                        f"⚠️ 你已连续 {tool_streak} 次调用 {name}。若结果类似或没有新进展,停止重复:"
                        f"综合已有结果推进到下一步(写文件 / 换其他工具 / 调用 finish)。"
                        f"若你在做批量步骤(每次参数不同)则属正常,继续。"})
                    tool_streak = 1
                if not _ABLATION.__contains__('anti_loop') and tool_streak >= 8 and same_sig_streak >= 4 and name != "finish":
                    # 强升级:同工具连续 8 次且同参数连续 4 次才禁用——真死循环才触发;
                    # 长任务批处理(逐文件/逐切片跑脚本)参数在变,永不命中(LH-01 4b 误伤教训)
                    _disabled_tools.add(name)
                    _active_tools = [t for t in _active_tools
                                     if t["function"]["name"] != name]
                    messages.append({"role":"user","content":
                        f"⚠️ {name} 已连续调用 {tool_streak} 次,现被禁用。停止重复它,直接推进实际工作(写文件/执行/调用 finish)。"})
                    tool_streak = 1
                # 调研类工具组合检测(签名级,2026-09-05 GAIA L1-04 误伤定案):
                # 旧判据"连续 ≥6 次网络工具无文件产出即禁用"在考据型任务上结构性误伤——
                # 找"论文里的一个数"时搜到之前无文件可写,最精准的一条查询刚发出就被禁。
                # 新判据与反循环签名级哲学一致:参数在变=有推进=清零;只有**重复无新信息**
                # (同 query/url 指纹)才计数。web_search_multi 一并纳入(此前不在 _RESEARCH
                # 里,被禁后成了绕道通道,同查询空转 13 轮)。
                if name in _RESEARCH_ALL:
                    _fp = json.dumps(args or {}, sort_keys=True, ensure_ascii=False)[:256]
                    if _fp in _research_seen:
                        research_streak += 1
                    else:
                        _research_seen.add(_fp)
                        research_streak = 0
                    if research_streak >= 6 and research_warns < 3:
                        research_warns += 1
                        _disabled_tools.update(_RESEARCH_ALL)
                        _active_tools = [t for t in _active_tools
                                         if t["function"]["name"] not in _RESEARCH_ALL]
                        messages.append({"role":"user","content":
                            f"⚠️ 你已连续 {research_streak} 次重复完全相同的网络查询且尚未产出任何文件。"
                            f"网络工具已被禁用:换一个具体不同的查询角度,或先用 create_file 把已发现的"
                            f"线索写成文件,然后调用 finish。被禁用后如需继续搜索,请改写查询词并调用 "
                            f"enable_tools 重新启用。"})
                        research_streak = 0
                        _research_seen.clear()
                elif name in ("create_file", "edit_file", "append_file", "finish", "run_bash"):
                    research_streak = 0   # 仅产出型工具清零;todo/skills/enable 等 meta 工具不影响
                # todo 循环检测:任务开局"建计划+连续勾选"是合法动作(WF-08 实证 6 连勾被误禁),
                # 判据必须按签名级:同一 (action,index) 连续 ≥6 次,或无产出 todo 累计 ≥15 次
                # (9 项计划的正常勾选约 12-13 次,留余量)才禁用。
                if name == "todo":
                    todo_streak += 1
                    if same_sig_streak >= 6 or todo_streak >= 15:
                        _disabled_tools.add("todo")
                        _active_tools = [t for t in _active_tools
                                         if t["function"]["name"] != "todo"]
                        messages.append({"role":"user","content":
                            f"⚠️ todo 已被禁用(同一调用连发 {same_sig_streak} 次/累计 {todo_streak} 次无实际工作)。"
                            f"立即改用产出型工具推进:create_file 写产出文件、run_bash 执行验证;"
                            f"需要记录计划就直接写进产出文件里。"})
                        todo_streak = 0
                elif name in _PRODUCTIVE:
                    todo_streak = 0   # 产出型工具清零 todo 计数
                # #72 霰弹枪编辑守护:只统计真正落地的成功编辑(res 以 "[edited" 开头),
                # 被禁用/被拦截/失败的 edit_file 不计数。
                if name == "edit_file" and str(res).startswith("[edited"):
                    _hint = _edit_guard.observe(args.get("path", ""))
                    if _hint:
                        print(f"[{i}] ⚠️ 霰弹枪编辑提示: {_edit_guard.last_path} "
                              f"(连续成功编辑 {_edit_guard.streak} 次)", flush=True)
                        messages.append({"role":"user","content":_hint})
                # 时间预算节奏提示(默认关闭;任务模式才注入,问答轮次本来就短)
                if _budget_total > 0 and not qa:
                    _el = _budget_elapsed()
                    _save_elapsed(workdir, _el)
                    _bn = _budget_nudge(_budget_total, _el, _budget_fired)
                    if _bn:
                        print(f"[{i}] ⏱ 预算提示已注入(已用 {_el/60.0:.0f}min)", flush=True)
                        messages.append({"role":"user","content":_bn})
                messages.append({"role":"tool","content":res})
                # 计划停滞提醒(非拦截):已完成若干步实际工作但计划一项没动 → 提醒勾选。
                # 只提醒不否决,避免把"忘勾计划"升级成死循环;上限 2 次防刷屏。
                if not qa and todo_nudge_warns < 2 and todo_stale >= _TODO_STALE_NUDGE:
                    _t_done, _t_all = todo_progress(load_todo(workdir))
                    if _t_all and _t_done < _t_all:
                        _stale = todo_stale
                        todo_nudge_warns += 1
                        todo_stale = 0
                        messages.append({"role":"user","content":
                            f"⚠️ 计划进度提醒:你已完成多步实际工作,但计划仍是 {_t_done}/{_t_all}。"
                            f"每完成一步就同步一次: todo(action=update, index=已完成步骤号)。\n"
                            f"当前计划:\n{load_todo_str(workdir)}"})
                        print(f"[{i}] 📌 计划停滞提醒({_t_done}/{_t_all},连续 {_stale} 步未更新)", flush=True)
        else:
            if not STREAM:   # 流式时 token 已逐字上屏,不再整段打印
                print(f"[{i}|+{int(time.time()-_t0)}s] ✍ {content[:2000]}", flush=True)
            if _semantically_empty(content):
                empty_turns += 1
                empty_total += 1
                if _len_truncated and empty_turns == 1:
                    # 截断死亡反馈(每段只发一次,且只在本段首个空轮):模型不是不想干活,
                    # 是单次发射装不下。通用"别输出空文本"对此无效,必须给分块交付的
                    # 可行出路。后续空轮交给下方防护梯升级(3 纠正 → 6 硬复位)。
                    _len_truncated = False
                    messages.append({"role":"user","content":
                        f"⚠️ 你的上一轮输出触到生成 token 上限({NUM_PREDICT})被截断,没有产生有效工具调用。"
                        "大内容请分块交付:先用 create_file 写文件骨架或开头部分,再用 append_file 逐段追加"
                        "(每次几百行以内);或者精简实现。不要试图一次输出完整的大文件。"})
                    continue
                if empty_turns >= 6 and empty_resets < 3:
                    # 硬复位:连续 6 个空轮 = 当前上下文已把模型推进生成死区(P0-1 修复前的
                    # 典型签名:思考烧光 NUM_PREDICT,content 恒空)。重建最小工作集:
                    # 系统提示 + 原始任务 + 进度快照(计划/已有文件,均为 agent 自产状态)。
                    empty_resets += 1
                    empty_turns = 0
                    _task0 = next((str(m.get("content", "")) for m in messages
                                   if m.get("role") == "user"), "")
                    _files = _workdir_files_text(workdir)
                    messages = [messages[0],
                                {"role": "user", "content":
                                 _task0 + "\n\n⚠️ [系统] 连续多次空输出,上下文已重置。当前进度快照:\n"
                                 + "计划:\n" + load_todo_str(workdir)
                                 + "\n工作目录已有文件:\n" + _files
                                 + "\n请从第一个未完成的步骤继续,立即用工具推进,不要输出空文本。"}]
                    print(f"[{i}] ⚠️ 连续空轮×6,硬复位上下文(第 {empty_resets}/3 次,累计空轮 {empty_total})", flush=True)
                    _tl_mark_compacted()
                    continue
                if empty_turns >= 3 and empty_resets >= 3:
                    # 复位额度用尽仍空 = 模型已失去行动能力,保留检查点优雅退出(可续跑)。
                    print(f"[{i}] 累计 {empty_total} 个空轮且 3 次复位无效,优雅退出", flush=True)
                    save_session(session, messages, workdir)
                    sys.exit(1)
                if empty_turns == 3:
                    # (原写法">=3 且清零计数"令 >=6 硬复位永远不可达——死代码,WF-08/4b
                    # 70 连空轮全程零复位实证。改为恰在 3 时提醒一次、计数继续累加,
                    # 6 触发硬复位;硬复位额度用尽后在 3 优雅退出。)
                    messages.append({"role":"user","content":
                        "⚠️ 你连续输出了空文本。立即调用工具做实际工作:"
                        "read_file 读文件 / run_bash 运行命令 / create_file 写文件。不要输出空文本。"})
                    continue
            else:
                empty_turns = 0
                _len_truncated = False
                if last_text and _similar(last_text, content):
                    # 重复输出死循环(问答或任务都可能):同段文字重复 ≥2 次 → 强制收尾
                    repeat_count += 1
                    print(f"[{i}] ⚠️ 检测到重复输出({repeat_count})", flush=True)
                    if repeat_count >= 2:
                        casual_force = True
                        messages.append({"role":"user","content":
                            "⚠️ 你重复输出了几乎相同的内容,判定为死循环。立即调用 finish 结束本轮,不要重复。"})
                    else:
                        messages.append({"role":"user","content":"Continue: keep making real progress with tools, or call finish only when fully verified/answered."})
                else:
                    last_text = content
                    repeat_count = 0
                    if qa or (soft and not any_tool_ran):
                        # 问答:一次文字回答已足够,立即收尾,绝不再 push 继续。
                        # 软任务:模型看着全套工具仍选择纯文字回答 = 这句不需要动手;
                        # 不收尾就会被下面的 Continue 推着换说法重答(4B 实测 33 轮)。
                        casual_force = True
                        messages.append({"role":"user","content":
                            "回答已经足够,用户是在问答。立即调用 finish 结束本轮,不要重复输出。"})
                    else:
                        messages.append({"role":"user","content":"Continue: keep making real progress with tools, or call finish only when fully verified/answered."})
    else:
        # for-else:只有 200 轮真正耗尽才打此标签——问答收尾走 break 不是耗尽,
        # 此前每轮正常问答结束都误打"MAX ITERATIONS"(假日志误导排障)。
        print("===== MAX ITERATIONS =====", flush=True)
    save_session(session, messages, workdir)
    return _end_tool_replay(messages)

if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "--run-py":
        run_python_file(sys.argv[2])   # v1.9.1:开发版 run_python 子进程钩子
    else:
        main()