# Contributing / 贡献指南

Issues are welcome — bug reports with a transcript, benchmark questions,
feature ideas. / 欢迎 issue：带转录的 bug 报告、基准问题、功能想法。

For larger changes, please open an issue first so we can talk about the
design before you write code. Mingbird's core constraint is the **prefill
zero-growth rule** (the factory prefill estimates at 1319 tokens under the
v2.1.4 CJK-accurate estimator, and CI fails on any change
to it — growth or shrinkage) — anything that adds static text to the
model's context needs to pay for itself elsewhere. / 大改动请先开 issue 讨论
设计。鸣鸟的核心约束是 **prefill 零增长规则**（出厂 prefill 按 v2.1.4 的中文精确
估算器计量为 1319 token，任何改动——无论增减——都会让 CI 挂掉）——任何给模型上下文
加静态文本的改动必须在别处把成本省回来。

- Run the tests before submitting: `python -m pytest tests/ -q`
  (882 tests — 435 unit + 26 integration + 421 added since v1.9.1 across issue fixes (#1/#4/#6), multi-engine
  backends, workspace & session systems, the installer skills-path cases, the v3.0.0 platform-aware
  suite, the v3.1.1 audit fixes (parallel config passthrough,
  unattended global deny, crawl-guard byte accounting), the v3.1.3
  compaction-runner fix, the v3.1.4 conversation-hygiene suite
  (transcript cursor, gate exemptions, self-check original text), the v3.1.6
  ecosystem batch (compaction window guard, MCP resident broker,
  tool-argument normalization, AGENTS.md/SKILL.md compat), the v3.1.7
  tool-availability suite (per-turn offered-view gate, offline egress guards at
  the tool bodies incl. remote MCP), the v3.1.8 artifact-quality suite
  (disabled-compute-tool wording fork, unattended denial alternatives, finish
  content gate, task-following deliverable language), and the v3.1.9 robustness suites (anti-loop escape: refusal without
  unlock advice, real unlock revival with a 2-per-task cap, unattended
  write-route hint, scripted end-to-end replay; read-loop guard:
  signature-window bans that keep new ranges readable, crawl-guard hard
  stop, past-the-end signals; todo state hardening: shape normalization,
  harness-state write block, escape routes ordered inside the 120-char
  truncation window), and the v3.1.10 intent-safety fix (the per-task
  language pin that could flip intent detection is replaced by a static
  deliverable-language line; prefill pin 1250 -> 1319), and the v3.1.11
  reply-language suite (three-tier detection — unique-script ranges, a closed
  greeting/courtesy table, fastText lid.176 sentence-level at 0.9 — injected as
  dynamic lines, static prefill pin restored to 1319), and the issue-7 suite
  (loopback inference traffic bypasses the system proxy; the settings endpoint
  field shows the real Ollama address; the pytest run is independent of the
  machine's proxy state), the v3.3.1 context-engineering suite (KV-layout
  ledger formulas for hybrid-SWA models, AUTO window pick with floor/ceiling,
  pointerized tool output, five-section compaction), and the v3.3.2
  thinking-depth suite (level truth table with legacy "1"/"0" mapping,
  per-backend dialect ladder with 400-walk and per-endpoint cache, cloud SSE
  streaming with torn tool args and JSON fallback, ledger engine-skip), and the v3.3.3
  intent-detection suite (three-way intent reasons, soft-task mode for
  evidence-free short input, make/tool-request rules, routing not narrower
  than default), and the v3.4.1 local-harness & multimodal suite (4-stage
  fault-tolerant edit_file with CRLF preservation and indentation/fuzzy guards,
  multi-block & XML tool-call parsing, parameter alias normalization,
  deterministic tool order for KV-cache stability, scratch grep-first search,
  local multimodal AI service registry with offline loopback isolation,
  AI Studio GUI/WebUI APIs, and text-AI brain orchestration), and the v3.4.2
  issue-9 tool-reasoning suite (loopback-only opt-in replay of explicit
  reasoning_content across streaming/non-streaming tool calls, endpoint/model
  binding, transient non-persisted wrapper, and compaction token accounting);
  includes the prefill
  no-change assertion; the benchmark runners under `bench/` and `benchmarks/` are
  separate programs and are not collected by pytest). /
  提交前请跑测试：`python -m pytest tests/ -q`（882 项——435 项单测 + 26 项集成 + v1.9.1 起新增 421 项，
  覆盖 issue 修复（#1/#4/#6）、多引擎后端、工作区与会话系统、安装版技能路径、v3.0.0 平台感知套件、
  v3.1.1 审计修复（并行配置直通、无人值守全局拒、爬行守卫字节口径）、v3.1.3 压缩 runner 修复、
  v3.1.4 会话卫生套件（转录游标/门禁豁免/自查原文）、v3.1.6 生态兼容批
  （压缩窗口护栏/MCP 常驻 broker/工具参数归一化/AGENTS.md·SKILL.md 兼容）、
  v3.1.7 工具可得性套件（本轮下发视图校验/联网工具本体断网闸/远程 MCP 断网禁探）、
  v3.1.8 产物质量套件（计算型禁用话术分叉/无人值守拒绝给替代做法/finish 内容门禁/交付物语言跟任务）、
  v3.1.9 加固套件（反循环出路=拒绝话术去解锁推荐/解锁真恢复并封顶 2 次/无人值守写方向提示/stub 整链回放；读循环守卫=签名窗封禁且新区间放行/限速梯子到硬拦/越界明确信号；todo 状态加固=形状归一化+harness 状态文件写保护/出路落在 120 字符截断窗内）、
  v3.1.10 意图安全修复（逐任务语言钉会翻转意图判定，改为静态交付物语言行；prefill 钉 1250→1319）、v3.1.11 回复语言套件（三层检测——独有文字系统/问候闭集表/fastText 句子级 0.9 严进——动态行注入，出厂钉回 1319）、v3.1.12 代理隔离套件（本地推理流量绕过系统代理/设置端点框显示真实 Ollama 地址/测试套件对机器代理状态不敏感）、v3.3.1 上下文工程套件（混合滑窗 KV 布局账本公式/AUTO 定窗地板封顶/L1 指针化/五段压缩摘要）、v3.3.2 思考深度套件（档位真值表含旧值映射/方言阶梯 400 降级与端点缓存/云端 SSE 流式含撕裂工具参数与 JSON 回落/账本引擎跳过）、v3.3.3 意图判定套件（三态意图依据/无证据短句软任务模式/产出请求与点名工具规则/路由不窄于宽默认）、v3.4.1 本地 Harness 与多模态套件（四级容错 edit_file 含 CRLF 保留与缩进/模糊守卫/多块与 XML 工具调用解析/参数别名归一/KV 缓存工具确定序/scratch 优先检索/本地多模态服务注册与断网回环隔离/AI 工坊双端接口与文本大脑编排）、v3.4.2 issue-9 推理回传套件（回环限定按需回传流式与非流式显式 reasoning_content/端点与模型绑定/内存态不落盘包装/压缩与 token 计费协同）等，
  含 prefill 不变式断言；`bench/` 与 `benchmarks/` 下的基准运行器是独立程序，
  不归 pytest 收集）。
- Benchmark-related changes should keep the published protocol intact
  (temperature 0, thinking off). / 基准相关改动请保持已发布协议不变（0 温、关思考）。
- Apache-2.0. / 许可证 Apache-2.0。
