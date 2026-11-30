# 阶段 3 工作台备份与恢复

本工具适用于旧版 SQLite 业务库。新版 PostgreSQL 部署须备份数据库、检索目录与匹配的向量集合，统一恢复点见[阶段验收](postgres-tenancy.md)。

备份包含三份 SQLite 数据库和数据库所引用的原始文档、解析结果及存在的解析缓存。对话、任务与事件、已发布报告、研究检查点、词法索引和网页快照都随数据库保存。逻辑删除的文档原件仍在备份范围内。备份有原文和报告访问权限时，应按相同权限管理和传输。

备份取用工作台的 `.workbench.lock`。备份期间应保持源工作台及直接写入该数据目录的维护程序停止。脚本专用的 SQLite 副本通过 SQLite Backup API 生成，源 WAL 中已提交的数据会进入副本。清单记录逐文件 SHA-256 和长度。环境配置和凭据、上传临时文件、SQLite WAL/SHM、应用锁、向量索引和模型权重分别由运行环境管理。恢复所用的备份目录须由可信的备份流程提供，校验清单用于检查完整性。

## 创建备份与恢复副本

在项目根目录使用已同步依赖的虚拟环境。准备好输出路径的父目录，两个目标目录需尚未创建。以下命令以临时演练数据为例。

```bash
.venv/bin/python scripts/stage3_backup.py backup \
    --data-dir /path/to/offline-state \
    --output /path/to/backup-snapshot

.venv/bin/python scripts/stage3_backup.py restore \
    --backup /path/to/backup-snapshot \
    --data-dir /path/to/restored-state
```

备份和恢复先写目标同一文件系统上的暂存目录，再一次性发布校验通过的目录。恢复会核对文件路径、哈希、SQLite 完整性和原文与数据库登记的对应关系。存在哈希不匹配、符号链接或必要文件缺失时，恢复失败且目标目录不会发布。恢复目录内的 `stage3-restore.json` 是向量重建用的核验清单。

## 重建独立的 Qdrant 集合

在启动恢复副本前执行重建。脚本要求指定 Qdrant 地址与独立集合，并检查恢复目录当前仍与备份相符。使用根目录 `.env` 已配置的 Qdrant 地址时，脚本可读取相应的 API 密钥。若使用另一个实例，将其地址与对应密钥作为该次命令的 `RESEARCH_QDRANT_URL` 和 `RESEARCH_QDRANT_API_KEY` 环境变量注入。应用选择的主数据目录与主集合继续由现有环境配置识别。

```bash
.venv/bin/python scripts/stage3_backup.py rebuild-vectors \
    --data-dir /path/to/restored-state \
    --qdrant-url http://TAILSCALE_IPV4:18112 \
    --collection research_restore_drill
```

默认按备份记录的 Embedding 模型重建向量。旧备份使用 BGE small zh v1.5。模型与当前配置一致时可复用 `RESEARCH_EMBED_MODEL_PATH`，也可用 `--embed-model-path` 指向对应的本地 ONNX 目录。同模型重建保留证据 ID、索引代号和库 namespace，并核对 Qdrant 点数与 SQLite 活动证据数。

要将保留历史对话和引用的恢复副本迁至多语言模型，在上述重建命令追加 `--embed-model sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2 --embed-model-path runtime/retrieval-models/multilingual`。迁移会使用独立 namespace 隔离向量清理，证据和引用 ID 继续有效。脚本校验新集合的点数后，才把模型名与 namespace 一起写入恢复副本。此时该副本已有新的元数据摘要。需要重复演练时从原备份恢复到另一新目录。启动副本时同时配置新的资料路径、集合、`RESEARCH_EMBED_MODEL` 和权重路径。

已有目标集合会导致重建拒绝执行。远端写入中断后，可能保留一份尚未完成的新集合。此时使用另一个新的集合名重试，成功后选用经过核验的集合。恢复副本的工作台以隔离端口启动，显式设置 `RESEARCH_DATA_DIR`、`RESEARCH_QDRANT_URL`、`RESEARCH_QDRANT_COLLECTION` 与相应密钥。检查原文、历史报告下载、研究检查点以及一条已知来源的检索，确认引用仍指向相同的证据 ID。

报告导出的 PDF 使用 MuPDF 内置的 CJK 字体，DOCX 在样式中指定 Microsoft YaHei，实际替换字体由打开文件的应用决定。解析缓存的复用仍由应用按版本、来源指纹、解析环境和有效期检查。
