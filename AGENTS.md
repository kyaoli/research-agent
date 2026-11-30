# AGENTS.md

## 环境配置

- 当前目录下的项目需要环境变量时，使用当前目录的 `.env` 文件加载配置，例如 LLM API 地址、密钥和模型名称。

## 网络服务

- 当前目录下所有项目的网络服务都必须开放到 Tailscale 地址，确保可通过 Tailscale 访问。

## 部署记录

- 部署、维护、排查体验项目时，先查阅[部署记录](docs/deployment.md)：其中记录访问地址、启动方式、配置与数据位置、验证结果和已知限制。

## 参考仓库

- [`reference/repositories/deep_research_from_scratch`](reference/repositories/deep_research_from_scratch/README.md)（[GitHub](https://github.com/langchain-ai/deep_research_from_scratch)）：LangChain 的深度研究入门示例，通过五个 notebook 逐步构建研究系统。可从 `notebooks/` 查阅研究范围界定、研究代理、MCP、监督代理和完整流程，`src/` 包含相关源码。
- [`reference/repositories/gpt-researcher`](reference/repositories/gpt-researcher/README-zh_CN.md)（[GitHub](https://github.com/assafelovic/gpt-researcher)）：GPT Researcher 深度研究代理项目，支持网络与本地资料研究及报告生成。核心代码位于 `gpt_researcher/`，多代理实现位于 `multi_agents/` 和 `deep_agents/`，文档与测试分别位于 `docs/` 和 `tests/`。
- [`reference/repositories/kotaemon`](reference/repositories/kotaemon/README.md)（[GitHub](https://github.com/Cinnamon/kotaemon)）：开源 RAG 文档问答应用，支持文档上传与索引、全文和向量混合检索、重排，以及带引用的回答和 PDF 原文高亮。可从 `libs/ktem/ktem/index/file/pipelines.py` 查阅文档入库与检索，从 `libs/ktem/ktem/reasoning/simple.py` 查阅问答与引用流程。
- [`reference/repositories/docling`](reference/repositories/docling/README.md)（[GitHub](https://github.com/docling-project/docling)）：开源文档解析与切分库，支持 PDF、Word 等格式，可提取阅读顺序、表格结构、页码和版面坐标。转换入口位于 `docling/document_converter.py`，可从 `docs/examples/hybrid_chunking.ipynb` 和 `docs/examples/rag_langchain.ipynb` 查阅结构化切分与 RAG 集成示例。
- [`reference/repositories/local-deep-research`](reference/repositories/local-deep-research/README.md)（[GitHub](https://github.com/LearningCircuit/local-deep-research)）：本地部署的深度研究应用，支持多个模型和搜索引擎；核心源码在 `src/local_deep_research/`，Web 安装说明在 `docs/install-pip.md`。
