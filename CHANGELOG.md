# Changelog

## v3.4.2 (2026-12-31)

Local tool-call reasoning replay release (issue #9 / PR #10, contributed by @yonosomu) — fixes the loss of explicit `reasoning_content` across tool-result turns on local OpenAI-compatible servers (such as `llama.cpp` with thinking enabled), with strict loopback-only opt-in and structural isolation from persisted files and remote endpoints. **882 tests green** (866 + 16 new, double-run & mirrored-environment verified).

### ✨ Added
- **Loopback-only opt-in `reasoning_content` replay (`local_backend.replay_reasoning: true`)**: defaults to off; double-gated in both `appconfig.local_backend()` and `_call_openai_local()` by strict `replay_reasoning is True` and `appconfig.is_loopback_url(base_url)` (`127.0.0.1` / `localhost` / `::1`), bound to the exact `(base_url, model)` tuple.
- **Transient `_LocalToolTurn(dict)` wrapper**: stores `target` and `reasoning` as Python attributes rather than dict keys, so `json.dumps()` structurally excludes them from `.agent_state.json` checkpoints, `<session>.json`, `<session>.transcript.jsonl`, compaction summary payloads, and Ollama requests; `_end_tool_replay` strips wrappers back to plain `dict` on `agent_loop` exit so interactive sessions never leak reasoning into the next task.
- **Context-budget & compaction integration**: `_message_text_tokens` includes transient `reasoning` in `_estimate_messages_tokens` and `_tail_by_tokens`; `_tail_by_tokens` keeps a retained `tool` result paired with its preceding `_LocalToolTurn` assistant call; L1 compaction preserves `_LocalToolTurn` while L2/L3 summaries exclude reasoning.

### 🔧 Fixed
- **Dropped `reasoning_content` between tool calls on local OpenAI-compatible backends (issue #9)**: both `_openai_normalize_message` (non-streaming & JSON-body fallback) and `_openai_stream_sse` (streaming) now preserve the server's explicit `reasoning_content` field separately while keeping inline `<think>` text and the `reasoning` alias display-only; `_cloud_to_openai_messages(..., replay_to=...)` replays it only to the matching loopback endpoint and model (never to `_call_cloud` or remote servers).
- **Desktop Settings opt-in preservation (`agent_gui.py`)**: saving Settings on the same OpenAI-compatible endpoint preserves `"replay_reasoning": true`; switching to a different endpoint drops it automatically.

### 🧱 Engineering
- Suite **882 green**, double-run and mirrored-environment verified (system proxy on + isolated `MINGBIRD_HOME`); 16 new regression pins in `tests/test_issue9_tool_reasoning.py` (streaming / non-streaming / JSON fallback round-trip, loopback & strict-boolean gates, display-only exclusion, endpoint/model/cloud/ollama binding, L1/L2/L3 compaction & token accounting, and plain-answer replay reset); factory static prefill pin strictly unchanged at 1319.

## v3.4.1 (2026-12-31)

Local-harness deep upgrade & local multimodal AI hub — upgrades how 2–9B local models edit files, emit tool calls, and reuse local KV caches, and adds a unified multimodal service registry (`local_ai.py`) + **AI Studio** (Desktop GUI & Web UI) supporting both direct free-switching invocation and text-AI-as-brain workflow orchestration across locally deployed image, video, TTS, STT, translation, and custom AI services. **866 tests green** (838 + 28 new, double-run & mirrored-environment verified).

### ✨ Added
- **Local Multimodal AI Service Registry (`local_ai.py`)**: manages locally deployed services across 6 kinds (`image`, `video`, `tts`, `stt`, `translate`, `custom`) in `~/.ollama_agent/config.json` (`ai_services`), with 19 one-click presets covering ComfyUI (Flux / Wan2.2 / LTX / Hunyuan / custom workflows via `/prompt`+`/history`+`/view`+`/upload/image`), `sd-server` & OpenAI `/v1/images/generations`, A1111/Forge `/sdapi/v1/txt2img`, OpenAI `/v1/videos/generations` async polling, Kokoro-FastAPI / Speaches / CosyVoice / Fish-Speech TTS, Speaches / faster-whisper STT + bundled `builtin_sherpa`, LibreTranslate, DeepLX, local Ollama/OpenAI LLM translation, and custom HTTP JSON templates. All local requests route through `appconfig.local_open` (proxy-bypassing on loopback), API keys are redacted on public read paths, and offline mode (`is_service_allowed_offline`) permits loopback (`127.0.0.1`/`localhost`/`::1`) and `builtin_sherpa` while blocking remote URLs.
- **AI Studio (Desktop GUI + Web UI) — Direct Free-Switching Mode**: new `AI Studio` (`AI 工坊`) entry in both `agent_gui.py` (dual-theme tokenized Toplevel with PIL image preview & file opener) and `webui/static/index.html` (`<dialog id="studiodlg">` with inline `<img>`/`<audio>`/`<video>`/text preview via workspace-contained `/api/workspace_file`), offering instant service switching, direct execution, one-click handoff back to the chat brain, preset onboarding, ComfyUI workflow JSON picker, and live connectivity probing (`/api/ai_services`, `/api/ai_services/probe`, `/api/ai_services/run`).
- **Text-AI-as-Brain Multimodal Orchestration**: 7 on-demand tools (`list_ai_services`, `generate_image`, `generate_video`, `text_to_speech`, `speech_to_text`, `translate_text`, `call_ai_service`) under the `多模态` category (routed only when services are configured) plus the built-in `skills/multimodal_workflow.md` progressive-disclosure skill (18 built-in skills total). When no services are configured, zero extra tokens are injected and the factory static prefill stays strictly frozen at **1319**; when services are configured, a single dynamic line in `system_prompt()` informs the main agent (never child sandboxes) of available local AI capabilities.
- **4-Stage Fault-Tolerant `edit_file` (`_apply_smart_edit`)**: Stage 1 exact raw match (preserving literal `\n`/`\t`); Stage 2 CRLF/LF & escape fallback preserving authentic file line endings; Stage 3a trailing-whitespace and Stage 3b indentation-tolerant unique match with automatic relative re-indentation of `new` and explicit ambiguity rejection; Stage 4 high-confidence unique `difflib` block match (≥0.85 similarity with ≥0.08 uniqueness gap); on mismatch, reports the closest line-number excerpt so small models can immediately locate the right text.
- **Tool-Call Parsing, Parameter Resilience & KV Prefix Stability**: multi-block `<tool_call>` extraction via `re.findall`, XML `<function=name><parameter=k>v</parameter></function>` parsing for Qwen3/Llama-style local templates, JSON light-repair across text blocks and OpenAI native/SSE streams (with explicit syntax-repair rejection for unrecoverable `{"_raw": ...}` payloads), safe parameter-alias normalization (`file_path`→`path`, `old_string`→`old`, `cmd`→`command`, etc.), deterministic canonical ordering in `tools_for_categories` + sorted MCP tools for llama.cpp/Ollama/vLLM KV-cache prefix reuse, `cached_prompt_tokens` telemetry capture, and `search_files` case-insensitive / invalid-regex literal / `.mingbird/scratch` grep-first search.

### 🔧 Fixed
- **`edit_file` CRLF corruption & fragile exact matching**: `edit_file` previously read files with universal newlines (converting Windows `\r\n` to `\n`) and failed abruptly on minor whitespace/indentation drift typical of 2B–9B models; it now reads with `newline=""` and preserves original line endings through multi-stage matching.
- **Web UI local status probes under system proxy**: `webui/server.py` `/api/status` local Ollama/OpenAI probes previously called `urllib.request.urlopen` directly instead of `appconfig.local_open`, causing false offline status when a system proxy intercepted loopback traffic; now converged onto `appconfig.local_open`.

### 🧱 Engineering
- Suite **866 green**, double-run and mirrored-environment verified (system proxy on + isolated `MINGBIRD_HOME`); 28 new regression pins (`tests/test_v341_harness.py` 17 + `tests/test_v341_local_ai.py` 11), factory prefill pin strictly unchanged at 1319.
- Live verification beyond stubs: real Tk GUI + AI Studio dark/light dual-theme smoke passed; real local `qwen3.5:4b` (Ollama, `offline_mode=True`) autonomously orchestrated a 3-step multimodal workflow (translate → image generation → TTS audio) in 56.3s and wrote verified PNG/MP3 outputs to disk.

## v3.3.3 (2026-12-09)

Intent-detection fix — from issue #8: "use tools, make me an SVG of a pelican riding a bicycle" was classified as chat, the tools were stripped, and the model could only answer "I don't have a file-writing tool". This release changes the chat-vs-task split from **guessing right once with keywords** to **being recoverable when the guess is wrong**: detection trusts only positive evidence, and a short sentence with no evidence either way is left to the model with the full tool surface in view. **838 tests green** (794 + 44 new, double-run verified).

### ✨ Added
- **Soft-task mode (a third path for evidence-free short input)**: a short sentence (≤40 chars) that is neither a question/greeting nor carries a task word / artifact / "use tools" used to be treated as chat — chat prompt, every producing tool removed, and no way for the model to recover within the turn when the guess was wrong. It now gets the task prompt plus the broad default tool surface (files / code / web), and the model decides whether to act; a plain-text answer before any tool call counts as "answered" and ends the turn without the Continue push; a finish before any tool call is treated as conversation-delivered (finish gates exempt), and the gates come back once the model has acted.
- **Three-way intent reason** `_intent_reason`: "task" = task evidence, "qa" = question/greeting evidence, "fallback" = no evidence on either side; `_is_qa` keeps its outward answer, soft-task is decided separately in `agent_loop`.

### 🔧 Fixed
- The class of "short task sentences classified as chat and answered with no tools" (issue #8; backend-independent, local engines hit it too): (1) an explicit tool request ("调用工具 / 使用工具 / use your tools") is a task; (2) a making verb plus an artifact noun ("做一个svg / 做个logo / 做个ppt") is a task — "做个自我介绍 / 说个笑话" carry no artifact noun and stay chat; true interrogatives in the sentence ("如何使用工具 / 怎么做一个网站") keep the chat verdict, while "吗 / 能否" are polite request forms, not questions; (3) ASCII artifact nouns get their own adjacency test (the generic `_hint_hit` `\b` sees no word boundary in "的svg").
- The class of "a partial keyword hit is narrower than no hit" in tool routing: "帮我做个网页版贪吃蛇" matched only "网页" → web category alone, no `create_file` in the offered set; build-a-site / build-an-app targets (网页版 / 网站 / app / 小程序 / 游戏 …) now add the file and code categories.
- The class of "chit-chat in task mode gets re-answered under the Continue push" (measured in this release's experiment, recorded here): why it is not the default — `AGENT_INTENT_SHORT=task` reproduces that control arm.

### 🧱 Engineering
- Suite 838 green, double-run verified; 44 new pins (three-way truth table / positive and negative cases for tool requests and make requests / soft-mode selection incl. child-agent and in-progress-session exclusion / loop behavior: one-turn text ending, normal continuation once the model acts, direct finish accepted, gates restored after acting, broad tool surface, switch back to plain task, positive chat still uses chat mode / routing not narrower than the broad default / full-loop replay of the issue sentence).
- Decisive experiment on record (qwen3.5:4b local + qwen4-35b-a3b cloud; each 18 keyword-free chit-chat lines + 10 keyword-free task lines, real agent runs):
  - chit-chat forced into task mode: the 4B answered in text every turn and was pushed by Continue to re-phrase — 33 turns / 270 s for one line before the repeat guard stopped it → flipping the default is not viable, which is what settled soft-task mode;
  - chit-chat × soft-task: 4B 18/18, 35B 18/18 end in one turn, zero producing calls, zero files, 11 s / 12 s average (legacy chat mode: 16 s);
  - keyword-free tasks ("来个贪吃蛇 / 整一个计算器 / 来一份会议纪要模板" …) × soft-task: 4B 8/10, 35B 9/10 deliver a file, the rest answer in text, zero timeouts, zero "no such tool"; the same lines are all classified as chat on v3.3.2.

## v3.3.2 (2026-12-09)

Thinking-depth release — from a live session with the reporter's own Strata server: the thinking control was a binary switch whose cloud-side spelling was silently ignored, and cloud models never streamed. Tests: **794 green** (763 + 31 new, double-run verified).

### ✨ Added
- **Thinking depth levels (default / off / low / medium / high)**: the toolbar toggle becomes a five-level picker (desktop + webui; shared prefs migrate old on/off automatically — explicit "on" → high, which is wire-identical to the old `think:true` on Ollama). One canonical level, per-backend spelling: Ollama gets the top-level `think` boolean it actually honors (measured on 0.35.1: `chat_template_kwargs`/options/top-level `reasoning_effort` are all silently dropped there, and `think:"high"` as a string is accepted but indistinguishable from `true` — so low/medium/high collapse to on, honestly); OpenAI-compatible endpoints (cloud + local) get a dialect ladder — `reasoning_effort` → `chat_template_kwargs.enable_thinking` → top-level `enable_thinking` → send nothing — walked only on 400/422 whose error names a thinking field, with the winning spelling cached per endpoint and a one-line honest note when everything is rejected. Measured on the reporter's server: effort off/low/medium → 0/54/182 reasoning chars; top-level `enable_thinking:false` → silently ignored (277 chars of thinking anyway).
- **True streaming for cloud models**: cloud calls request SSE and deliver thinking/answer deltas as they arrive — the GUI shows them live exactly like local engines (the old path buffered the whole response, then dumped it at once). The SSE consumer is shared with the local OpenAI-compatible path (single implementation): inline-`<think>` splitting, tool arguments torn across deltas reassembled by index, usage capture, and a JSON-body fallback guard for servers that ignore `stream:true`.

### 🔧 Fixed
- **`[ctx-ledger] 跳过: HTTPError 404` noise on every task in cloud mode** (reporter's live report): the GUI passes the cloud model name down, and the ledger probed the local Ollama for weights that don't exist there. Cloud and OpenAI-compatible engines now skip the ledger up front — measured: zero noise lines, while local-mode ledger still runs and re-binds as designed (observed both a hold at 128K and an AUTO downgrade to 8K under memory pressure).
- **The cloud thinking switch never worked**: v1.8.0's unconditional top-level `enable_thinking:false` is silently ignored by Strata-style servers (thinking stayed on every turn) and rejected with 400 by strict OpenAI-style servers. Removed with the level rework — the default level now sends no thinking field at all, following the server default (the same philosophy that removed the hidden "thinking off" default in v1.7.0).

### 🧱 Engineering
- 794 green, double-run; 31 new pins (level truth table incl. legacy "1"/"0" mapping / Ollama payload per level / ladder shapes + cache-first ordering + 400-walk + unrelated-400-never-walks + degraded-with-note / cloud streaming: incremental callbacks, torn tool args, inline-think split, JSON fallback / ledger engine-skip ×2 / GUI+webui prefs migration ×2 / source pins).
- Suite hermeticity: three existing files read the machine's real `config.json` — with cloud enabled on the dev machine they took the cloud branch (confirmed by running: failures standalone, partially masked in full-run order). Engine config is now pinned in `test_guards` / `test_sampling_three_state` / `test_ctx_ledger`.
- Live verification beyond stubs: real Strata SSE probe (118 reasoning deltas, first at 2.1s) + full agent runs on both engines — cloud task / multi-turn / off-level, and local qwen3.5:4b task / multi-turn / off-level (519 thinking frames streamed at default level; 0 frames at off). gemma4:e2b is no longer installed on this machine; qwen3.5:4b (the other v3.3.1 baseline) stood in as the local small-model arm.

## v3.3.1 (2026-11-29)

Context-engineering release — the main line for "local small models don't have the memory for a big context": **a VRAM ledger that picks the window, pointerized tool output, and structured compaction**. Tests: **763 green** (736 + 27 new, double-run verified).

### ✨ Added
- **Context-window VRAM ledger (AUTO)**: reads the model's real KV layout from `/api/show` (per-layer patterns for hybrid-SWA architectures — the dense formula is 7x off on gemma4, paper math is not trustworthy; calibrated on this machine: qwen3.5:4b KV 39.7 KiB/token, gemma4:e2b 10.1 KiB/token) and takes the budget from the runtime shape (CUDA = free VRAM via nvidia-smi; Vulkan/UMA = system RAM — size_vram=0 means the backend doesn't report, not that there is no GPU). AUTO picks a safe window: **floor 8192** (at 4K the factory prefill estimate alone is ~97% and the compaction ladder kept summarizing fresh tool results before the model ever read them — hallucinations; 4K is physically unusable), **ceiling 131072 — never above the default** (the ledger is a safety-downgrade mechanism; enlarging is an explicit choice). An explicit AGENT_CTX only gets an audit + warning, never overridden. The GUI gains an "auto" preference (default for new installs; existing prefs files untouched).
- **KV lifecycle defaults when spawning Ollama**: `OLLAMA_FLASH_ATTENTION=1` + `OLLAMA_KV_CACHE_TYPE=q8_0` (measured 38% KV saving at 32K on Vulkan UMA via size deltas; q4_0 has real quality risk and stays off) + `OLLAMA_NUM_PARALLEL=1` (parallelism inflates n_ctx N-fold); values the user set in any config layer win (setdefault). Needs Ollama ≥0.12.5 (KV-quant mid-run stall fix).
- **Pointerized tool output (L1 fallback + source-level microcompact)**: compaction no longer destroys old tool output at 120 chars — full content lands in the workdir's `.mingbird/scratch/` with a pointer the model can re-read via read_file; read_file output points back at the **source file** (two explicit paths: ranged re-read / scripted search — no copy, so a small model can't re-ingest the whole file and blow up again); `run_tool` exit caps every tool result at ~30% of the window (head 65% + tail 35% excerpt + guidance) — the model never receives a full dump that would overflow the context. L1 keep-tail widened from 2 to 4 messages.
- **Structured compaction summaries**: L2/L3 summaries go from "one ≤150-char paragraph" to a fixed five-section checklist (goal / decided / artifacts / lessons / next — the 2B-model adaptation of Claude Code's nine sections; the next-step section may only quote, to stop small models inventing tasks); keep-tail reserves recent raw turns by token budget (L2 1200 / L3 800) instead of fixed counts.

### 🔧 Fixed
- Fixed the class of "default config doesn't run on small-VRAM machines": the 131072 default window overflows an 8 GB card outright (qwen3.5:4b@128K footprint ≈ 8.1 GB measured); with AUTO the 8 GB card lands at 8–16K and a 32 GB UMA box keeps 128K.
- Machine-state dependence removed from the suite: the loopback-proxy reproduction is now hermetic (build_opener instances isolate global-state pollution; the sink stays bound to prevent port-rebind races — both were real suite flakes); compaction tests pin scratch writes to tmp_path (they wrote scratch into the repo cwd — confirmed pollution).

### 🧱 Engineering
- 763 green, double-run; 27 new pins (KV-layout formulas ×3 shapes / AUTO pick & ceiling / explicit-never-overridden / child-sandbox skip / L1 pointerization replay / source cap ×4 scenarios / five-section prompt pin / GUI auto wiring).
- Decisive experiment on file (90KB deep-needle file @8K, old/new × two models): qwen3.5:4b passes in both arms (the model's own tool competence); gemma4:e2b fails in both (2B floor) — but the new-code arm at least performs real retrieval while the old arm hallucinated outright (claimed a color for a record it never saw). The harness margin shows on weaker models and tighter windows, consistent with the ladder paper's "harness effect = progress effect".

## v3.1.12 (2026-11-19)

Proxy isolation fix — from issue #7 (Win11 with a system proxy): with a system proxy on (Clash/v2rayN etc.), every local-inference request (liveness probe, model list, chat) got swallowed by the proxy — a running Ollama was still reported as "not started" while netstat showed the listener. Tests: **730 green** (726 + 4 new).

### 🔧 Fixes
- **Local inference traffic bypasses the system proxy**: urllib honors the system proxy by default and loopback hosts are not exempt — `proxy_bypass("127.0.0.1")` measures False. New `appconfig.local_open`: connects directly when the target is a loopback host AND a proxy source actually exists (env vars or the OS registry); everything else (proxy-free environments, cloud calls, custom remote endpoints) keeps the previous behavior. 16 call sites converge (ensure_ollama probes, /api/show, /api/chat, OpenAI-compatible /chat/completions, GUI model list and status light); the cloud provider still follows the proxy by design.
- **Settings endpoint display**: with the engine set to Ollama, the endpoint field used to pre-fill the LM Studio default (1234/v1), reading as "settings weren't saved" — it now shows the real Ollama API address, follows engine switches, and keeps the current value under "custom OpenAI-compatible" (a port edit is all it takes).

### 🧱 Engineering
- The pytest run is independent of the machine's proxy state: `tests/conftest.py` pins the proxy gate (a rename fails loudly instead of silently disarming), the decisive "bypass under proxy" tests opt back in explicitly, and the full suite passes 730 green in both proxy-on and proxy-off environments.

## v3.1.11 (2026-11-11)

Replies follow the user's language — from a live session: on a Chinese-locale machine, an English "hello" was answered in Chinese (the QA prompt is Chinese-only, and the only language switch followed the UI locale). Tests: **726 green** (719 + 7 new).

### 🔧 Fixes
- **Three-tier reply-language detection**: unique-script ranges decide outright (Chinese/Japanese/Korean/Greek/Hebrew/Thai — deterministic, zero deps) → greeting/courtesy whole-message exact match (~55 keys, case and diacritics normalized) → fastText language ID (a 938KB model shipped in the package, offline, 176 languages, sentence-level only, accepted at confidence ≥ 0.9). When detection is confident the system prompt names the reply language; otherwise nothing is injected — the bilingual prompt's "reply in the user's language" line carries it. Statistical ID is blind on bare words ("hello" measures 0.39) and mislabels sentences (a German sentence scored en=0.81), so bare words go to the closed table and only sentences go to fastText.
- **The QA prompt is now bilingual**: removes single-prompt-language bias (flagship model, 8-language probe, all correct).
- **Task-mode process text follows the task language**: an English task no longer gets English deliverables with Chinese status chatter.
- **The factory prefill pin stays at 1319**: the reply-language line is dynamic (platform-block precedent), nothing is injected when detection is unsure, and language features no longer grow the static face.
- Packaging: the model ships in `_internal/model/`, license CC BY-SA 3.0 recorded in LICENSE-DATA; macOS ARM64 has no cp312 wheel, CI installs non-fatally and the runtime degrades gracefully (the first two tiers keep working).

## v3.1.10 (2026-11-11)

Intent-safety fix from a live session: v3.1.9's per-task language feature appended an instruction to every task text, and the appended word for "write" hit the task-hint list — so a bare greeting ("你好") was classified as a task and ran the full machinery (tool loop, plan, 60+ transcript rows) until the user stopped it. Tests: **717 green**.

### 🔧 Fixes
- **The language pin is removed; user text stays untouched**: intent detection must see the user's message as-is. Any harness-appended content competes with it — this is now a regression pin (`tests/test_artifact_quality.py`): a greeting classifies as chat, a real task still classifies as a task, and the old poisoned input is pinned as the reason.
- **Deliverable language is a static system line**: "deliverable files follow the task instruction's language" — no per-task classifier. The old classifier was zh/en binary, which is wrong for users in every other language; the line treats all languages the same.
- Prefill no-change assertion updated 1250 → 1319 (+69 estimated tokens for the static line; the pin exists to force exactly this kind of conscious review).

## v3.1.9 (2026-11-10)

Robustness release from small-model regression reports: an unlock-and-rewall loop (v3.1.8 regression), a period-2 read loop invisible to the adjacent-only detectors, a harness state file overwritten by the model (whole run crashed), and an escape route cut off by truncation. Tests: **717 green** (697 + 20 new).

### 🔧 Fixes
- **The disabled-tool refusal leads somewhere real**: no more `enable_tools` recommendation. The escape is `create_file` for document-type deliverables (most deliverables are documents) and a rewritten rerun for what a script must compute — the anti-hand-writing rule stays. The plan/files snapshot is back in the refusal so the model can re-orient.
- **`enable_tools` unlock actually revives the tool**: the anti-loop disable removes the tool from the surface, but unlock only cleared the disabled set — a disabled core tool could never come back, and the `(none)` receipt hid it. Unlock now re-assembles the tool and says so ("已解除禁用并恢复可用"); unlocks are capped at 2 per tool per task, and further attempts are refused with the `create_file` pointer.
- **Read loops are caught and banned by signature, not by path**: a 12-call window over read-only tools trips when the same read repeats 6 times, or two reads alternate across 10+ calls — adjacent-only detectors could never see an A→B→A→B cycle (one 0.8B run read a single file 158 times). The offending signatures are banned for the task: re-reading the same segment is refused, while a NEW range or a different file reads normally — that is progress, and re-reading a segment squeezed out by compaction is legitimate. Volume and past-the-end ladders stay path-level on purpose (they accumulate per path; signature bans there would be defeated by shifting the range one line).
- **The crawl-guard ladder ends in a hard stop**: after budget exhaustion the first two throttled reads still return content, the 3rd/4th refuse, the 5th bans the path — the old never-refuse contract gave a stuck model no failure signal at all. Past-the-end reads now say "the file has N lines, start_line is past it" instead of returning an empty chunk with contradictory metadata; three in a row ban the path.
- **todo.json can no longer crash the run**: the model once overwrote the harness plan file as if it were a deliverable; `load_todo` now normalizes every shape to list[dict] (dict with `tasks/items/plan/steps` keys, string items, `{name, status}` entries; garbage → empty, never an exception), and writing `todo.json`/`.agent_state.json` via `create_file`/`append_file`/`edit_file` is refused with a pointer to the todo tool.
- **Escape routes survive truncation**: the disabled-tool refusal now leads with the two routes inside the first 120 characters — context compaction truncates old tool messages at 120, and the progress snapshot used to cut the routes off entirely ("下一步二选一:" followed by nothing). The snapshot stays, moved to the end.
- **Unattended path denials offer the write route**: `create_file(path="相对文件名")` — not just reads.

### ✨ Notes
- Scripted end-to-end replays pin both loops (`tests/test_antiloop_escape.py`, `tests/test_read_loop_guard.py`): a stub model repeats a refused command or alternates two reads until the guard trips, then escapes to `create_file` and finishes — well under the iteration budget. Legal patterns are pinned too: sequential reading of distinct ranges, and rerunning a test command between edits, never trip the guards.

## v3.1.8 (2026-11-09)

Artifact-quality fixes: three gate gaps closed so that a refused model has something to do, and a finished run cannot deliver files no program can read. Tests: **697 green** (687 + 10 new).

### 🔧 Fixes
- **Disabled compute tools get a real way forward**: when the anti-loop guard disables `run_bash`/`run_python`, the refusal now says "rewrite the code and rerun, or `enable_tools` to unlock" — the old blanket advice to "write the deliverable with `create_file`" read, for a compute task, as an instruction to hand-write results a script should have computed. All three refusal sites (tool reply, third-strike hint, hard-reset tail) now share one message builder, and `enable_tools` is only promised when the tool is actually disabled (not merely unassembled).
- **Unattended path denials state the workdir and alternatives**: the refusal now includes the real working directory and the relative-path replacements (`list_dir(path=".")`, `read_file(path="相对路径")`), so a refused model has something to do instead of retrying the same out-of-bounds path.
- **The finish gate checks content, not just existence**: deliverables named `*.json` must parse before finish is accepted — two concatenated JSON objects (or any other unparseable file) is bounced back with "regenerate with a script, don't hand-write". Harness-owned files (`todo.json`, `.agent_state.json`, `score.json`) are exempt, `.jsonl`/`.csv` are not checked, the gate gives up after 2 refusals to avoid deadlock, and `AGENT_CONTENT_GATE=0` turns it off.
- **Deliverable language follows the task, not the UI**: the task text is classified once at start (CJK ratio); an English task gets an English-deliverables instruction and a Chinese task a Chinese one, regardless of the interface language — `AGENT_LANG` keeps governing the system prompt and session titles, but it no longer decides the language of the files the model writes.

## v3.1.7 (2026-11-05)

Tool-availability fixes from a user report: in chat, tools the model could see were refused as "unavailable"; the same gate also left a few ways around the offline guarantee. Root cause: execution validated against the session tool registry instead of the tools actually offered that turn. Tests: **687 green** (672 + 15 new).

### 🔧 Fixes
- **Chat-mode web search and page fetch work again**: the dispatch gate now validates against the tools offered this turn, plus anything `enable_tools` unlocked in the same turn.
- **Offline mode is enforced at the tool bodies**: `web_search`, `web_search_multi`, `batch_tools` and `web_fetch` each return a clear message while offline, so a call that bypasses assembly cannot reach the network.
- **Remote (HTTP) MCP servers are not probed or called while offline**: neither the manifest refresh nor `mcp_call` reaches them.
- **Offline refusals no longer feed the anti-loop ladder**: a configuration state no longer escalates to a context hard reset.
- **The gate stays narrow**: only online tools must be offered this turn; other tools keep the registry semantics, since the chat finishing path (`finish`) is not part of the chat offer list.

### ✨ Notes
- Chat and task mode stay different by design: chat is a read-only subset, task mode assembles by category. The rule now is simple — what the model can see it may call, and what it cannot see but could egress is refused.

## v3.1.6 (2026-11-05)

Ecosystem-compatibility + debt-repayment release. The compaction window guard closes a real defect found in a 611-cell campaign log; the rest plugs Mingbird into the 2026 agent-ecosystem conventions (SKILL.md, AGENTS.md) and pays down its two oldest self-inflicted taxes: per-call MCP spawns and silent tool-argument failures. Tests: **672 green** (642 + 30 new).

### 🔧 Fixes
- **Compaction can no longer outgrow its own window**: the L2/L3 summary payload had a per-message 400-char cap but no total cap, so a long session's own compaction request could be rejected by the server for exceeding the window (8–13K-token requests in campaign logs) — and the failure was invisible. The payload is now capped at min(CTX_BUDGET, 32768)×0.75 estimated tokens with tail-keeping (recent decisions and artifact names survive; a visible `[更早的消息已省略]` marker is added when trimming).
- **Compaction failure degrades instead of pretending**: a failed summary call previously returned the history unchanged while the ladder consumed the attempt — "compacted but identical", invisible until the main request itself blew the window. It now falls back to L1 mechanical truncation: context always actually shrinks and the run can continue.
- **Malformed tool arguments are repaired or rejected — never silently emptied**: the old `except: args={}` path ran tools with empty arguments and surfaced confusing KeyErrors. The new normalization layer strips leaked `<think>` blocks, extracts the balanced JSON object, fixes trailing commas / Python `True|False|None` literals / single-quoted strings, and on unrepairable input refuses execution and tells the model exactly what was wrong.

### ✨ Additions
- **MCP resident broker**: stdio MCP servers spawn and handshake once per task instead of once per call (1.7–5.7s saved per call); `tools/list` is cached in-session and manifest refreshes reuse live sessions instead of respawning. Any broker failure automatically falls back to the previous per-call path; `AGENT_MCP_BROKER=0` disables the broker entirely.
- **AGENTS.md / CLAUDE.md project instructions** are injected into the system prompt (workdir file; AGENTS.md preferred over CLAUDE.md; 3000-char budget, tail-kept).
- **agentskills.io SKILL.md folder skills** are discovered alongside legacy flat skills: the skill list shows only name+description (progressive disclosure), loading strips the frontmatter, and lookup accepts both directory names and frontmatter names — SKILL.md-format skill folders from the Claude Code / Codex / Cursor ecosystems are readable directly.
- **winget manifest tooling** (`packaging/winget/` template + `scripts/make_winget_manifest.py`): fills version and SHA-256 from built installers; winget-pkgs submission itself is manual.

## v3.1.4 (2026-10-22)

Conversation-hygiene release from a real 6-minute session post-mortem (a "describe your capabilities" ask cascaded into junk files and a misleading rejection). All fixes are class-level, not scenario-level. Tests: **642 green** (631 + 11 new).

### 🔧 Fixes
- **Follow-up messages no longer vanish from the transcript**: the resume cursor was initialized to `len(messages)`, silently swallowing the `--append` user message of every follow-up run (incident session: context 33 vs transcript 30). The cursor now counts the transcript file's actual lines — a derived fact source's cursor must come from the fact source itself. Compacted resumes (transcript longer than context) keep their full history.
- **Harness-note prefix invariant enforced**: ⏱ budget nudges, `提示:` teaching notes, failure-redirect hints and the resume note carried no listed prefix — once the self-check gate started using the *last* real user input, a budget nudge could be re-injected as the "original instruction". Hints are now ⚠️-prefixed and the prefix list covers every injection.
- **Delivery self-check reads the instruction being answered** — the last real user input, not the conversation's first message (which re-injected "你好" as the task while the actual ask was lost).
- **Fake-finish gate: QA sessions exempt + a substantive summary counts as delivery** — an explanatory finish carrying its answer in the summary was previously rejected and pushed into creating files. Benchmark note: main arms ran under the old gate semantics; future protocol runs should record the harness version.
- **Rejections no longer carry success semantics**: all six finish gates appended the finish tool result — containing `[TASK_COMPLETE]` — after rejecting it, feeding the model contradictory signals and marking the session meta `done` mid-run. Rejections/deferrals now append neutral results.
- **Test-run gate exempts QA**: a chat finishing in a workdir that happens to contain `test_*.py` no longer runs the test suite to let a greeting end.
- **"Tool unavailable" ≠ "anti-loop punishment"**: calling a tool outside the loaded list (hallucinated name, or real but not loaded this run) gets its own truthful wording instead of the misleading "disabled by repeat-call protection".
- **`MAX ITERATIONS` only prints when the 200 turns are actually exhausted** (for/else); a normal chat ending is not an exhaustion.

## v3.1.3 (2026-10-22)

Compaction-runner fix from live Ollama logs. Tests: **631 green** (628 + 3 new).

### 🔧 Fixes
- **L2/L3 compaction no longer spawns a second model instance**: the summarization call pinned `num_ctx=8000` (a v1.4.0 leftover), while the main loop runs at the conversation's context budget. Ollama keeps one runner per (model, options) — different `num_ctx` means a second llama-server load of the same model on every compaction, with eviction ping-pong on memory-tight setups (log signature: `predicted_num_ctx=8000` and the main budget alternating). The summary now rides the resident runner at the main context, which also stops Ollama from silently left-truncating long summary inputs at 8K.
- **Compaction failures are no longer silent**: a failed summary call returned the messages unchanged but the caller had already consumed the compaction ladder (`_compact_lvl` only rises) — exactly the "context over budget but compaction never fires" failure shape. Failures now print the layer and reason.

## v3.1.2 (2026-10-21)

Audit-fix release from a source review of v3.1.1. Tests: **628 green** (625 + 3 new).

### 🔧 Fixes
- **Parallel dispatch could never be enabled from `config.json`**: `load_config()` only copies keys that exist in `DEFAULTS`, and no `parallel` key was there — a hand-written `parallel` section was silently dropped, and no environment variable maps to `enabled` either. `DEFAULTS` now carries the key, and a regression test pins the full `load_config → get_parallel_config` path. Runners that inject the config dict directly were unaffected.
- **`AGENT_UNATTENDED=1` is now a global deny**: every human-confirmation channel — including the `AGENT_STREAM` `@@ASK@@` pop-up branch — denies immediately instead of waiting 120 s for a human that was promised absent. Previously only the danger-class checks honored the flag.
- **Crawl guard counts bytes on both sides**: the budget is byte-based (2× file size) but consumption counted characters, giving CJK files roughly 3× the intended quota. Consumption is now UTF-8 bytes and the throttle note reads in bytes.
- **Docs — prefill pin wording** (README ×2, CONTRIBUTING): the pin is an estimated-token equality (1250 under the v2.1.4 CJK-calibrated estimator) that fails on any change — growth or shrinkage. The old "797 tokens / single byte" phrasing was stale on both counts.

## v3.1.1 (2026-10-21)

Platform-aware Mingbird — the model now knows which OS and shell it is working in, and every platform truth lives in one data-driven place. Tests: **625 green** (576 + 49 new).

### ✨ New
- **Platform profile module** (`platform_profile.py`): platform differences — prompt fragments, command mappings, subprocess environment, folder/editor openers — converge into a single source of truth instead of scattered `os.name` branches.
- **Platform block in the system prompt** (aider-style): every task now states the real platform, shell and command mapping — on Windows: cmd.exe, `dir`/`type`/`findstr`/`copy`, backslash paths; on macOS/Linux: `ls`/`cat`/`grep`, forward slashes. Small models writing `ls`/`grep` inside Windows cmd was a top failure class, and the platform truth was never stated before. Chat mode gets a one-line variant (platform + path separator). The static factory prompt is untouched, byte for byte — the prefill pin stays 1250.
- **Compact command output** (three states: auto / force on / force off): long command outputs are trimmed to the tail — `auto` triggers on the **context tier** (≤32K; the tier reflects the real budget, whatever the model size); the settings page offers Auto (≤32K) / On / Off, and `AGENT_SLIM_OUTPUT=1|0` overrides (set 0 to reproduce old benchmark data). Previously tied to model size (≤4B) only.

### 🔧 Fixes
- **Tool-argument type repair** (PydanticAI-style feedback): small models often pass numbers/booleans as strings (`index: "1"`, `done: "true"`) — now silently coerced per the tool schema; an unparseable string returns a structured error naming the parameter, the expected type and the received value so the model can self-correct. Non-scalar shapes pass through untouched (todo's batch `index` list keeps working).
- **Registry writes join the danger surface**: `reg add/delete/import` now goes through the same confirm-gate as `setx`/`schtasks` (read-only `reg query` untouched).

### 🎨 Desktop UI redesign
- **Conversation sidebar**: history lives in a persistent left rail grouped by today/yesterday/earlier, with instant search; click to switch. The old nav rail + separate history page are gone.
- **Plan entry**: the permanent right rail is gone. A `Plan 2/5` chip appears in the header only when a todo list exists; clicking it opens a 320px drawer with progress and the current item, and it disappears completely when collapsed.
- **Unified composer**: attachments, voice, language, workdir, task time limit and resume live in the bottom card; model/thinking/offline move into header pills. The two old toolbars are gone.
- **One visual token set**: new side/faint/soft/track/danger tokens, light/dark parity; borderless text surfaces, right-aligned user messages, tighter thinking/tool rows, Windows 11 caption colour follows the theme.
- Logs moved to an on-demand window; cross-session plan leakage, mid-run session switching, and stale queue output are fixed alongside.
- **DPI layout fix**: at 200% scaling, window/widget pixel sizes were half their intended visual width — the sidebar fit only ~8 characters and dialogs clipped their content. Pixel metrics now scale with the real DPI (fonts still take the point scale once), and the type scale was raised one step.
- **Web UI redesign**: the browser frontend now shares the desktop tokens and layout — conversation sidebar (Today/Yesterday/Earlier + search), header pills for model/thinking/online/plan, rounded composer, plan drawer, and themed settings/approval dialogs. Streaming buffers tokens and repaints once per frame instead of re-parsing markdown per token.

- **Mainstream input shortcuts**: Enter sends, Shift+Enter inserts a newline (Ctrl+Enter still sends); the web composer guards IME composition, so Enter while composing Chinese never mis-sends.
- **Conversation management**: right-click any conversation in the sidebar to **archive** (hidden from the list and search, files kept under `sessions/_archived`, move back to restore) or **delete** (confirm dialog, removes the full sidecar set). The current conversation cannot be archived/deleted while a task is running.

### ☁️ Cloud API & cross-platform
- **Cloud protocol in Settings**: Settings → Inference engine gains a **Cloud API** option (endpoint / API key / model) for any OpenAI-compatible service, mutually exclusive with local models. While a cloud model is active the offline toggle is disabled (cloud inference needs the network), the status bar reads "Online · cloud model", and the ☁ pill switches back at any time.
- **Cross-platform fonts and processes**: font families resolve per platform (Windows YaHei / macOS PingFang / Linux Noto CJK), Linux desktop locale is detected, and POSIX agent runs start in their own process group so Stop kills the whole tree (matching Windows `taskkill /T`).

## v2.1.5 (2026-10-13)

Fixes from issue #6 (bundled skills invisible in the Windows installer; reported by @LeftOwlRight). Tests: **576 green** (569 + 7 new).

### 🔧 Fixes
- **The skill list no longer shows 0 on the Windows installer**: PyInstaller's onedir layout puts bundled data under `_internal` (`sys._MEIPASS` at runtime), while the GUI scanned only the install-root `skills` folder and the user-home one — so the 17 bundled skills were invisible in installed builds. The agent itself could still load them (it resolves resources by module path, which lands inside `_internal`); only the display was broken, and that had been true of every installer since the skill list shipped. Frozen builds now scan the packaged resource directory first; source runs are unchanged.
- **Every directory the skill list shows is now actually loadable**: in installed builds the agent also honors a `skills` folder placed next to the EXE (priority: workspace > user home > EXE folder > built-in). The workaround of copying `_internal\skills` next to the EXE keeps working after the upgrade, and a skill dropped there is both displayed and loadable.
- 7 new tests (`tests/test_v215_skills_path.py`), including one that simulates an installed build against a real PyInstaller output tree and asserts the bundled skills get listed — guarding against "works from source, broken in the installer" regressions.

## v2.1.4 (2026-10-11)

Makes history conversations truly resumable — resuming an old chat used to hit context-overflow errors with compaction never firing, and the history you got back was the compacted, mutilated version. Tests: **569 green** (560 + 9 new).

### 🔧 Fixes
- **Resume no longer "explodes the context"**: three stacked root causes fixed — ① the token estimator systematically under-counted Chinese (1 char = 1 token; real tokenizers use 1.5–2), letting oversized requests through; ② overflow errors ("prompt is too long") landed in a retry-only path that never compacted, retrying to death; ③ the compaction level only ratcheted up, so a context that regrew after shrinking was never compacted again. Now: the estimator counts Chinese at 2 tokens/char (over-estimating = compacting early, which is safe); overflow-class errors immediately force an L3 compaction and retry; and compaction levels re-arm once the context falls back below 60%.
- **History restores completely**: compaction and hard resets used to rewrite the message list in place, and the rewritten (truncated/summarized) version was what got saved. A full transcript layer (`<session>.transcript.jsonl`) now appends every message as it happens — compaction only touches the model's working context; the GUI renders history from the transcript, and even a killed task leaves a complete record.
- **Guard against switching conversations mid-run**: clicking another conversation while a task runs would make the running task save its progress into the conversation you switched to. Switching is now blocked while a task runs — stop it or wait.

## v2.1.3 (2026-10-09)

Makes the model aware of its actual workspace — previously the only absolute path it could see was the home directory, which it often adopted as the workspace. Tests: **560 green** (552 + 8 new).

### 🔧 Fixes
- **The model is now told its actual workspace on every task**: the only absolute path in the static system prompt was the home directory (injected so models can save to Desktop etc.) — the workspace itself was never stated, so small models adopted the home directory as their workspace and refused to work elsewhere even when a different workspace was selected. The system prompt now appends "current working directory (all commands and relative paths run under it): <abs path>" dynamically per task; chat mode too. The static prefill is untouched, byte for byte.
- **The working directory is bound to the conversation**: session metadata records its workdir and the GUI restores it when you load a history conversation; a new chat still resets to the default directory (the workspace belongs to the conversation, not to global preferences).
### ✨ New
- **Context-window tiers up to 512K and 1M**: new local models ship native long context — the settings ladder is now 16K/32K/64K/128K/256K/512K/1M.

## v2.1.2 (2026-10-07)

Fixes from issue #4 (Windows installer, no pytest installed; reported by @teaorcoffee96). Tests: **552 green** (540 + 12 new).

### 🔧 Fixes
- **The test guard no longer assumes pytest exists**: the finish gate runs the suite itself when `test_*.py` is present; the old code ran `python -m pytest -q` unconditionally — on machines without pytest, `No module named pytest` (exit 1) was treated as "tests failed", and the hardcoded rejection sent small models into a spin trying to make pytest work. Now a three-step degradation: pytest → if the output/exit code shows the environment lacks it, fall back to `python -m unittest discover` (stdlib) → if even python is unavailable, skip the guard (cannot-verify ≠ tests-failed; the other gates still apply).
- **Verdicts read stdout + stderr merged** — the missing-module error goes to stderr, so the "precise failure" line was always empty.
- **The rejection names environment-appropriate alternatives and discloses the strike counter** ("no pytest? use `python -m unittest` or `python test_xxx.py`; rejection X of 3 — finish passes after the third"). The counter now only increments on an actual failed verdict.
- **A pytest timeout no longer crashes the harness** — the old code dereferenced the result object after a timeout (a fourth latent bug the report surfaced).
- **GUI think-marker click crash made argument-tolerant** (`_think_freeze` lambda raising `missing 1 required positional argument: 'e'`).

## v2.1.1 (2026-10-07)

First multi-engine release. Tests: **540 green** (514 + 26 new, incl. a release-face consistency pin that keeps the README version line honest).

### ✨ New
- **Local engines beyond Ollama** — any OpenAI-compatible local server can now be the backend: pick **LM Studio** (`:1234/v1`), **llama.app** — the official llama.cpp desktop app (`:9931/v1`), **llama-server** (`:8080/v1`) or a custom endpoint in Settings, with an optional API key. The OpenAI path does true SSE streaming, separates the thinking channel on servers without a reasoning parser (inline `<think>` tags are stripped live, even when torn across stream chunks), and assembles streamed tool calls incrementally. Model listing, the status light, self-healing and the WebUI follow the engine automatically. Ollama stays the default and keeps its exclusive extras (auto-start, keep-alive, the thinking tri-state); the consecutive-500 auto-restart remains Ollama-only, since we can't restart someone else's server from inside the agent.
- **Syntax leniency, widened to the documented repair set of small-model harnesses** — fenced ` ```json `/` ```tool ` blocks and `<tool_call>` tag shells wrapped around text-form tool calls are now stripped before the existing salvage chain parses them (bare JSON, function expressions and tokenizer placeholder quotes were already covered).
- **Output limit: 16K, 32K and Unlimited** join the settings dropdown. On Ollama, Unlimited maps to `num_predict: -1`; on OpenAI-compatible endpoints the `max_tokens` field is omitted entirely (negative values have no meaning there, so the server default applies).

## v2.0.3 (2026-10-07)

Fixes from the first external deep-dive bug report (issue #3 — Fedora/Podman, qwen3.5 2B/4B/9B; reported by @kinosho-ichigo). Tests: 508 green.

### 🔧 Fixes
- **Finish gates now tell the agent where the workspace is**: models guessed "the workspace" was the home directory or a hallucinated `/workspace`, wrote artifacts there, and looped forever against the artifact gate. Every finish-gate rejection now includes the absolute workspace path and a relative-path template.
- **The `.bak` safety net now covers in-place shell edits**: `sed -i`, `>`/`>>` redirection, `tee`, `cp`/`mv` etc. previously bypassed the backup entirely (only built-in edit tools backed up). Before a mutating command runs, every existing workspace file it names is snapshotted to `<file>.bak`, and the output notes the backup. README wording updated to match reality.
- **Read-only tasks can finish on their text**: a finish carrying a substantive answer no longer trips the no-artifact guard — analysis/explanation tasks (read → explain) complete on their content. Bare no-work finishes are still rejected, and the rejection now offers the text-delivery path.
- **`AGENT_LANG=en` forces English responses** (set automatically by the English GUI): the Chinese-first system prompt was causing Qwen models to mirror Chinese in English sessions. Default behavior unchanged.

### ✨ New
- **`AGENT_APITIMEOUT`** env knob (seconds, default 240) for the streaming-open timeout — heavily loaded boxes with large contexts could exceed it; non-stream calls already had 900 s.
- **Todo schema declares `index is 1-based`** (+5 prefill tokens, deliberately pinned): all three model sizes guessed 0-based first and burned turns.

## v2.0.2 (2026-10-07)

Two fixes from v2.0.1 feedback. Tests: 498 green.

### 🔧 Fixes
- **Finish became silent after gate rejections** — completion had no user-visible signal; you had to open the thinking blocks to learn the task had ended. Root cause was a long-standing GUI parser bug: the agent prints tool lines as `[7|+132s] ⚙ …`, but the parser's regex only accepted `[7] ⚙ …`, so tool cards — including the finish ✅ card — never rendered at all. The regex now accepts the real format (tool cards, assistant text and finish cards all render again); text attached to a finish call is printed; and a bare finish (empty summary, no text) triggers a framework backstop — one tool-free side call that makes the model hand the user a few closing sentences, shown on screen and archived into the session. Gate rejection messages now also demand a summary on the next finish.
- **Session naming is now fully programmatic**: new conversations are named after the first 15 characters of your first message plus a timestamp (e.g. `修复登录页面的问题_1007_2330`), computed the moment you hit send. The model-titled mechanism from v2.0.1 never fired reliably and has been removed entirely.

## v2.0.1 (2026-10-07)

Bug-fix release from day-one feedback on v2.0.0. Tests: **498 green** (489 + 9 new).

### 🔧 Fixes
- **No more console windows flashing during tasks**: the app ships as a windowed executable with no console of its own, so every console program it spawned (shell commands, taskkill, the pytest guard) got its own terminal window — dozens could flash by during a busy task. Every spawn site now passes `CREATE_NO_WINDOW`, and a source-scan test pins this so future spawn sites cannot regress. (The MCP client SDK already hid its own processes.)
- **Collapsed thinking blocks open again**: thinking text lived in a single global buffer that each new thinking block overwrote — after a task ended, clicking an old thinking marker did nothing, or expanded the *last* block's text at the wrong position. Each block now freezes into its own store with its own click binding, so blocks expand and collapse independently. Loading a saved session also renders its stored thinking as expandable markers (previously dropped entirely).
- **Long plans fully visible**: the todo panel was pinned to 8 lines no matter how tall the sidebar was (its inner frame only stretched horizontally), and Windows wheel events go to the focused widget — which a disabled panel never is, so hover-scrolling did nothing. The panel now fills the sidebar and wheel events route to it while the pointer is inside.

### ✨ New
- **Sessions get names**: after the first reply the model titles the conversation via one tiny side call (48-token budget, never enters the main context); the session list shows `title · chat_timestamp`. Titles persist in session metadata, survive stop/resume, resuming adopts the existing title instead of re-naming, and history search matches titles. Any failure falls back silently to the plain timestamp name.

## v2.0.0 (2026-10-06)

This release targets long-task performance: all five root causes sat in the
framework pipeline, none in the model.

### ⚡ Performance (fixing the stutter in long tasks)
- **Model residency (`keep_alive`)**: previously unset → Ollama's 5-minute default unloaded the model whenever one tool chain ran long, and the next turn paid a full 20 GB-class reload — tens of seconds to minutes of apparent death, recurring throughout a task. /api/chat now sends an explicit top-level `keep_alive` (default 30m, tunable via `AGENT_KEEPALIVE`); after the agent exits the model expires naturally instead of squatting memory.
- **MCP probing, three fixes**: (1) probes run in parallel (serial worst case was ~70 s of silence across 7 servers); (2) a server that times out is backed by its stale disk cache (stale-while-revalidate) — the old code silently cached a timeout as "no tools" for a full TTL, effectively benching slow servers; on total failure the cache TTL shrinks to 60 s for a fast retry; (3) stdio probing now uses a hand-rolled JSON-RPC client with a **process-tree hard kill** on timeout — the old `wait_for` only cancelled the coroutine and leaked zombie child processes on Windows (6 found live in the wild).
- **MCP calls get an overall 120 s cap**: the stdio handshake previously had no limit, so a stuck `npx`/`uvx` launcher could block mcp_call forever and freeze the task; timeouts now return an error string so the model can route around it.
- **bash/python tool timeout 300 s → 120 s** (tunable via `AGENT_BASH_TIMEOUT`): one hung command no longer eats an entire keep_alive window.

### 🔧 Fixes
- **Settings dialog: "context is always 32K no matter what I pick"**: tkinter Combobox values read back as a tuple of strings, so the int-vs-str membership check always failed and reset the displayed value to 32768 on every open — then saved that over the user's setting. Values are now compared as ints. The temperature and output-limit chains were audited and are fine. Saving now logs "takes effect from the next task" (settings are injected via environment at task start; a running task is unaffected).

### 📋 Todos are now session-bound
- **New Chat clears for real**: it used to clear only the panel while the on-disk todo.json got rendered right back by the 500 ms poller ("new chat doesn't empty the todo list"), and a stale `.agent_state.json` could be accidentally resumed. New Chat now stops a running task first, then deletes both leftover files from the work directory.
- **Plans travel with the conversation**: saving a session snapshots its todo.json into the session directory; resuming an old conversation restores it into the work directory — a half-finished chat comes back with its unfinished plan, and no longer inherits whatever another task left behind.

Tests: **488 green** (482 + 6 new: MCP probe success/timeout hard-kill, keep_alive & ctx in payload, bash timeout default, todo snapshot write/cleanup, stale-cache fallback with short TTL).

### 🌍 Platform
- **macOS/Windows system-language auto-detection** (root cause of the "no Chinese after install" report from a Mac user): GUI apps don't inherit the shell's LANG variable (Finder/Dock launches on macOS, GUI context on Windows), so Chinese-system users fell through to English. When env vars are absent we now ask the OS itself (Windows: GetUserDefaultUILanguage; macOS: AppleLocale) — Chinese systems start in Chinese out of the box. AGENT_LANG and the installer's app_lang.txt keep their precedence.

### 🔧 Fixes (added, same post-mortem)
- **Stopping a task now saves the session**: only natural endings used to write the session file, so a manually stopped conversation vanished from the history list. Stop now persists the checkpoint (with a todo snapshot) as a session — loadable and resumable from history.
- **Readable subprocess errors (GBK fallback decode)**: cmd.exe errors on Chinese Windows are GBK bytes; the old utf-8+replace decode turned them into mojibake the model could not read, so it flailed. utf-8 decode failures now fall back to GBK — the error text comes through readable.
- **Small-model path hallucination outside the workspace (real home injected)**: the model doesn't know the real user home, so "save to my Desktop" produced a fake Desktop/ folder inside the workspace (observed live, then redone). The runtime home directory is now injected into the system prompt (placeholder only in code); user-named locations outside the workspace resolve to real absolute paths through the outside-access approval. Factory prefill 797 -> 846 (+49, budget pins updated).
- The MCP prober is fully exception-guarded: a missing/unlaunchable executable counts as a failed probe instead of raising through mcp_manifest.
- **python-docx bundled for run_python**: the bundled interpreter lacked python-docx, so Word handling fell back to hand-rolling docx XML via zipfile. Word generation/reading is a headline skill, so the bundled interpreter can now import docx (requirements + both PyInstaller specs + CI in sync).

Tests: **489 green** (482 + 7 new: probing/keep_alive/timeouts/todo snapshot/cache fallback/GBK assertion/docx importability).

## v1.9.2 (2026-10-02)

### 🎨 UI
- **Answer text is two sizes bigger, so body vs thinking is unmistakable** (user feedback): assistant answers render at 12 pt (was 10) while the collapsible thinking block stays 9 pt gray italic — the answer body now reads clearly as the main content. User bubbles, tool lines and code blocks keep their sizes.

### 🔧 Fixes
- **Auto-started `ollama serve` now inherits the Ollama app's custom model directory** (issue #1, Windows). Ollama 0.3x stores the GUI-set model location in `%LOCALAPPDATA%\Ollama\db.sqlite` (table `settings`, column `models`) — not in the user environment — so a serve process spawned directly by Mingbird fell back to `%USERPROFILE%\.ollama\models` and the user's models appeared to vanish. Mingbird now reads that setting (via a temp-file copy of the live DB; any failure is ignored silently) and passes it as `OLLAMA_MODELS` to the spawned serve. Precedence: user environment / config layer > Ollama GUI setting; behavior is unchanged when no custom directory is set. Tests: 10 new (fabricated-DB reads, corrupt/missing DB fallback, precedence wiring), suite now 482 green.

## v1.9.1 (2026-10-01)

### 🌍 Out of the box, beyond coding
- **Bilingual voice input out of the box**: an English streaming Zipformer STT model (en-20M, int8) is bundled alongside the Chinese one; a 中/EN toggle next to the mic picks the language (persisted). Bundled STT now ships int8-only — the unused float32 weights are gone, so the installer is ~9 MB smaller despite the second model.
- **Six universal built-in skills** join the 11 coding ones: file organizing, web research with a written report, long-document digest, Word .docx generation/reading, Excel/CSV processing (pandas), image batch processing (PIL). Everyday computer work, not just code.
- **New `run_python` tool**: runs Python on the interpreter bundled inside the app — no Python or Office install needed on the user's machine. Same safety model as run_bash (danger-pattern block, destructive-op classification, workspace sandbox, 300 s tree-kill timeout). It lives in the 代码/code tool category behind enable_tools, so the factory prefill is unchanged (the 797-token budget test stays green, byte-identical).
- **Skill & MCP visibility**: the GUI Skills window now shows skill directories, how to install your own skills, and configured MCP servers; `skills/README.md` documents the format, lookup order and MCP config.
- Tests: **472 green** (461 + 11 new: run_python dispatch/safety, bilingual STT resolution, int8-only packaging rule, universal skills presence and frontmatter).

## v1.8.2 (2026-09-21)

### 🔒 Conversation isolation (hardening after a real incident)
- "Clear chat" only wiped the display while the next message silently continued the previous session's full history. Removed; replaced by a prominent **＋ New Chat** button that resets session, context, working directory (back to the default) and the todo panel — a new conversation can no longer inherit an old one's context or folders.
- The first message of a new conversation force-clears stale `.agent_state.json`/`todo.json` in the working directory; follow-ups honor the "resume" checkbox (previously the checkbox was ignored).
- Offline-mode visibility: asking for web search while offline now produces an explicit transcript note at task start, instead of the model silently scavenging local files.

### 🖱️ UI fixes
- Streaming rewrite: thinking/answer tokens are buffered and rendered in 150 ms batches. Thinking-heavy replies no longer freeze the UI (each token previously triggered a state toggle + forced reflow; thousands of thinking tokens saturated the Tk event loop).
- The transcript is now mouse-selectable and copyable (Ctrl+C); read-only is enforced by blocking edit keys instead of disabling the widget.

### ☁️ Cloud model picker
- A cloud-model box next to the 🔒 toggle: selectable only when online **and** configured; mutually exclusive with the local-model box (picking one clears the other — one model per conversation). Offline disables the box; the cloud path stays architecturally dead (`cloud_provider()` returns `{}`). A `?` button shows setup guidance; configuration is a `cloud` section in `config.json` (example in README).
- Tests: routing tests are now isolated from the host's real offline-mode config (459 green).
- Correction (added later, v1.8.2 entry kept as written): the suite currently collects **461** cases (`python -m pytest tests/ --collect-only -q` at the time of writing) — 435 unit + 26 integration. It contains no live-Ollama end-to-end test, and the benchmark runners under `bench/` and `benchmarks/` are separate programs, not part of the pytest suite. The 459 recorded above is the figure as of this release and is left unchanged as history.


## v1.8.1 (2026-09-21)

### 🚑 Hotfix: GUI failed to launch in v1.8.0
- The v1.8.0 offline-toggle edit accidentally inserted the new `_toggle_offline` method **inside** `_build_chat_page`, so the chat page's input box / transcript / directory bar were never constructed — the desktop GUI crashed immediately on launch (`AttributeError: no attribute 'input'`). All v1.8.0 packages (Windows installers and the Linux/macOS tarballs) were built from the affected source and can crash at GUI startup — upgrade to v1.8.1.
- Fix: the method now sits after `_build_chat_page` completes. Verified by actually launching the packaged executable (10 s alive, zero exceptions in the global error log) and by the full suite: 459 tests green.
- Process fix recorded: a release now requires launching the frozen build before upload — unit tests do not cover GUI construction order.


## v1.8.0 (2026-09)

### 🔒 One-click offline/online (offline mode) — privacy as an architectural commitment
- **One-click toolbar toggle** (🌐 online / 🔒 offline): offline = local Ollama models only; built-in web tools (web_search / web_fetch / web_search_multi / batch_tools) are **not assembled into the prefill** (the model cannot call what it cannot see; static prefill shrinks accordingly); URL-based (HTTP) MCP servers are skipped entirely (local stdio processes kept); the cloud provider is force-disabled. The claim is verifiable with `netstat -ano | findstr <pid>`: zero outbound connections for the whole duration of a task in offline mode.
- CLI / environment: `AGENT_OFFLINE=1` overrides; `offline_mode` persisted in config.json.
- Tests: tests/test_offline_mode.py (8 cases — assembly filtering / cloud disable / message mapping; zero network requests).

### ☁️ Cloud provider (OpenAI-compatible endpoint, optional)
- config.json `cloud` section (`base_url` / `api_key` / `model` / `enabled`): when enabled and not offline, inference goes through the OpenAI-compatible `/chat/completions` (local-first unchanged; one-click fallback to offline). The api_key is stored only in the local config. Tool calls are mapped bidirectionally ollama↔OpenAI (tool_call_id paired in FIFO order — the same logic as measured on all four harnesses).

## v1.7.0 (2026-09)

### 🎛️ Three-state sampling: hidden defaults removed, back to ollama defaults
- **Temperature: three states** — not set by the user → the /api/chat options carry no temperature field at all (the model manifest's baked-in value / the ollama default decides); explicitly set (including 0) → sent as set. The old default of 0 (inherited from the v1.5 benchmark protocol's `AGENT_TEMP` default) was a hidden particularity in a released product; removed.
- **Thinking: three states** — not set → no think field is sent (ollama factory default: models with thinking capability think by default and return a separate thinking field); explicit on/off → top-level think field (placed inside options it would be silently dropped by ollama). The old default suppression of "think:false for every capable model" is removed; the 400 retry-without-the-param fallback is kept for non-thinking models that reject the think field.
- **Empty-thinking turns handled properly**: when thinking is non-empty but content is empty (thinking burned through the generation budget), the thinking excerpt is still reported/logged as-is (the streaming thinking UI shows it as usual), and the empty content enters the empty-turn protection ladder as a normal empty response (3 nudges / 6 hard reset / graceful exit when the budget is spent) — no infinite loop, no crash.
- **Settings wired end to end** (desktop GUI + WebUI → gui_prefs.json → agent runtime → payload): empty temperature = not set; thinking becomes a "default / on / off" three-state selector. Fixed two defects in the old "thinking off" checkbox: the wiring was inverted (checking it actually sent AGENT_THINK=1) and it never persisted; the WebUI toolbar thinking quick-toggle previously had no event binding at all (pure decoration) and is now wired to the three states.
- **Shared-preferences migration**: gui_prefs.json gains a prefver marker; the old hidden defaults (temperature 0, thinking on) are migrated once to "not set", so an explicit 0 / off set by the user is no longer wiped as a default.
- Environment-variable behavior: `AGENT_TEMP` / `AGENT_THINK` unset = the payload carries no corresponding field. Tests: new tests/test_sampling_three_state.py (12 payload-construction assertions, no network requests).

## v1.6.0 (2026-09)

### 🛡️ General safety cushion: protection against small-model destructive behavior (four layers)
- **Overwrite self-destruction guard**: create_file is refused when it would overwrite an existing large file with much shorter content; an explicit replace=true is required. Use append_file to add content and edit_file for local edits. (Observed in practice: e2b once overwrote a complete delivery manual with a half draft in 91 seconds.)
- **Rollback-able deletion**: delete_file no longer erases outright; files are moved into .mingbird_trash/ in the working directory and are recoverable.
- **Tiered command protection**: package uninstalls / environment mutation (setx, scheduled tasks, service deletion) are denied by default in unattended mode and queried when attended; recursive deletes are allowed only inside the working directory; system-level destructive commands (format/diskpart/vssadmin etc.) are refused unconditionally.
- **~ path guidance**: file tools refuse paths starting with ~ and steer toward relative paths inside the working directory.
- Escape hatches: AGENT_UNSAFE=1 turns all of it off; AGENT_ALLOW_ENV_MUTATION=1 allows unattended environment mutation.

### 🧭 Other
- Benchmark ablation framework: mechanism-level ablations (baseline + finish_gate/anti_loop/flat_prefill/verify_feedback) get independent result directories; resumed runs no longer contaminate each other.

## v1.5.0 (2026-09)

### 🛡️ harness robustness, three fixes (driven by evidence from a 72-cell rerun)
- **read_file crawl guard v2 (byte-budget based)**: budget = clamp(2× file size, 64KB, 512KB), never refuses — after the budget is spent, each read still returns the first 2000 characters of the requested range, so progress never breaks; the 4th/10th read adds a one-line policy hint. v1's hard refusal by call count pushed small models into wall-banging loops in real batches (redesigned after the evidence).
- **Output cap 2048 → 8192** (a cap, not a target): a single tool call can now carry a complete medium-sized code file; the old 2048 cut large-file emissions in half and spiraled into empty turns. The truncation death signature (done_reason=length with no body text and no calls) now gets targeted chunked feedback: "create_file the skeleton + append_file the rest".
- **Empty-turn ladder fix**: truncation debris from an unclosed <think> is correctly counted as an empty turn; the consecutive-empty-turn ladder — nudge (×3) → hard reset (×6) → graceful exit — is now fully reachable in practice.

### 🧭 Other
- run_matrix cell-level checkpoint resume: cells already scored are skipped automatically; restarts waste nothing.
- Rich release documentation committed (bilingual README + benchmark evidence pack in benchmarks/).
- Full changes in git log; benchmark-number basis: LRAB-288 final (see benchmarks/ for details).

## v1.4.0 (2026-09)

### 🎀 Brand naming: Mingbird
- The English name, GUI title, installer and facade docs all ship under the Mingbird brand. The new name has zero conflicts across the four registries GitHub/npm/PyPI/crates, and the Chinese name has zero usage by existing software.
- Zero user-data migration: config directories `~/.ollama_agent` and `%LOCALAPPDATA%\LocalAgent` unchanged; new environment variables `MINGBIRD_HOME` / `MINGBIRD_DEPTH`.
- The Inno install directory is `{localappdata}\Mingbird`.

### Delivery self-check gate (finish re-read)
- When a task's finish fires, the original task text is dynamically re-injected once and the model must re-check format / units / named sub-items against the assignment before calling finish again (guards against semantic drift at the tail of long tasks). Fires only after all existence gates pass; once per task; Q&A and sub-agents exempt; static prefill net growth 0.

## v1.3.0 (2026-09-01)

### todolist planning pipeline (key fix)
- **Fix: short follow-up instructions mid-task could be misread as chit-chat**, unloading the planning (todo) tools and intercepting file writes / commands — as long as the session already holds real work, short follow-ups are now always treated as task continuation; explicit greetings are unaffected.
- **Planning lifecycle backstop**: a dynamic reminder when several real work steps pass without a plan update (at most 2 per task); a finish with an out-of-sync plan is intercepted with an executable catch-up call (`todo(update, all=true)`); after context compaction the current plan text is re-injected automatically, so the progress coordinate is never lost.
- **GUI plan panel**: a new task clears the previous task's stale plan; the title shows completion progress live (n/m); scrollable and auto-positioned on the first unfinished item.

### Task time limit (new, off by default)
- New "task time limit" input in the GUI directory bar: empty by default = no limit; accepts forms such as `40` / `1.5h` / `90m` / `half an hour`.
- The limit can also be written in natural language (Chinese or English) directly in the task description (e.g. "timebox 40 minutes"); it is auto-detected and back-fills the input box; on conflict, **the prompt takes highest priority**.
- Crossing 50% / 75% / 90% each produces one wind-down nudge; after a checkpoint resume the clock continues without repeat nagging. CLI equivalent: `--time-budget <minutes>`.
- For slow local models and time-sensitive users: keeps the run from burning all its time on a single dead point.

### Edit convergence guard
- When several consecutive successful edits to the same file still do not converge (tests still fail after the changes), a strategy hint is injected: read the full error and locate the root cause first, verify the hypothesis before acting; at most 2 reminders per file, and no tool is disabled.

### Long-output slimming for small models
- For ≤4B models, very long command output keeps only a tail summary (test results and errors live at the end) plus an escape hatch — full output written to disk, then read back in chunks — noticeably lowering context pressure and reducing compaction; output for ≥12B models is byte-for-byte unchanged.

### Parallel sub-agent dispatch (new, off by default)
- Detects spare hardware capacity automatically (budgeted on physical RAM, fitting iGPU shared-memory machines); when the plan contains many mechanical small tasks that are simple and hard to get wrong, sandboxed sub-agents are dispatched in parallel, integrated after a six-step deterministic acceptance pass, with automatic fallback to serial execution on the main model on failure.
- **Security model: sub-agents hold strictly fewer permissions than the main agent** — any path outside the work partition is deny-by-default for writes (no configuration can undo it); sensitive directories (credentials / VM disks / system areas) are double-listed; a dangerous-command blacklist (including quoted / escaped / chained variants); full audit logging; immediate circuit-breaker fallback on severe violations; the confirmation-dialog channel is short-circuited for sub-agents as a whole (default-deny).

### Other
- The factory prefill (system prompt + tool definitions injected before the first token) stays byte-for-byte identical to v1.2.0 — all new features are injected dynamically at runtime, adding no resident tokens and slowing nothing before the first response.

## v1.2.0 (2026-08-31)

### harness reliability (iterated on the LRAB benchmark's long-horizon layer)
- **Anti-loop fix**: the hard rule "same tool called repeatedly → disable" now requires "repeated with identical arguments" to count as a death loop — legitimate batch work with varying arguments (a script per slice, a read per file) is no longer wrongly disarmed; `enable_tools` with nothing new to enable now replies explicitly "already enabled, call directly"; disable messages now give a concrete next action instead of pushing small models into detours and deadlocks.
- **Finish gate**: task completion uniformly goes through an explicit finish call, reducing early_finish walkaways.
- **Tool downgrade for small models**: small-context models shrink their tool surface automatically, lowering the mis-call rate.

## v1.1.0 (2026-08-26)
- **Working-directory boundary guard system**: out-of-bounds file operations raise a GUI confirmation dialog; sensitive paths (.ssh/.env etc.) protected; dangerous-command interception expanded; verify-before-retry.
- **Tool layering + flat category routing**: tools/MCP tagged by category and loaded on demand; prefill down another 50%+.
- **Context engineering**: universal disk cache; full spill-to-disk + summaries + on-demand close reading; tiered compaction; parallel retrieval.
- **MCP connection pool** (cures intermittent 500s); context pre-estimation; batch orchestration; remote MCP (search) integrated.

## v1.0.0 (2026-08-21) — first stable release

### 🎉 Milestone: first stable release of the local small-model agent Mingbird
- **Positioning**: a local AI agent specialized for 0.5-9B small models / integrated graphics / 16 GB laptops.
- **Core capabilities** (validated by the V1-V38d benchmarks + 10 rounds of research iteration):
  - flat prefill: tools load by category on demand — prefill down 50%+, faster
  - Q&A/task layering: chit-chat answers directly (chat prompt + read-only tools), tasks execute with the full toolset
  - streaming output + collapsible thinking display
  - tool safety gate (rm -rf / system-path interception)
  - harness backstop trio: .bak backup rollback / precise failure injection / syntax-error recovery hints
  - strict repeated-tool-call interception + death-loop detection
  - model auto-detection + context gradient (16K-256K) + voice input (sherpa-onnx)
- **Three-model profile** (measured): qwen3.5:2b (most stable on long context / well-specified tasks), gemma4:e2b (fastest at 40 t/s / web research), Mellum2 (strong on rules / code, short sessions only).
- Installers: `Mingbird-v1.0.0-EN-Setup.exe` / `鸣鸟-v1.0.0-中文安装包.exe` (247 MB each, bundling the offline voice STT model, ready on install), with full documentation (AGENTS.md).

### 🔧 Pre-release closing fixes (2026-08-21 afternoon)
- **Bilingual purity**: full i18n — previously only the main toolbar had been translated, and 198 visible Chinese strings (model names / sidebar / buttons / dialogs / status bar / thinking fold / voice feedback) still displayed Chinese in the English build. The English build is now all English, the Chinese build all Chinese.
- **Voice input no longer ends by itself after a few seconds**: fixed a stale-timer bug (manual stop-recording did not `after_cancel` the pending callback, so the next recording was cut short by the previous 20 s timer). Added energy VAD — about 1.2 s of silence after speech stops transcription automatically (no manual stop needed), with a 60 s safety cap; also fixed `_voice_worker` touching Tk variables from its thread.
- **Window maximized by default**: double-click opens an adaptive large window (previously a small window showed only the top-left corner).
- **Installer robustness**: the installer now terminates a running LocalAgent.exe before installing, avoiding file locks that abort the copy and leave a broken install (missing base_library.zip → fatal `encodings` error at startup).
- **UI polish**: empty-state welcome copy; ℹ about dialog (version / docs / install directory); Ollama online status light (click to auto-start); ttkbootstrap 2.0 theme (removes legacy deprecation warnings).

## v0.12.0 (2026-08-21)

### agent reliability hardening

(Driven by the internal V1-V38d development benchmarks; key finding: weak self-debugging is a common small-model shortfall, and harness backstops — backups + precise failure feedback — relieve it markedly: repair tasks went from stuck at 42+ turns to done in 16-24 turns.)
- **`.bak` file backup**: automatic backup before edit_file, so the model can roll back when it wrecks a file (measured on three models: repair tasks from stuck at 42+ turns to done in 16-24 turns).
- **Syntax-error recovery hint**: when a pytest failure contains a SyntaxError, the model is told to restore from .bak or rebuild the file.
- **Precise failure injection `_pytest_hint`**: on test failure, the failing test / file / line / assertion is injected for the model, helping it localize the defect.
- **Tool safety gate**: intercepts rm -rf / format / writes and deletes to system paths.
**Model routing module**: recommends a model automatically by task type; usable as the GUI's auto-selection reference.

## v0.11.0 (2026-08-20)

### Product
- **Brand named Mingbird** (formerly LocalAgent): GUI title, installer and docs updated across the chain.

### Architecture (root-cause level)
- **Q&A/task layered prefill**: root cause confirmed — the small-model "Q&A death loop" comes from [task-style system prompt + full tools + Continue injection], not a model defect. Q&A → chat prompt + read-only tools; answer once and stop.
- **Tagged flat prefill**: tools tagged by category (files / code / web / memory / MCP), tasks routed automatically to the relevant categories, **exposing only the relevant tools** (measured: search → 8 tools, coding → 12, instead of all 17) → prefill down 50%+, faster.
- **Repeated-output death-loop detection**: text similarity ≥ 0.75 repeated ≥ 2 times → forced wind-down (guards both Q&A and tasks).
- **Voice fix**: numpy switched from the MKL build to the OpenBLAS build (MKL DLL removal had broken voice).

### Verification
- flat prefill verified on real hardware across the three models: qwen2b ✅23 / e2b ⚠️16 (stddev formula; model capability) / Mellum2 ✅11.

## v0.10.0 (2026-08-20)

### Added
- **Streaming output (the core speedup)**: conversation replies render token by token in real time — no more staring at a blank panel waiting for the whole block. The first token appears within 1 second.
- **Streaming thinking + auto-fold**: the thinking stream renders in gray and folds automatically into "🤔 Thinking (N chars) — click to expand/collapse"; clicking toggles.
- **New top-three models**: qwen3.5:2b (256K long context) / gemma4:e2b (128K, 40 t/s) / Mellum2 (code). The model list is updated, replacing the old e4b/lfm.
- **Context gradient extended**: five tiers — 16K / 32K / 64K / 128K / 256K (256K reserved).
- Measured: small models can safely take large contexts (qwen2b 256K, e2b 128K, Mellum2 64K) — a step change from the old e4b's 32K deadlocks.

### v0.10.0 fixes (2026-08-20, round two)
- **Mojibake fix**: agent subprocess stdout forced to UTF-8 (PyInstaller's default GBK → garbled Chinese text).
- **Thinking fold rewritten**: tag-region tracking; folding touches only the thinking region, never the body; clicking expands/collapses normally (no more duplicated copies).
- **Voice fix**: packaging adds `--collect-all numpy` (numpy previously failed importing from the source directory).
- **Default model fixed**: e4b → automatically take the first entry of the model list.
- **Model auto-detection**: the model list is read dynamically from ollama `/api/tags` (adapting to each user/machine); known models get friendly names, unknown ones show the raw tag.
- **Agent-run fix**: the packaged exe runs in agent CLI mode (no longer pops a new window on message).

## v0.9.0 (2026-08-20)

### Added
- **On-demand ollama (not resident)**: no more auto-start at boot. Opening the agent (GUI or CLI) triggers `ensure_ollama()`, which detects and starts ollama serve (with iGPU environment variables, ready in ≤25 s). Zero boot cost; loaded only when used.

## v0.8.0 (2026-08-20)

### Added
- **Context deadlock fix (critical)**: CTX_BUDGET default 32768 → **16384**. Previously a 3.3 GB model + 32K KV cache filled 13.7 GB of RAM and deadlocked the ollama service (even the smallest requests timed out); at 16K it runs stably.
- **Checkpoint-restore hardening `sanitize_ckpt()`**: if a crash lands on "assistant with tool_calls but no tool results", recovery cleans dangling calls / empty content / `response:unknown{...}` junk, preventing the model from emitting corrupted content.
- **Actionable missing-argument errors `_REQ_ARGS`**: when a tool such as edit_file lacks a parameter, the error clearly lists the required and the received arguments (the old `[tool error: 'path']` was unreadable to the model, which retried in place).
- **Second batch of internal benchmark iterations V24-V26 designed**: V24 skill crystallization / V25 natural-language scheduling / V26 compound voice commands.

## v0.7.0 (2026-08-19)

### Added
- **First batch of internal benchmark iterations (V21-V23) completed**: structured-output hardening (repair_json) / local knowledge base (RAG) / model routing layer
- The test-verification guard stayed effective across V18-V23 (blocked a large number of "finish without verifying")
- **Key finding**: qwen3.5:4b passed all three versions of this batch (e4b degrades over long sessions and V22 was not implemented; lfm stayed weak on complex tasks)
- LocalAgent_setup.exe installer completed and verified end to end (onefile, 137 MB)

## v0.6.0 (2026-08-19)

### Added
- **UI modernization round one (modern minimal)**: rebuilt following the UI design skill — warm off-white background + charcoal text + a single green accent, flat buttons, no emoji, editorial typography; the window title shows the real version dynamically (fixed the hardcoded "v4")
- **Packaging**: LocalAgent.exe builds (PyInstaller, slimmed 710 MB → 77 MB); installer LocalAgent_setup.exe (onefile, app bundled)
- **Competitor research**: first round completed, written to research/2026-08-19-competitor-analysis.md (SmoLAgents/Hermes/VoiceAgent etc.)
- **Test-verification guard**: when the model calls finish and the directory holds test_*.py, the harness runs pytest itself and refuses finish on failure (cures "done without verifying")

## v0.5.0 (2026-08-19)

### Added
- **Chinese voice input**: sherpa-onnx 14M model (20× faster than real time), available to every model, two-stage recording (start/stop)
- **MCP integration**: 3 servers (official filesystem/memory + in-house utils for time/math/hash), lenient parameter-name aliases
- **20-version iteration benchmark**: V1-V17 completed (see bench/results.md), validating capability across the e4b/qwen/lfm trio

### Core agent improvements (18 items)
- Fixed the ollama 0.32 usage-field bug (automatic context compaction actually took effect for the first time)
- Fake-finish guard (finishing without doing real work is refused)
- File self-healing (escaping at any depth), run_bash command normalization, Linux path-hallucination hints
- Tool-call rescue; four-level detection of repeated failure / success / research / todo loops; disable mechanism
- Prefill tokens trimmed to 737 (1/13 of MyAgents)

(The mechanisms in this section were driven by the internal V1-V17 development benchmarks — 18 harness defects exposed by cross-testing the three models, fixed one by one; the process notes are not published with the product changelog.)
