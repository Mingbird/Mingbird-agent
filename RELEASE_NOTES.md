## 🇨🇳 中文

# 鸣鸟 v3.3.2

思考深度版:开关与流式,云端和本地一样真实生效。**思考深度五档**(默认/关/低/中/高)按各后端实际认的字段写法下发,开关在 Ollama、OpenAI 兼容本地服务与云端端点上都真实生效;**云端模型真流式**——思考与回答增量实时上屏,与本地引擎体验一致;旧版开/关设置自动迁移。**794 项测试全绿**(763 + 31 新增,双跑验证)。

### ✨ 上线

- 一类"思考深度可控"的能力:五档选择菜单取代旧开/关开关。各家服务的思考字段写法不统一——写错的字段有的被静默忽略、有的直接报错——新实现按服务端方言逐级下发并记住命中写法,开关对所有引擎都真实生效;桌面版与网页版共用同一套档位设置。
- 一类"云端模型实时流式"的能力:思考与回答随到随上屏,工具调用与本地引擎完全一致(旧版云端路径憋到结尾一次性吐,看不到过程)。

### 🔧 修复

- 修复一类"云端思考开关实际不生效"的问题:旧版无条件下发的思考字段被常见自建服务端静默忽略(每轮思考照开),严格服务端还会把它当未知字段拒收报错;随五档改造一并移除,默认档如实跟随服务端默认。
- 修复一类"云端模式每个任务多一行引擎探测报错噪声"的问题:内存账本曾拿云端模型名去探本地不存在的权重;云端/OpenAI 兼容引擎现在直接跳过账本,本地模式定窗照常。

### 🧱 工程

- 测试套件 794 项全绿,双跑验证;新增 31 项回归钉。
- 实机验证超越桩:云端真 SSE 探针(思考增量逐帧到达)+ 双引擎完整 agent 实跑(云端/本地 × 任务/多轮对话/off 档)全部通过;顺带把三个读测试机真实配置的存量测试文件钉死(套件不再取决于机器是否启用云端)。

**安装(Install)**

- Windows:下载 `Mingbird-v3.3.2-CN-Setup.exe`(中文)或 `Mingbird-v3.3.2-EN-Setup.exe`(英文),双击安装。安装包未签名,Windows 可能弹出 SmartScreen——点"更多信息"→"仍要运行"。
- Linux(实验性):下载 `mingbird-v3.3.2-linux-x64.tar.gz`,解压后 `sh install-unix.sh`,启动 `~/.local/share/Mingbird/LocalAgent`。
- macOS(实验性):下载 `mingbird-v3.3.2-macos-arm64.tar.gz`(Intel 机型用 `mingbird-v3.3.2-macos-x64.tar.gz`),同上。
- 需本机已装 Ollama 或任何 OpenAI 兼容本地服务(LM Studio、llama.app、llama-server、vLLM 均可)。

完整变更:[CHANGELOG_zh.md](https://github.com/Mingbird/Mingbird-agent/blob/main/CHANGELOG_zh.md)

---

## 🇬🇧 English

# Mingbird v3.3.2

The thinking-depth release: the switch and the stream now actually take effect on the cloud side, same as local. **Five thinking levels** (default / off / low / medium / high) are delivered in whatever field spelling each backend honors, so the control works on Ollama, OpenAI-compatible local servers, and cloud endpoints alike; **cloud models stream for real** — thinking and answer deltas arrive on screen live, exactly like local engines; old on/off settings migrate automatically. **794 tests green** (763 + 31 new, double-run verified).

### ✨ Added

- The class of "choosing how deep the model thinks": a five-level picker replaces the old on/off toggle. Thinking fields are spelled differently across servers — a wrong spelling is silently ignored by some and rejected by others — so the new implementation walks a dialect ladder per server and remembers the spelling that lands; the control now genuinely works on every engine. Desktop and web UI share the same level setting.
- The class of "cloud models streaming live": thinking and answer deltas arrive as generated, with tool calls identical to local engines (the old cloud path buffered everything to the end — no visible process).

### 🔧 Fixed

- Fixed the class of "the cloud thinking switch never worked": the old unconditional thinking field was silently ignored by common self-hosted servers (thinking stayed on every turn) and rejected outright as an unknown field by strict ones; removed with the level rework — the default level now honestly follows the server default.
- Fixed the class of "one engine-probe error line per task in cloud mode": the memory ledger used to probe the local Ollama for weights that only exist behind a cloud model name; cloud and OpenAI-compatible engines now skip the ledger, while local window sizing works as before.

### 🧱 Engineering

- Suite 794 green, double-run verified; 31 new regression pins.
- Live verification beyond stubs: a real SSE probe on the cloud side (reasoning deltas arriving frame by frame) plus full agent runs on both engines (cloud/local × task/multi-turn/off-level) — all pass; three existing test files that read the machine's real config are now pinned (the suite no longer depends on whether the machine has cloud enabled).

**Install**

- Windows: download `Mingbird-v3.3.2-CN-Setup.exe` (Chinese) or `Mingbird-v3.3.2-EN-Setup.exe` (English) and run it. The installer is unsigned — Windows SmartScreen may warn; choose "More info" → "Run anyway".
- Linux (experimental): download `mingbird-v3.3.2-linux-x64.tar.gz`, extract, `sh install-unix.sh`, launch `~/.local/share/Mingbird/LocalAgent`.
- macOS (experimental): download `mingbird-v3.3.2-macos-arm64.tar.gz` (Intel: `mingbird-v3.3.2-macos-x64.tar.gz`), same steps.
- Requires Ollama or any OpenAI-compatible local server (LM Studio, llama.app, llama-server, vLLM all work) installed on that machine.

Full changelog: [CHANGELOG.md](https://github.com/Mingbird/Mingbird-agent/blob/main/CHANGELOG.md)