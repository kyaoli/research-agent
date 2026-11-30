# 参考项目源码分析与复用建议

记录日期：2026-11-14。面向以 Pi 为 Agent 运行内核、业务能力独立实现的文档问答与联网资料调研应用。本文区分已核对的源码行为与本项目建议；方案中的复用粒度不等于已经完成集成。

## 阅读基线

| 参考项目 | 本地提交 | 主要参考价值 | 建议复用粒度 |
| --- | --- | --- | --- |
| deep_research_from_scratch | `93f35e5` | 研究范围、简报、迭代研究、综合报告 | 研究步骤和提示词设计，改写到 Pi，不引入它的 LangGraph 主循环 |
| gpt-researcher | `ddd4db3` | 搜索与抓取分离、来源去重、研究与写作分离 | 模块接口和流程经验，按需要评估局部适配 |
| kotaemon | `9ad3e4e4` | 文档入库、限定范围的混合检索、引用展示 | 数据与检索设计、引用体验，独立实现应用层 |
| docling | `336e9dde` | 结构化解析、切分、文档位置元数据 | 优先作为 Python 库直接依赖，通过自有适配器调用 |
| local-deep-research | `8717d257c` | 迭代检索、进度、取消、部分成果与任务管理 | 研究策略和生命周期语义，独立实现任务层 |

以上为本地参考仓库快照。GPT Researcher 有三个未提交修改文件：DDGS 检索器、URL 安全检查及对应测试；其余四个仓库本次 `git status --short` 没有输出。部署中的体验脚本与原始参考源码不是同一层；历史验证范围见[部署记录](/path/to/research-agent/docs/deployment.md)。这里没有重新执行模型推理、抓取、转换或服务验证。

## Deep Research From Scratch

### 已核对的设计

- 研究范围界定与研究执行分开。`clarify_with_user` 使用结构化结果决定追问还是继续；`write_research_brief` 将对话归纳成研究简报，再交给研究阶段。[范围界定源码](/path/to/research-agent/reference/repositories/deep_research_from_scratch/src/deep_research_from_scratch/research_agent_scope.py:36)
- 单个 researcher 进行“模型决定 → 工具执行 → 再次决定”的循环，无工具调用时转入压缩研究结果，并同时保留 `compressed_research` 和 `raw_notes`。[研究循环](/path/to/research-agent/reference/repositories/deep_research_from_scratch/src/deep_research_from_scratch/research_agent.py:33)、[结果压缩](/path/to/research-agent/reference/repositories/deep_research_from_scratch/src/deep_research_from_scratch/research_agent.py:75)
- supervisor 用 `ConductResearch` 分配子课题，用 `ResearchComplete` 结束；汇总子研究结果后进入最终写作。[监督代理](/path/to/research-agent/reference/repositories/deep_research_from_scratch/src/deep_research_from_scratch/multi_agent_supervisor.py:120)、[完整流程](/path/to/research-agent/reference/repositories/deep_research_from_scratch/src/deep_research_from_scratch/research_agent_full.py:57)

### 对本项目的建议

保留 ResearchBrief 作为可持久化对象，记录问题、目标、文档范围、时间范围和输出要求。第一版由一个 Pi 会话执行迭代研究；只有当测试表明并行子课题能明显改善质量或耗时，再引入 supervisor。研究笔记与证据引用分开保存，压缩笔记不能替代原始证据。

### 不能直接照搬的部分

该示例的模型初始化、消息类型和状态图依赖 LangChain/LangGraph，直接套在 Pi 内部会产生两套 Agent 主循环。[框架与模型绑定](/path/to/research-agent/reference/repositories/deep_research_from_scratch/src/deep_research_from_scratch/research_agent.py:8)

`max_researcher_iterations` 在监督循环中有实际停止检查；`max_concurrent_researchers` 在所读实现中进入提示词，子任务则直接 `asyncio.gather`，没有在该处看到信号量限流。因此提示词里的“最多三个”不能当作后端硬并发限制。[配置与提示词](/path/to/research-agent/reference/repositories/deep_research_from_scratch/src/deep_research_from_scratch/multi_agent_supervisor.py:74)、[停止检查](/path/to/research-agent/reference/repositories/deep_research_from_scratch/src/deep_research_from_scratch/multi_agent_supervisor.py:145)、[并行执行](/path/to/research-agent/reference/repositories/deep_research_from_scratch/src/deep_research_from_scratch/multi_agent_supervisor.py:182)

## GPT Researcher

### 已核对的设计

- `conduct_research()` 汇集研究上下文，`write_report()` 使用内部或外部上下文写作，研究与写作有独立入口及生命周期事件。[研究入口](/path/to/research-agent/reference/repositories/gpt-researcher/gpt_researcher/agent.py:353)、[写作入口](/path/to/research-agent/reference/repositories/gpt-researcher/gpt_researcher/agent.py:473)
- 子查询搜索先收集 URL 与已经带全文的内容，再抓取需要读取的 URL，并合并结果；已有全文的检索结果不必再抓取。[搜索与抓取组合](/path/to/research-agent/reference/repositories/gpt-researcher/gpt_researcher/skills/researcher.py:1019)
- URL 去重通过 `visited_urls` 进行；抓取内容再交给上下文模块筛选相关内容。[来源去重](/path/to/research-agent/reference/repositories/gpt-researcher/gpt_researcher/skills/researcher.py:845)、[相关内容提取](/path/to/research-agent/reference/repositories/gpt-researcher/gpt_researcher/skills/researcher.py:629)
- 公开方法包含来源集合、研究上下文和为报告添加参考文献等操作。[来源与参考文献入口](/path/to/research-agent/reference/repositories/gpt-researcher/gpt_researcher/agent.py:694)

### 对本项目的建议

把 `search_web` 和 `fetch_source` 分成两个工具。搜索返回候选、摘要和 URL；抓取返回本次取得的内容版本、正文及可引用位置。区分“发现”“抓取成功”“读取过”“被报告引用”四种状态，缓存键应包含规范化 URL 与内容版本，不要只用一个 visited 标记同时表达这些状态。

研究与写作允许单独重试：写报告失败时保留已收集的来源和笔记，重新写作不需要重复联网检索。可以提供报告保存与导出模块，但不把完整 GPT Researcher 作为 Pi 每次检索背后的第二个 Agent。

### 不能直接照搬的部分

ResearchConductor 通过父 `researcher` 对象访问配置、上下文模块、检索器、WebSocket 和向量存储，单独抽取它并非复制一个函数即可。研究入口还可能选择角色、执行深度研究分支和生成配图，明显大于基础搜索工具所需职责。[研究入口分支](/path/to/research-agent/reference/repositories/gpt-researcher/gpt_researcher/agent.py:372)、[抓取中的父对象依赖](/path/to/research-agent/reference/repositories/gpt-researcher/gpt_researcher/skills/researcher.py:1038)

参考文献列表不等于逐条结论的证据验证。新项目应保存“报告引用 → 证据片段 → 来源版本”的关系，不能把所有访问过的 URL 自动视为支持报告的证据。本机代理虚拟 DNS 的兼容修改也属于此体验环境，是否采用必须结合新项目自己的抓取策略；详细限制已写在部署记录中。

## Kotaemon

### 已核对的设计

- `IndexPipeline` 区分正文、缩略图与其他内容，切分正文，并将页面缩略图关联到同页片段；文档存储与向量存储分别写入。[入库流程](/path/to/research-agent/reference/repositories/kotaemon/libs/ktem/ktem/index/file/pipelines.py:330)
- `DocumentRetrievalPipeline` 默认检索模式为 `hybrid`，接受 rerankers；通过选定的 `doc_ids` 找到允许检索的 chunk，再传入检索 scope。[检索配置](/path/to/research-agent/reference/repositories/kotaemon/libs/ktem/ktem/index/file/pipelines.py:96)、[范围约束](/path/to/research-agent/reference/repositories/kotaemon/libs/ktem/ktem/index/file/pipelines.py:115)
- 问答流程先检索，再生成 evidence，随后流式生成答案并展示引用。[问答流程](/path/to/research-agent/reference/repositories/kotaemon/libs/ktem/ktem/reasoning/simple.py:281)
- 引用展示会将答案中的证据与原文匹配，生成文本 span，给 UI 提供高亮文本；这一段是基于文本匹配的展示流程，不能等同于已经获得精确 PDF 坐标。[引用匹配与展示](/path/to/research-agent/reference/repositories/kotaemon/libs/kotaemon/kotaemon/indices/qa/citation_qa.py:322)

### 对本项目的建议

第一阶段就为每次查询传入明确的 collection/document scope，并由后端验证，不让模型自行扩大文档范围。建立独立的检索接口，内部可以组合全文检索、向量召回、去重和重排；调用者只需要知道查询、范围及返回证据。

引用数据与 UI 渲染分开：回答持有 evidence ID，后端返回原文、页码及可用的定位元数据，前端负责展示。第一版先保证页码跳转和片段可读，再逐步增加精确区域高亮。

### 不能直接照搬的部分

Kotaemon 的 pipeline 依赖其 BaseComponent/Node、SQLAlchemy 模型、向量库和文档库约定；问答流程还把 HTML、`channel="info"`、相关性评分线程与答案生成放在一起。采用它的整套 pipeline 会把我们的后端与其 UI 事件约定绑定。[入库依赖](/path/to/research-agent/reference/repositories/kotaemon/libs/ktem/ktem/index/file/pipelines.py:330)、[评分与答案生成](/path/to/research-agent/reference/repositories/kotaemon/libs/ktem/ktem/reasoning/simple.py:295)、[引用 HTML 输出](/path/to/research-agent/reference/repositories/kotaemon/libs/ktem/ktem/reasoning/simple.py:223)

文档库写成功、向量写失败的恢复语义要在新项目中显式设计。不能因为参考代码有后台线程选项，就把索引任务视为已持久化或已完成。

## Docling

### 已核对的设计

- `DocumentConverter.convert()` 接受文件路径、流或 URL，提供文件大小、页数、页范围、错误处理和进度回调参数；结果的 `document` 是 `DoclingDocument`。[转换入口](/path/to/research-agent/reference/repositories/docling/docling/document_converter.py:696)
- `HybridChunker.chunk()` 对结构化文档切分；示例区分 `chunk.text` 与 `contextualize(chunk)`，后者补充标题等上下文，适合向量化。[结构化切分](/path/to/research-agent/reference/repositories/docling/docs/examples/hybrid_chunking.ipynb:105)、[上下文化文本](/path/to/research-agent/reference/repositories/docling/docs/examples/hybrid_chunking.ipynb:120)
- RAG 示例的 chunk 元数据包含 `doc_items`、`headings`、来源信息；文档元素的 `prov` 包含 `page_no`、`bbox`、`coord_origin` 和 `charspan`。一个 chunk 可以对应多个文档元素。[实际元数据示例](/path/to/research-agent/reference/repositories/docling/docs/examples/rag_langchain.ipynb:327)

### 对本项目的建议

Docling 是五个参考项目中最适合直接作为底层依赖的部分。用自有 `DocumentParser` 适配器包装它，返回我们定义的 ParsedDocument/Block/Locator；保留完整结构化解析结果作为可追溯产物。

分别存储原文片段和用于检索的上下文化文本，避免把添加的标题误认为文档逐字原文。Locator 支持一组位置而不是单个 bbox，并保存坐标原点和页面尺寸供前端换算。没有页面坐标的格式使用章节、段落或元素标识，不虚构页码。解析器版本、切分配置与 embedding 模型版本应进入索引版本信息。

### 不能直接照搬的部分

当前体验页面只返回 Markdown，Markdown 不足以承载全部原始位置关系；新应用应从库的结构化结果接入。部署记录中的单份扫描 PDF 转换成功只证明该样例可用，不能推导复杂扫描件、跨页表格及所有格式都已达到目标质量。

HybridChunker 的元数据形状可作为映射输入，不应直接成为前端、Pi 工具和数据库共同依赖的公开类型。PDF 区域高亮还需要核对坐标转换、旋转和片段多位置关系。

## Local Deep Research

### 已核对的设计

- `FocusedIterationStrategy` 记录各轮问题与结果，按照迭代上限不断生成问题和检索，并在最终综合前整理来源。[迭代流程入口](/path/to/research-agent/reference/repositories/local-deep-research/src/local_deep_research/advanced_search_system/strategies/focused_iteration_strategy.py:143)
- 提前停止受开关控制；取消检查发生在迭代开始、搜索之后、最终综合之前，避免停止请求后继续展开新工作。[迭代前取消](/path/to/research-agent/reference/repositories/local-deep-research/src/local_deep_research/advanced_search_system/strategies/focused_iteration_strategy.py:175)、[搜索后取消](/path/to/research-agent/reference/repositories/local-deep-research/src/local_deep_research/advanced_search_system/strategies/focused_iteration_strategy.py:274)、[提前停止与综合](/path/to/research-agent/reference/repositories/local-deep-research/src/local_deep_research/advanced_search_system/strategies/focused_iteration_strategy.py:335)
- 综合失败会保留已经取得的来源，发出 `synthesis_error`，而不是让所有检索成果跟着消失。[综合失败处理](/path/to/research-agent/reference/repositories/local-deep-research/src/local_deep_research/advanced_search_system/strategies/focused_iteration_strategy.py:369)
- 应用启动研究前获取全局并发许可，并通过检查避免同一 research ID 启动重复线程；进度回调检查取消并记录带研究 ID、用户标识的 milestone。[任务启动](/path/to/research-agent/reference/repositories/local-deep-research/src/local_deep_research/web/services/research_service.py:620)、[进度回调](/path/to/research-agent/reference/repositories/local-deep-research/src/local_deep_research/web/services/research_service.py:1504)
- 排队记录包含研究 ID、查询、模式、配置快照、队列位置、时间和处理标记。[队列记录](/path/to/research-agent/reference/repositories/local-deep-research/src/local_deep_research/database/models/queued_research.py:9)

### 对本项目的建议

Pi 负责下一步推理与工具调用，应用后端负责任务状态、预算、事件、取消与重试。进度采用“当前阶段、已处理数量、最近事件”，不要把研究轮数比例包装成准确的剩余时间。

任务记录保存开始时的配置快照，事件写入后再推送给前端，刷新页面可从记录重建进度。取消要传递给模型请求、HTTP 抓取和后台解析；不能立即中断的操作应显示正在取消，并避免调度新步骤。报告生成失败应保留证据与笔记，允许从写作阶段重试。

### 不能直接照搬的部分

该应用的研究执行与线程、请求上下文、用户数据库、Socket.IO 和具体状态类型紧密结合；这些适合参考生命周期设计，不适合直接成为 Pi 适配器的一部分。线程级去重和数据库队列记录也不能自动证明崩溃后能精确恢复到任意模型调用中间位置。新项目应明确支持的恢复粒度，例如“从已完成的检索或写作阶段重新开始”。

源码中的基准表现与默认迭代数量不作为本项目质量目标。实际停止条件、检索数量和 token 预算应由中文文档与真实研究问题的评估结果确定。

## 汇总为本项目的设计约束

1. 能力模块接受自有请求结构并返回自有结果结构，不接受 Pi、LangChain 或 UI 上下文对象。
2. 搜索候选、成功抓取的内容、证据、模型笔记、最终引用分别建模；摘要和搜索片段不能冒充已读取的全文。
3. 入库、检索、引用定位先独立跑通，再接 Pi；同一检索能力同时支撑固定问答流程和 Agent 工具。
4. 研究方法用提示词与技能表达，硬预算、访问范围、状态与取消在代码执行层约束。
5. 来源与研究产物由本项目保存，Pi 会话是运行记录之一；框架会话丢失或替换不应导致文档、证据和报告不可用。
6. 首先集成 Docling 库，其余四个项目优先借鉴设计与验收用例，避免同时引入多套完整应用和 Agent 主循环。
