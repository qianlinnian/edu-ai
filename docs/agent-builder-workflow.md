# Agent Builder 与 LangGraph 运行时

## 从画布到运行

Agent Builder 的画布会保存为 `nodes` / `edges` JSON。后端校验后，将每个节点编译为 LangGraph `StateGraph` 的一个步骤，将连线编译为固定边或条件边。执行顺序由连线决定，与节点在 JSON 中的排列、画布坐标无关。

LangChain 的 `BaseChatModel` 适配器、Runnable 和 `StrOutputParser` 负责模型调用及流式输出，继续复用现有 DashScope、DeepSeek、智谱凭据配置。文本对话统一使用原生 AsyncOpenAI 兼容接口；客户端与流的生命周期由异步上下文栈管理，取消时单次传递取消并屏蔽清理中的重复取消，避免泄漏连接。模型凭据不进入图状态或发布快照。

## 使用方式

1. 进入 Agent Builder，选择课程和模板。
2. 配置节点并连接输入、处理步骤和输出。普通节点只连接一个后继；需要分支时添加条件节点。
3. 点击“预览”，输入测试问题，再点击“试运行当前画布”。
4. 查看实际执行路径和逐节点结果；本次经过的节点会显示绿色边框。试运行会调用模型，但不保存草稿、不发布流程、不写入聊天或正式成绩。
5. 保存用于持久化草稿；发布用于生成独立运行快照。发布后，普通聊天和流式聊天均运行该快照。

本地数据库使用 `docker compose up postgres -d` 启动。运行 API 时仍需按照主 README 配置模型服务。

## 节点及数据流

| 节点 | 实际行为 | 主要配置 |
| --- | --- | --- |
| `input_node` | 将本次用户输入设为当前文本 | 名称 |
| `rag_node` | 使用当前文本检索当前课程，将资料存入检索上下文；保留当前文本 | `course`、`topK`（1–50）、`similarity`（0–1） |
| `llm_node` | 使用系统提示、最近对话、当前文本和已检索资料生成回答；回答成为下游文本 | `model`、`systemPrompt`、`temperature`、`maxTokens` |
| `condition_node` | 根据声明式条件选择一个出口，不修改当前文本 | `condition=has_context` 或 `contains`；后者需要 `value` 关键词 |
| `grading_node` | 将当前文本作为待批改内容，返回评分、评语等 JSON；JSON 成为下游文本 | 作业要求 `description`、`maxScore`、`rubricText`、`referenceAnswer`、模型配置 |
| `analytics_node` | 查询当前课程学情，将 JSON 结果传给下游 | 学生只能读取自己的数据；教师/管理员读取课程汇总，身份由服务端授权上下文提供 |
| `exercise_node` | 根据配置主题或当前文本生成练习，JSON 数组成为下游文本 | `topic`、`difficulty`（1–5）、`count`（1–10）、模型配置 |
| `output_node` | 将当前文本作为最终回复 | 名称 |

模型节点可使用不同模型串联；下游模型读取上游回答。批改和练习节点是工作流内的文本处理步骤，不会自动创建作业提交、写入正式成绩或持久化题目到题库。正式教学业务仍通过原有作业和练习接口完成。

RAG 相似度使用 `1 - cosine_distance`，在数据库查询中按最低阈值过滤，再返回最多 Top-K 条。没有 RAG 节点时，不会调用检索。RAG 放在模型节点之后，不会影响已经生成的回答。

## 条件分支示例

```text
输入 → 知识检索 → 是否检索到资料？
                     ├─ 是 → 依据资料回答 ──┐
                     └─ 否 → 通用课程回答 ──┴→ 输出
```

条件节点底部左侧出口为“是”（`sourceHandle: "true"`），右侧为“否”（`sourceHandle: "false"`）。两条连线必须分别保留这两个 handle。每次只执行被选中的分支；未被选中的模型不会调用。关键词判断不区分大小写，读取上游当前文本，不执行任意表达式或代码。

## 保存、发布与旧流程

- 草稿可以暂时存在未连线的节点，但必须具有合法配置、一个输入和一个输出。
- 发布及试运行要求：所有节点均从输入可达、可以到达输出，且图中无环。条件节点恰好有两个指定出口，其余非输出节点恰好有一个后继。
- 支持最多 64 个节点、128 条连线。当前支持顺序执行与互斥条件分支，不支持并行分发/汇聚、循环、任意代码节点或中断恢复。
- 发布将图和默认系统提示、模型参数复制到 `AgentInstance.config`，设置 `workflow_mode = "langgraph"`。后续保存草稿不会覆盖发布快照，课程能力开关也从快照读取。
- 更换 Agent 所属课程会清除已发布快照并停用 Agent，需要针对新课程重新校验和发布。
- 旧的 `mapped_qa_pipeline` 配置仍使用兼容问答入口。需要在 Builder 中重新发布后才切换到 LangGraph。过去孤立摆放的批改、学情、练习节点必须连接成执行流程，或删除；不再作为装饰性的能力开关发布。
- 新 Agent 与工作流在发布前均为非活跃草稿；更新接口不能绕过发布激活。历史 `mapped_qa_pipeline` 的首次草稿编辑会冻结原有正式模型、检索参数和能力开关。
- 保存与发布都先锁定 Agent 行并刷新状态，防止并发保存覆盖新发布快照。无需新增数据库表或迁移数据库结构。

## 接口与流式输出

`POST /api/v1/agents/workflows/preview` 接收：

```json
{
  "course_id": 9,
  "message": "请解释递归",
  "workflow_dag": { "nodes": [], "edges": [] }
}
```

上面空图仅展示请求结构，实际请求必须提供通过校验的画布。接口只允许管理该课程的教师或管理员调用，返回 `response`、`trace`、`node_outputs`。试运行总时限 90 秒，超时返回 504；节点执行失败返回 502。已提交给模型供应商的请求可能仍按供应商自身的超时设置结束。

学生客户端通过 `/agents/capability?course_id=...` 获取已发布能力摘要，不读取完整画布、参考答案或提示词。完整工作流读写只允许课程管理者。

正式聊天沿用 `/chat/send` 和 `/chat/send-stream`。流式接口增加 `node_start`、`node_end`、`node_error` 事件，并保持 `chunk`、`done`、`error` 事件兼容。只有最终回答的文本进入聊天回复；中间模型输出保留在节点结果中，不混入最终 token 流。

普通数据库请求使用 FastAPI 的函数生命周期依赖，在成功响应之前完成提交。流式请求显式采用请求生命周期，并在断连时先关闭模型/执行图，再释放数据库会话。对外流式错误仅返回固定错误码和可操作提示，不包含供应商内部诊断。

会话历史继续保存在现有聊天表中。本次重构没有引入 LangGraph checkpointer 或跨请求的图执行状态恢复。

## 代码入口与验证

- `backend/agent_core/workflow.py`：纯工作流规则与发布快照构建。
- `backend/agent_core/graph_runtime.py`：StateGraph 编译、节点处理与事件流。
- `backend/agent_core/langchain_model.py`：LangChain 模型适配器。
- `backend/agent_core/factory.py`：统一运行配置及引擎选择。
- `frontend/src/pages/AgentBuilder/workflow.ts`：画布数据、默认配置和前端校验。

```powershell
conda run -n edu python -m pytest backend/tests/test_graph_runtime.py backend/tests/test_agent_platform_contracts.py backend/tests/test_chat_route_contracts.py backend/tests/test_chat_streaming_support.py -q
cd frontend
npm test
npm run lint
npm run build
```

执行图测试使用替代模型服务，实际运行 LangChain 和 LangGraph；模型适配器另以真实 AsyncOpenAI + HTTPX MockTransport 覆盖请求参数、流帧和 ASGI 风格取消。覆盖连线顺序、分支、RAG 参数、结构化节点、并发隔离、发布快照、试运行权限和聊天接口。测试通过不代表已经验证外部模型服务的账号、网络或回答质量。

实现参考：[LangGraph Graph API](https://docs.langchain.com/oss/python/langgraph/graph-api)、[LangGraph Streaming](https://docs.langchain.com/oss/python/langgraph/streaming)、[LangChain BaseChatModel](https://reference.langchain.com/python/langchain-core/language_models/chat_models/BaseChatModel)。

## 模型网关与依赖

模型配置支持选择预设或输入完整模型 ID，不再受前端固定列表限制。后端始终从 `backend/.env` 读取配置，与启动目录无关；已有进程需重启后读取更新。课程没有已索引分块时，RAG 直接返回空上下文，不调用 Embedding。试运行结果只在图配置、连线、课程或测试输入改变时失效，节点尺寸、选中状态和执行高亮不会清掉结果。

2026-12-06 已使用真实 `deepseek-flash`、`glm-4` 完成鉴权及九项接口验收：连线顺序、上游结果传递、改线、条件两个出口、空课程检索、批改/练习/学情结构化输出，以及草稿与发布快照隔离、重新发布和 SSE。另在实际 AgentBuilder 页面确认 DeepSeek 输出 `7` 后传给智谱得到 `42`，展示四节点路径，并验证修改输入清除旧结果。独立 TCP 连接也收到相同顺序的节点事件、答案 `42` 和最终 `done`。该短答案仅产生一个文本 chunk，不代表已验证长答案的多 chunk 表现。按本轮要求跳过通义及有资料课程的真实 Embedding/RAG，未声称它们通过。

可显式复跑真实接口验收（会调用供应商）：

```powershell
python backend/script/verify_live_agent.py --model deepseek-flash --providers zhipu,deepseek --skip-embedding-rag --report .task-state/live-agent-report.json
```

脚本使用一次性签名密钥、正常鉴权和随机 PostgreSQL schema，最后删除自建 schema；报告只包含合成数据、执行路径和脱敏状态。`serve_live_canvas.py` 可启动默认 15 分钟的临时页面后端，打印专用 Vite 配置与 URL；依照输出在 frontend 运行 `npm run dev -- --config <配置文件>`。它只监听回环地址，限制 Host、Origin 和具体测试路由，不放行认证、资源上传或删除接口。使用结束后 POST `http://127.0.0.1:8015/__live_fixture__/stop`，停止对应 Vite 进程，并确认 `cleanup_complete`；异常退出应人工核查自建 schema 和生成的三个画布文件。后端 Docker 构建上下文排除 `.env` 系列配置、本地虚拟环境及缓存。

FastAPI、LangChain 和 OpenAI SDK 的版本约束与本次验证环境对齐；安装依赖还需以 `pip install --dry-run --ignore-installed -r backend/requirements.txt` 检查干净解析，不能仅用当前环境的 `pip check` 代替。

文本对话可通过 `DASHSCOPE_BASE_URL`、`ZHIPU_BASE_URL`、`DEEPSEEK_BASE_URL` 配置对应官方兼容网关；默认使用现有北京通义、智谱和 DeepSeek 地址。`LLM_REQUEST_TIMEOUT_SECONDS` 默认 60 秒，不做隐式自动重试。Embedding 保留原有模型与向量维度，不因本次对话接入重构而切换索引模型；地域、模型账号及网络连通仍需真实配置验证。

DeepSeek 新配置使用 `deepseek-flash`；旧快照中的 `deepseek-chat` / `deepseek-reasoner` 在出站时分别映射到 Flash 的普通/思考模式，不改写已存快照。依据：[当前模型接口](https://api-docs.deepseek.com/)、[旧模型退役公告](https://api-docs.deepseek.com/zh-cn/news/news260424/)。三家兼容协议参考：[通义](https://www.alibabacloud.com/help/en/model-studio/compatibility-of-openai-with-dashscope)、[智谱](https://docs.bigmodel.cn/cn/guide/develop/openai/introduction)。

PostgreSQL 的发布/保存交错另有集成回归，默认不随离线单元测试运行。开启本地数据库后可显式执行：

```powershell
$env:EDUAI_TEST_POSTGRES = '1'
$env:PYTHONPATH = (Join-Path (Get-Location) 'backend')
conda run -n edu python -m pytest backend/integration/test_publication_concurrency.py -q
```

该用例在随机命名的 `codex_test_<uuid>` schema 中创建测试表，结束时只清理该 schema，不读写已有课程数据；覆盖“保存请求先加载 V1，V2 发布后再保存”不会回滚快照。

## 正式教学业务的评分与课程边界

正式作业总分和各维度分统一使用该作业的实际点数，不把20分制作业的16分再次按百分制缩小。模型提示与worker共用评分维度定义，200分制及代码类作业也遵守相同口径。无法解析的空提交、缺失或非法分数、模型调用失败均进入有界重试，耗尽后标为失败，不以内容长度或附件存在性猜测正式成绩，也不写入学情。失败提交可由该课程教师显式重试；已有正式结果不会被重复消息覆盖。历史成绩不会因此自动重新计算。

练习生成、作业知识点与知识点父节点必须属于当前课程；即使旧数据或模型输出混入外课知识点，学情写入仍按课程再次过滤。生成接口只返回题目；学生提交非空答案后才取得参考答案与解析。

这些边界已用真实内存关系数据库与完整 Agent→worker 评分链路回归。历史重复学情约束仍需单独审计与迁移。

## 持久后台任务与故障恢复

迁移 `bd4e72f19a31` 新增 `background_jobs`。作业、资料和任务意图同事务提交，HTTP 不再同步调用 Broker。派发器逐条预约、发送任务 ID；未认领或消息丢失的意图会再次通知。通知次数与执行次数分开，Redis 断线不消耗模型重试预算，也不会丢掉已经接受的提交。慢队列不会因为整批预留挤占另一队列的派发机会。

worker 以短事务认领 660 秒租约，在事务外读取文件、调用模型和生成向量，再按 token、状态和数据库时钟确认当前所有权。结果、分块、批注、学情与任务终态一起提交。过期 worker 的成功和失败均不能覆盖接管后的结果。默认最多执行 3 次，失败按 30 秒递增退避；耗尽后业务状态变为 failed，教师可显式重试作业。Celery 在 Linux prefork 下设置 540 秒软时限和 600 秒硬时限；Windows solo 不支持这些时限，但租约仍隔离迟到写入。

同课程后台写入以 Course `FOR NO KEY UPDATE` 串行，再锁业务目标和任务；删课/删资料采用 Course `FOR UPDATE`，避免删除后后台重建分块。NO KEY UPDATE 同时允许普通课程外键写入，避免与学生练习/预警形成锁环。模型期间编辑评分输入会重排任务，不把旧输入的结果作为正式成绩。

升级时先暂停旧 API/Worker 接收新任务，等待旧实现的运行任务结束，再迁移并同时启动新 API、Worker 和派发器；旧代码的运行进程不受新 token 保护。历史 pending/processing 且从未有任务记录的数据可人工审计后执行以下有界补录，每次每类最多 100 条，可重复执行直到计数为零；已有任务历史或正式成绩不会因此重新排队：

```powershell
cd backend
python -m workers.dispatcher --reconcile-existing --once
```

集成验收通过独立 PostgreSQL schema 的实际迁移和多连接操作验证唯一活动任务、重复消费、过期接管、正式成绩/学情原子写入及课程外键锁兼容；另用实际 Celery Redis 连接失败验证持久意图保留。普通测试以真实内存关系数据库覆盖业务与任务一起回滚、重试耗尽、删除期间的迟到分块及提交回执丢失时保留输入对象。真实 LLM 仍需供应商密钥配置后验证。对象清理另在独立临时桶中验证实际 MinIO 删除与重复执行。

上传与处理均限制为 32 MiB，MinIO 请求有连接/读取超时；OCR 传入独立 API key 和请求超时，不记录供应商原始诊断。数据库提交回执不明确时保留对象，避免误删可能已被引用的文件。上传孤儿预约仍属于下一阶段。

## 后续可靠性改进计划

接续本轮课程和评分修复，优先采用现有 PostgreSQL / Redis / Celery 的事务 outbox，而不增加基础设施：

1. 持久派发、短事务和租约恢复已实施；保持 Broker 故障、重复/丢失消息、过期接管及真实 PostgreSQL 的回归。
2. 持久删除已实施：数据库删除与对象清理任务同事务提交，整课覆盖课程资料和作业附件，清理失败保留任务并有界重试。清理 worker 独立于已删除课程，按任务存储的精确 bucket/key 执行；全局资料/提交引用仍存在时保留对象。共享历史键的最后引用与旧清理取消之间，以活动任务行锁及重插避免丢失清理。`cleanup_pending` 表示排队，`minio_deleted` 不提前声称已删除；版本桶只确认逻辑删除，物理旧版本遵守桶策略。上传孤儿预约尚未实施，需同时解决上传截止、宽限期、提交不明确和迟到 PUT 的延迟复查。
3. 选课与掌握度的联合唯一约束及锁行更新已实施（迁移 `d87a9c2f61e4`）。迁移在同一事务内锁表并检查重复，线上和离线 SQL 均由部署数据库执行审计；存在重复会明确中止，不改写历史 EMA 或计数。选课与 seed 使用相同 ON CONFLICT 语义，退课用 DELETE RETURNING；压测初始化仍准确统计新增链接。练习与批改先幂等初始化掌握度，再按知识点 ID 顺序锁行刷新并调用同一 EMA，防止丢失更新；模型里的同一整数知识点别名只贡献一次，最后评估时间不倒退。创建练习作答前持 Course KEY SHARE，允许后台 NO KEY UPDATE，同时避免删课与题目/预警外键的锁环。

验收需包括 Broker 故障、消息重复/丢失、租约过期后的旧结果、提交失败、对象清理失败，以及 PostgreSQL 多连接并发。上传孤儿预约尚未实施。课程 Agent 历史重复也需独立处理，不能任意删除或停用既有 Agent。学习状态的实际 PostgreSQL 回归涵盖重复迁移中止且保留原行、seed 与 API 同时选课、首次/已有掌握度上练习与正式批改的两次贡献、陈旧会话刷新，以及练习提交与删课交错；不能以 SQLite 状态测试代替并发验收。

## Agent 课程准入与聊天短事务

创建 Agent 时在课程 `FOR NO KEY UPDATE` 锁内检查已有实例并插入；显式改绑先按课程 ID 排序锁源/目标，再锁并刷新 Agent。初读的源课程已变化则返回 409，避免陈旧请求再次转移。目标已有任意 Agent（包括草稿）也返回 409。省略 `course_id` 或同课程的普通编辑不改变历史重复记录，显式 `course_id: null` 返回验证错误。

仅空白、未激活、`workflow_mode=draft` 且没有任何工作流或现存聊天会话的 Agent 可以改绑。活动和非活动历史都保留；已有课程内容应通过新建目标课程 Agent 处理，不把原 DAG、参考答案或聊天历史带到其他课程。源、目标课程均重新检查管理权限。当前历史重复实例未删除或停用，因此这里提供应用写入口的并发准入，不宣称已经能对历史表增加全量唯一约束。

聊天准备事务先锁课程 KEY SHARE，再锁 Agent SHARE 并刷新绑定/发布状态，最后写会话和用户消息。流式与非流式均在调用模型前提交；模型失败时保留已经接受的用户消息。回复保存使用新的短事务，按 Course KEY SHARE→ChatSession FOR UPDATE 检查父行。生成期间课程或会话已被删除，非流式返回 404，流式返回既有通用错误事件，不写孤立消息。整课删除先按 ID 锁齐 Agent、会话，再删消息；单会话删除同样先锁父会话，以免扫描子消息后才等待父行形成死锁。

`backend/integration/test_agent_binding_concurrency.py` 使用实际 PostgreSQL 覆盖 create/create、create/rebind、双改绑争抢、同一 Agent 陈旧源课程、源/目标删课、旧课程聊天重读、工作流与改绑双向权限、模型期间锁释放、迟到回复和单会话/整课删除的父子锁顺序。普通关系测试另覆盖历史工作流/会话拒绝转移、双边权限、同课历史重复可编辑与空白草稿可改绑。旧 `backend/script/init_test_data.py` 已停用，执行时退出 2 并提示使用 seed 与 Agent API；它不再以旧表结构和直接 SQL 创建重复活动 Agent。
