## 🇨🇳 中文

# 鸣鸟 v3.4.1

本地模型 Harness 深度进化 + 本地多模态 AI 工坊版:鸣鸟不再只跑纯文本模型,也进一步补强了 2–9B 本地小模型在真实工程任务中的执行稳健性。现在你可以在桌面端和 WebUI 里接入各类本地部署 AI(生图、生视频、TTS 语音合成、STT 语音转写、翻译及自定义本地工作流),既能像工作台一样**自由切换直接调用**,也能交给**文本 AI 当“大脑”自动串联多个本地 AI 完成复杂工作流**;出厂静态 prefill 依然保持零增长。**866 项测试全绿**(838 + 28 新增,双跑及镜像环境验证)。

### ✨ 上线

- **一类“本地多模态 AI 自由切换”能力**:桌面端与 WebUI 新增 **AI 工坊**,内置生图、生视频、TTS 语音合成、STT 语音识别(含内置离线语音模型)、翻译与自定义本地服务预设;支持一键添加、连通性检测、直接运行与图片/音频/视频/文本实时预览,结果可一键送回对话继续加工。断网模式下自动放行本机回环服务、拦住远程地址。
- **一类“文本 AI 当大脑调度多类 AI”能力**:模型按需获得本地多模态工具与配套工作流技能,可在一轮任务里自主串联翻译、生图、生视频、配音等本地服务并把产物落盘到工作目录;未配置任何多模态服务时零开销、不增加提示词负担。
- **一类“小模型编辑与工具调用更抗造”能力**:代码修改支持多级容错匹配与缩进自适应(同时保持原文件换行符),失败时直接给出最近行号定位;工具调用支持多块输出、XML 格式标签、参数别名归一与轻度 JSON 修复;工具顺序固定以提升本地引擎的 KV 缓存复用,文件搜索支持大小写/正则自动兜底与缓存目录检索。

### 🔧 修复

- 修复一类“小模型因轻微缩进或换行差异导致改文件失败、或在 Windows 文件上破坏换行符”的问题。
- 修复一类“工具调用参数略带格式瑕疵或换了常见同义字段名就被直接判错”的问题。
- 修复一类“WebUI 状态探测在系统代理开启时未能绕过代理直连本地推理服务”的问题。

### 🧱 工程

- 测试套件 **866 项全绿**,双跑及镜像环境(系统代理开启 + 隔离配置目录)均验证通过;新增 28 项回归钉,出厂静态 prefill 不变式持续锁死。
- 超越桩的实机冒烟验证:真实桌面 GUI + AI 工坊深/浅双主题渲染通过;本地 4B 模型在断网模式下真实充当大脑,自主串联“翻译 → 生图 → TTS 配音”三步工作流并交付真实媒体产物。

**安装(Install)**

- Windows:下载 `Mingbird-v3.4.1-CN-Setup.exe`(中文)或 `Mingbird-v3.4.1-EN-Setup.exe`(英文),双击安装。安装包未签名,Windows 可能弹出 SmartScreen——点"更多信息"→"仍要运行"。
- Linux(实验性):下载 `mingbird-v3.4.1-linux-x64.tar.gz`,解压后 `sh install-unix.sh`,启动 `~/.local/share/Mingbird/LocalAgent`。
- macOS(实验性):下载 `mingbird-v3.4.1-macos-arm64.tar.gz`(Intel 机型用 `mingbird-v3.4.1-macos-x64.tar.gz`),同上。
- 需本机已装 Ollama 或任何 OpenAI 兼容本地服务(LM Studio、llama.app、llama-server、vLLM 均可);本地多模态能力可按需接入 ComfyUI、sd-server、A1111/Forge、Kokoro-FastAPI、Speaches、CosyVoice、LibreTranslate 等服务。

完整变更:[CHANGELOG_zh.md](https://github.com/Mingbird/Mingbird-agent/blob/main/CHANGELOG_zh.md)

---

## 🇬🇧 English

# Mingbird v3.4.1

The local-harness & multimodal studio release: Mingbird strengthens how 2–9B local models edit code and invoke tools reliably, and expands beyond pure text into a unified hub for locally deployed AI services. Connect local image generators, video generators, TTS/STT speech services, translators, or custom local workflows in both the Desktop GUI and Web UI — either **switch and invoke them directly** in the new AI Studio, or let a **text AI act as the brain to orchestrate multi-step multimodal workflows**, all while keeping the factory static prefill strictly unchanged. **866 tests green** (838 + 28 new, double-run and mirrored-environment verified).

### ✨ Added

- **The class of "switch and invoke local multimodal AI directly"**: Desktop GUI and Web UI gain **AI Studio**, with one-click presets for local image, video, TTS, STT (including the bundled offline speech model), translation, and custom HTTP/ComfyUI services — supporting live connectivity probes, direct runs with inline image/audio/video/text previews, and one-click handoff back to chat. In offline mode, loopback local services remain allowed while remote endpoints are blocked.
- **The class of "text AI as brain orchestrating other local AIs"**: the text model loads local multimodal tools and the matching workflow skill on demand, chaining translation, image/video generation, and voice narration directly into the working directory; when no multimodal services are configured, zero extra tokens are injected.
- **The class of "more resilient small-model editing and tool calling"**: file edits gain multi-stage tolerant matching with automatic relative re-indentation and authentic EOL preservation, plus nearby-line diagnostics on mismatch; tool parsing handles multi-block calls, XML function tags, parameter alias normalization, and light JSON repair; tool schemas use deterministic ordering for better local KV-cache prefix reuse, and file search gains case/regex fallbacks plus scratch-directory search.

### 🔧 Fixed

- Fixed the class of "small-model file edits failing on minor indentation/EOL drift or silently rewriting Windows CRLF files to LF".
- Fixed the class of "tool calls rejected outright on minor JSON formatting flaws or common parameter-name synonyms".
- Fixed the class of "Web UI local engine status probes getting intercepted when a system proxy is active".

### 🧱 Engineering

- Suite **866 green**, verified across double-run and mirrored environments (system proxy on + isolated home); 28 new regression pins, with the factory static prefill invariant still frozen.
- Live verification beyond stubs: real Desktop GUI + AI Studio dark/light dual-theme smoke passed; a real local 4B model in offline mode autonomously orchestrated a 3-step translate → image generation → TTS workflow and delivered verified media artifacts on disk.

**Install**

- Windows: download `Mingbird-v3.4.1-CN-Setup.exe` (Chinese) or `Mingbird-v3.4.1-EN-Setup.exe` (English) and run it. The installer is unsigned — Windows SmartScreen may warn; choose "More info" → "Run anyway".
- Linux (experimental): download `mingbird-v3.4.1-linux-x64.tar.gz`, extract, `sh install-unix.sh`, launch `~/.local/share/Mingbird/LocalAgent`.
- macOS (experimental): download `mingbird-v3.4.1-macos-arm64.tar.gz` (Intel: `mingbird-v3.4.1-macos-x64.tar.gz`), same steps.
- Requires Ollama or any OpenAI-compatible local server (LM Studio, llama.app, llama-server, vLLM all work) installed on that machine; optional local multimodal backends include ComfyUI, sd-server, A1111/Forge, Kokoro-FastAPI, Speaches, CosyVoice, LibreTranslate, and custom local endpoints.

Full changelog: [CHANGELOG.md](https://github.com/Mingbird/Mingbird-agent/blob/main/CHANGELOG.md)
