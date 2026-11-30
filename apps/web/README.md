# 文档研读台（阶段 1）

React + TypeScript 页面与 FastAPI 使用同一个地址。构建时不读模型配置，浏览器也不需要模型或向量库凭证。从项目根目录构建：

```sh
npm ci --prefix apps/web
npm run build --prefix apps/web
```

FastAPI 读取 `apps/web/dist/`。如果应用在首次构建之前已启动，需重启一次以挂载构建资源。启动和 Tailnet 地址见 [部署记录](../../docs/deployment.md)。

可以顺着一次提问读代码：

1. [App.tsx](src/App.tsx) 把会话 ID、问题和勾选的文档 ID 交给 [api.ts](src/api.ts)。没有勾选时发送空数组。
2. [hooks.ts](src/hooks.ts) 订阅该任务的普通 SSE 消息。草稿只用于进度反馈；断流时继续查任务，连接恢复时按事件序号去重。
3. 任务完成后，页面读取已保存的任务结果和会话历史。[Answer.tsx](src/Answer.tsx) 把可信的引用编号显示为按钮，不插入模型产生的 HTML。[Sources.tsx](src/Sources.tsx) 展示片段和原文位置；PDF 借助浏览器原生预览跳页，其他格式可下载。侧栏按常见 A4 或 Letter 竖版估算缩放；横向或非标准页面可调整缩放，也可点击「新标签页打开」使用浏览器的原文控件。
4. 刷新后仍可打开历史，因为对话保存在后端。浏览器本地只保存当前资料库和会话的选择。

新版页面先通过 `/api/auth/me` 恢复身份。账号、Demo 与只读示例库的浏览器验收使用 `PHASE1_BROWSER_URL`，详见[阶段验收](../../docs/postgres-tenancy.md)。

用隔离测试实例运行浏览器验收。它使用合成资料，会建测试资料库、上传/重建/删除其中的文档，并发起一次真实问答：

```sh
RESEARCH_TEST_STORAGE_STATE='/path/outside/repo/reader.json' STAGE1_URL='http://<测试实例的Tailnet地址>:<端口>' npm run test:browser --prefix apps/web
```

默认使用系统 Chrome。需要看到原生 PDF 预览时可在 Linux 上加 `STAGE1_HEADED=1` 并使用桌面显示或 `xvfb-run`。设置 `STAGE1_EVALUATION_BASE` 为已完成评测的合成资料库名称可额外验证 DOCX 引用下载和无来源提示。测试输出在 `artifacts/stage1/`。

## 阶段 2A 的 Agent 查证

提问区保留原有「文档问答」。切到「Agent 查证」可以查看多次工具调用。联网默认关闭。开启后可以按域名和发布时间筛选，也可以在空资料库里只查网页。

[QuestionMode.tsx](src/QuestionMode.tsx) 收集模式、联网权限和网页筛选。[AgentTrace.tsx](src/AgentTrace.tsx) 按任务尝试读取已保存的工具事件，并与实时事件按序号合并。展开回答下的「查证过程」可看模型调用次数、工具名称、工具查询、结果数量和截断状态。搜索候选只显示在过程里，抓取后的快照才可作为网页引用。

阶段 2A 的隔离构建和浏览器验收可以从项目根目录运行：

```sh
npm run build --prefix apps/web -- --outDir ../../artifacts/stage2a/web-dist
STAGE2A_URL='http://<隔离实例的Tailnet地址>:18114' STAGE2A_EVALUATION_BASE='<混合评测资料库名称>' \
  npm run test:browser --prefix apps/web -- stage2a.spec.mjs
```

隔离实例通过 `RESEARCH_WEB_DIST` 指向隔离构建。第一个浏览器用例使用合成响应来验证开关、筛选和旧尝试。第二个只读复用隔离实例已经保存的真实混合回答，核对查证过程、原文跳转、网页快照、刷新恢复和窄屏。两个用例都不发起模型请求。

## 阶段 2B 的深度调研

选择「深度调研」后，在提问框填写研究目标。文档勾选与网页筛选沿用现有规则，切换模式会关闭联网。提交后显示后台保存的资料范围、笔记版本、子问题、发现、证据缺口和来源矛盾。报告和笔记可以打开已保存的引用来源；报告标记为「完整报告」或「部分成果」，有报告时可以下载附来源定位的 Markdown。取消或综合失败后，打开原会话可查看之前已经保存的工作。

[ResearchProgress.tsx](src/ResearchProgress.tsx) 在任务运行时读取保存的工作，终止后再取一次正式记录；刷新浏览器会重新读取后台数据。以下命令构建到阶段 2B 的独立目录，用 Playwright 的请求拦截提供合成 API 响应并回归阶段 2A 控件。测试不启动后台服务、不调用模型，也不验证实际模型生成质量。

```sh
npm run build --prefix apps/web -- --outDir ../../artifacts/stage2b/web-dist
STAGE2B_FIXTURES=1 npm run test:browser --prefix apps/web -- stage2a.spec.mjs stage2b.spec.mjs -g 'fixture:'
```

## 阶段 3 的任务和报告

对话标题旁的「任务列表」显示当前资料库的所有运行尝试。连接断开时页面回读已保存的状态。提交响应丢失后，同一浏览器标签页保留该提交的编号以查询结果。需要重新发送时，保持原问题和范围。任务可取消，终止后可重新尝试。后端确认兼容的检查点可用时，列表也提供「从检查点续跑」。

「查看报告版本」和下载只读取已发布的历史成果。点击「生成新版报告」并确认会开始新的调研尝试，可能产生模型费用。任务详情的耗时包含排队，模型费用取决于后台配置的单价和用量记录。

### 浏览器验收

从项目根目录运行合成测试，浏览器请求均由测试拦截。

```bash
npm --prefix apps/web run build -- --outDir "$PWD/artifacts/stage3/web-dist"
STAGE3_FIXTURES=1 npm --prefix apps/web run test:browser -- stage3.spec.mjs
```

对于已保存的报告，填写工作台地址与所选任务 ID。测试阻止浏览器发出写入请求，检查历史报告及导出，并核对任务轨迹在操作前后相同。

```bash
STAGE3_URL=http://<tailscale-ip>:18111 STAGE3_TASK_ID=已保存的报告任务ID \
npm --prefix apps/web run test:browser -- stage3-live.spec.mjs
```
