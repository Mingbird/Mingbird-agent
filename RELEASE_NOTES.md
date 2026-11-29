## 🇨🇳 中文

# 鸣鸟 v3.3.1

上下文工程版：小显存机器也能把上下文开得起来、用得住了。**窗口自动档**按模型真实 KV 布局与可用内存/显存精算安全窗口（新装默认自动；显式设置过的不被改写）；**大体积工具输出不再灌爆上下文**——源头按预算摘录、全文留在工作目录随时回捞；**压缩摘要结构化**（目标/决定/产物/教训/待办）并保留近期原文。本地拉起 Ollama 时默认开启 KV 缓存量化等显存优化。桌面 UI 不变。**763 项测试全绿**（736 + 27 新增，双跑验证）。

### ✨ 上线

- 一类"按机器内存自动定上下文窗口"的能力：默认 128K 窗口在 8GB 卡上会直接超内存；自动档按模型与机器实况定窗——小显存机器自动落到可用档位，大内存机器维持大窗口不回退。
- 一类"短上下文跑长任务"的上下文工程升级：超窗口的大输出在源头按预算摘录（头部+尾部+明确的重读/搜索指引），旧输出全文落盘工作目录、上下文只留指针，压缩摘要改为固定五段并按 token 预算保留近期原文——长任务不再"读到一半被压丢"。
- 本地拉起 Ollama 时自动带上 KV 缓存量化等显存优化默认（同窗口内存占用显著下降）；用户配置过的值一律不覆盖。

### 🔧 修复

- 修复一类"默认配置在小显存机器上跑不动/模型中途失忆"的问题：超预算的模型输出曾整段灌进上下文把窗口撑爆，模型随即开始幻觉；现在这类内容在源头就被收口。
- 修复一类"测试结果随运行机器状态波动"的问题（代理环境变量/端口竞态两处，均为套件内偶发翻车实锤）。

### 🧱 工程

- 测试套件 763 项全绿，双跑验证；新增 27 项回归钉。

**安装（Install）**

- Windows：下载 `Mingbird-v3.3.1-CN-Setup.exe`（中文）或 `Mingbird-v3.3.1-EN-Setup.exe`（英文），双击安装。安装包未签名，Windows 可能弹出 SmartScreen——点"更多信息"→"仍要运行"。
- Linux（实验性）：下载 `mingbird-v3.3.1-linux-x64.tar.gz`，解压后 `sh install-unix.sh`，启动 `~/.local/share/Mingbird/LocalAgent`。
- macOS（实验性）：下载 `mingbird-v3.3.1-macos-arm64.tar.gz`（Intel 机型用 `mingbird-v3.3.1-macos-x64.tar.gz`），同上。
- 需本机已装 Ollama 或任何 OpenAI 兼容本地服务（LM Studio、llama.app、llama-server、vLLM 均可）。

完整变更：[CHANGELOG_zh.md](https://github.com/Mingbird/Mingbird-agent/blob/main/CHANGELOG_zh.md)

---

## 🇬🇧 English

# Mingbird v3.3.1

The context-engineering release: small-VRAM machines can now open a context window that actually works. An **auto window tier** sizes the context from the model's real KV layout and your free VRAM/RAM (default for new installs; explicit settings are never overridden); **oversized tool output no longer floods the context** — source-level excerpts with the full content kept on disk behind a pointer; **compaction summaries are structured** (goal / decided / artifacts / lessons / next) and recent turns stay raw. Spawning Ollama now enables KV-cache quantization and other memory defaults. Desktop UI unchanged. **763 tests green** (736 + 27 new, double-run verified).

### ✨ Added

- The class of "pick the context window by the machine's memory": the 128K default overflows an 8 GB card outright; auto sizes the window from the model and the machine — small cards land on a usable tier, big-memory machines keep their large window.
- The class of "long tasks on a short context": oversized output is excerpted at the source (head + tail + explicit re-read/search guidance), old output lands on disk with a pointer, summaries become a fixed five-section form and recent turns stay raw — no more losing mid-task state to compaction.
- KV-cache quantization and other memory defaults apply when Mingbird spawns Ollama (same window, markedly less memory); anything the user configured is never overwritten.

### 🔧 Fixed

- Fixed the class of "default config dies on small-VRAM machines / the model loses its memory mid-task": oversized model output used to be ingested whole and blew up the window, after which the model hallucinated; such content is now contained at the source.
- Fixed the class of "test results depend on the machine they run on" (a proxy env var and a port race — both were real suite flakes).

### 🧱 Engineering

- Suite 763 green, double-run verified; 27 new regression pins.

**Install**

- Windows: download `Mingbird-v3.3.1-CN-Setup.exe` (Chinese) or `Mingbird-v3.3.1-EN-Setup.exe` (English) and run it. The installer is unsigned — Windows SmartScreen may warn; choose "More info" → "Run anyway".
- Linux (experimental): download `mingbird-v3.3.1-linux-x64.tar.gz`, extract, `sh install-unix.sh`, launch `~/.local/share/Mingbird/LocalAgent`.
- macOS (experimental): download `mingbird-v3.3.1-macos-arm64.tar.gz` (Intel: `mingbird-v3.3.1-macos-x64.tar.gz`), same steps.
- Requires Ollama or any OpenAI-compatible local server (LM Studio, llama.app, llama-server, vLLM all work) installed on that machine.

Full changelog: [CHANGELOG.md](https://github.com/Mingbird/Mingbird-agent/blob/main/CHANGELOG.md)
