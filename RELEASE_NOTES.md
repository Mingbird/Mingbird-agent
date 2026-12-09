## 🇨🇳 中文

# 鸣鸟 v3.3.3

意图判定修复版:鸣鸟分不清"聊天"和"干活"的老毛病,这次从结构上解决。以前靠关键词一次猜对,猜错就把工具卸掉,模型只能回答"没有这个工具";现在判定只认正面证据,**两边都没证据的短句交给模型看着全套工具自己决定**,猜错也能自救。点名"调用工具"或"做一个…"一律按任务处理。**838 项测试全绿**(794 + 44 新增,双跑验证)。

### ✨ 上线

- 一类"短句不再被猜成聊天"的能力:既不像问句、也没带任务词的短句,过去一律当聊天处理并卸掉工具;现在给模型完整工具面,由它判断要不要动手——是闲聊就一轮答完,是任务就直接开工。
- 一类"意图判定可自救"的能力:判定从"闸门"变成"先验"。有问句或寒暄证据才走聊天模式,有任务证据才走任务模式,其余交给模型;判定错了不再导致"没有工具可用"。

### 🔧 修复

- 修复一类"要它做东西,它却说没有工具"的问题:用户点名调用工具、或"做一个…"这类产出请求,曾被判成聊天并把写入工具全部卸掉(本地和云端引擎都会触发)。
- 修复一类"工具给少了"的路由问题:带"网页/应用/游戏"这类目标词的任务,曾只拿到联网工具而拿不到建文件工具,比没识别出关键词时还少。

### 🧱 工程

- 测试套件 838 项全绿,双跑验证;新增 44 项回归钉。
- 用对照实验定案而非拍脑袋:两个模型(本地 4B、云端 35B)× 两组无关键词句子(闲聊、任务)真实实跑——闲聊全部一轮答完、零多余动作、平均十余秒;无关键词任务绝大多数直接交付文件。把闲聊简单改成任务模式的对照臂测出明显加戏,因此未采用,数据留档在变更日志。

### 🙏 致谢

- 感谢 @LeftOwlRight 报告 issue #8 并提供现场信息,本版修复由此而来。

**安装(Install)**

- Windows:下载 `Mingbird-v3.3.3-CN-Setup.exe`(中文)或 `Mingbird-v3.3.3-EN-Setup.exe`(英文),双击安装。安装包未签名,Windows 可能弹出 SmartScreen——点"更多信息"→"仍要运行"。
- Linux(实验性):下载 `mingbird-v3.3.3-linux-x64.tar.gz`,解压后 `sh install-unix.sh`,启动 `~/.local/share/Mingbird/LocalAgent`。
- macOS(实验性):下载 `mingbird-v3.3.3-macos-arm64.tar.gz`(Intel 机型用 `mingbird-v3.3.3-macos-x64.tar.gz`),同上。
- 需本机已装 Ollama 或任何 OpenAI 兼容本地服务(LM Studio、llama.app、llama-server、vLLM 均可)。

完整变更:[CHANGELOG_zh.md](https://github.com/Mingbird/Mingbird-agent/blob/main/CHANGELOG_zh.md)

---

## 🇬🇧 English

# Mingbird v3.3.3

The intent-detection release: the long-standing "is this chat or is this a task" weakness gets a structural fix. It used to guess once with keywords, and a wrong guess stripped the tools and left the model saying "I don't have that tool"; detection now trusts only positive evidence, and **a short sentence with no evidence either way is left to the model with the full tool surface in view** — a wrong guess is recoverable. An explicit "use tools" or a "make me a …" request is always a task. **838 tests green** (794 + 44 new, double-run verified).

### ✨ Added

- The class of "short sentences are no longer guessed into chat": a short line that is neither a question nor carries a task word used to be treated as chat with the tools removed; the model now sees the full tool surface and decides — chat ends in one turn, a task starts right away.
- The class of "intent detection that recovers": detection goes from gate to prior. Chat mode needs question/greeting evidence, task mode needs task evidence, everything else goes to the model; a wrong call no longer ends in "no tools available".

### 🔧 Fixed

- Fixed the class of "asked to make something, answered that it has no tools": an explicit tool request or a "make me a …" request was classified as chat and lost every writing tool (local and cloud engines alike).
- Fixed the class of "too few tools routed": tasks aimed at a web page / app / game used to get only the web tools and no file-creation tool — fewer than when no keyword matched at all.

### 🧱 Engineering

- Suite 838 green, double-run verified; 44 new regression pins.
- Settled by a controlled experiment rather than by guesswork: two models (local 4B, cloud 35B) × two keyword-free sentence groups (chit-chat, tasks), real agent runs — chit-chat all ended in one turn with zero extra actions at a ten-odd-second average; most keyword-free tasks delivered a file outright. The control arm that simply turned chit-chat into task mode showed clear over-acting and was therefore rejected; the data is on record in the changelog.

### 🙏 Thanks

- Thanks to @LeftOwlRight for reporting issue #8 with the details that led to this fix.

**Install**

- Windows: download `Mingbird-v3.3.3-CN-Setup.exe` (Chinese) or `Mingbird-v3.3.3-EN-Setup.exe` (English) and run it. The installer is unsigned — Windows SmartScreen may warn; choose "More info" → "Run anyway".
- Linux (experimental): download `mingbird-v3.3.3-linux-x64.tar.gz`, extract, `sh install-unix.sh`, launch `~/.local/share/Mingbird/LocalAgent`.
- macOS (experimental): download `mingbird-v3.3.3-macos-arm64.tar.gz` (Intel: `mingbird-v3.3.3-macos-x64.tar.gz`), same steps.
- Requires Ollama or any OpenAI-compatible local server (LM Studio, llama.app, llama-server, vLLM all work) installed on that machine.

Full changelog: [CHANGELOG.md](https://github.com/Mingbird/Mingbird-agent/blob/main/CHANGELOG.md)
