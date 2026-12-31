## 🇨🇳 中文

# 鸣鸟 v3.4.2

本地工具调用推理回传修复版:修复了本地 OpenAI 兼容服务(如 `llama.cpp` 搭配开启思考的推理模型)在工具调用返回结果后丢失 `reasoning_content` 的问题(issue #9)。现在支持按需开启**回环限定**的推理内容回传——仅在当前任务内向同一回环端点的同一模型原样回传服务端单独返回的 `reasoning_content`,并严格排除正文行内 `<think>`、远端请求与全部本地落盘文件。**882 项测试全绿**(866 + 16 新增,双跑及镜像环境验证)。

### ✨ 上线

- **一类“本地回环按需回传工具调用推理内容”能力**:在 `config.json` 的 `local_backend` 中显式开启 `replay_reasoning` 后,同一回环端点与同一模型在工具调用轮间将保留服务端返回的 `reasoning_content`(流式与非流式均支持),任务结束后自动清回普通消息历史,不影响后续对话。

### 🔧 修复

- 修复一类“本地 OpenAI 兼容推理服务在工具调用返回后丢弃原始 `reasoning_content`”的问题(issue #9):保留原始字段的同时将其严格隔绝在会话文件、转录日志、检查点、摘要压缩与非回环/云端请求之外,并纳入上下文预算估算与压缩尾部配对保护;桌面设置面板在端点未变时自动保留该开关、更换端点时自动清除。

### 🧱 工程

- 测试套件 **882 项全绿**,双跑及镜像环境(系统代理开启 + 隔离配置目录)均验证通过;新增 16 项回归钉,出厂静态 prefill 不变式持续锁死。

### 🙏 致谢

- 感谢 @yonosomu 报告 issue #9、提供成对实测数据并直接贡献 PR #10 与全套回归测试!

**安装(Install)**

- Windows:下载 `Mingbird-v3.4.2-CN-Setup.exe`(中文)或 `Mingbird-v3.4.2-EN-Setup.exe`(英文),双击安装。安装包未签名,Windows 可能弹出 SmartScreen——点"更多信息"→"仍要运行"。
- Linux(实验性):下载 `mingbird-v3.4.2-linux-x64.tar.gz`,解压后 `sh install-unix.sh`,启动 `~/.local/share/Mingbird/LocalAgent`。
- macOS(实验性):下载 `mingbird-v3.4.2-macos-arm64.tar.gz`(Intel 机型用 `mingbird-v3.4.2-macos-x64.tar.gz`),同上。
- 需本机已装 Ollama 或任何 OpenAI 兼容本地服务(LM Studio、llama.app、llama-server、vLLM 均可)。

完整变更:[CHANGELOG_zh.md](https://github.com/Mingbird/Mingbird-agent/blob/main/CHANGELOG_zh.md)

---

## 🇬🇧 English

# Mingbird v3.4.2

Local tool-call reasoning replay release: fixes the drop of `reasoning_content` between tool calls on local OpenAI-compatible backends such as `llama.cpp` running thinking models (issue #9). An opt-in, **loopback-only** replay path now carries the server's explicit `reasoning_content` field across tool-result turns for the same local model and endpoint during the active task, while strictly keeping it out of inline `<think>` text, remote requests, and all persisted files. **882 tests green** (866 + 16 new, double-run and mirrored-environment verified).

### ✨ Added

- **The class of "loopback-only opt-in replay of tool-call reasoning"**: enabling `replay_reasoning` under `local_backend` in `config.json` preserves the server's separate `reasoning_content` field across tool calls (both streaming and non-streaming) for the same loopback endpoint and model within the current task, clearing back to plain messages once the task completes.

### 🔧 Fixed

- Fixed the class of "local OpenAI-compatible backends losing `reasoning_content` after a tool result" (issue #9): keeps transient reasoning structurally excluded from saved sessions, transcripts, checkpoints, compaction summaries, and cloud/non-loopback requests, while accounting for it in context-budget estimates and keeping kept tool results paired with their assistant call; desktop Settings preserves the opt-in when saving the same endpoint and drops it when switching endpoints.

### 🧱 Engineering

- Suite **882 green**, verified across double-run and mirrored environments (system proxy on + isolated home); 16 new regression pins, with the factory static prefill invariant still frozen.

### 🙏 Thanks

- Thanks to @yonosomu for reporting issue #9 with paired measurements and contributing PR #10 with full regression tests!

**Install**

- Windows: download `Mingbird-v3.4.2-CN-Setup.exe` (Chinese) or `Mingbird-v3.4.2-EN-Setup.exe` (English) and run it. The installer is unsigned — Windows SmartScreen may warn; choose "More info" → "Run anyway".
- Linux (experimental): download `mingbird-v3.4.2-linux-x64.tar.gz`, extract, `sh install-unix.sh`, launch `~/.local/share/Mingbird/LocalAgent`.
- macOS (experimental): download `mingbird-v3.4.2-macos-arm64.tar.gz` (Intel: `mingbird-v3.4.2-macos-x64.tar.gz`), same steps.
- Requires Ollama or any OpenAI-compatible local server (LM Studio, llama.app, llama-server, vLLM all work) installed on that machine.

Full changelog: [CHANGELOG.md](https://github.com/Mingbird/Mingbird-agent/blob/main/CHANGELOG.md)
