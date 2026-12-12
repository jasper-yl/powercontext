# 系统设计：Artifact 后台处理的多节点消费

| 项 | 内容 |
| --- | --- |
| 设计源 | [RFC 3013（中文）](../rfcs/3013-distributed-artifact-processing.md) |
| 修订对象 | [RFC 1515：Artifact 后台处理调度](../rfcs/1515_artifact_processing_supervisor.md) |
| 文档状态 | 设计提案，尚未实现 |
| 日期 | 2026-12-08 |
| Language | 中文（技术术语保留英文原文） |
| 代码基线 | `master` 的 `c5c470716` |

RFC 定义契约和取舍；本文说明现有实现是什么样、每一处要怎么改、依据的实测数据，以及实施和测试的安排。
文中的代码位置都相对于 `src/powercontext/builtin/`。

## 1. 目标与范围

目标：

1. 多个节点并发处理同一制品的不同 Scope。
2. 只部署数据库即可使用，不强制引入中间件。
3. 发现查询的成本与 Scope 总数无关。
4. 单节点和多节点一套代码。

不在范围内：

- 部署级并发上限、登记续期。
- 把 Topic Memory 迁移到 `ScopeInvocation`。
- 改变任何处理器的业务流程、Source 消费或发布逻辑。

## 2. 现有实现

### 2.1 表

**`pc_artifact_processing_intents`**（`persistence/tables.py`，仓储 `persistence/processing_intents.py`）

每个制品处理器的每个 Scope 一行，完成后保留。

| 列 | 含义 |
|---|---|
| `binding_name`, `scope_id` | 主键 |
| `pending_sequence` | 全局递增序号，唯一。行创建时从 `pc_artifact_processing_sequences` 分配 |
| `dirty_generation`, `clean_generation` | 领域输入计数。约束 `clean <= dirty` |
| `requested_generation`, `handled_generation` | 调用请求计数。约束 `handled <= requested` |
| `last_auto_scan_generation` | 该行最近一次被哪一轮自动扫描准入 |
| `consecutive_dream_attempts` | Dream 连续尝试次数，上限 4 |

唯一的二级索引是 `(binding_name, pending_sequence)`。

修改这些计数器的仓储方法：

| 方法 | 调用方 | 改动 |
|---|---|---|
| `ensure` | 首次登记 Scope | 插入一行，计数器全为 0 |
| `mark_dirty_many` | 领域写入路径，与业务写入同一事务 | `dirty_generation` 加 n；行不存在时先插入 |
| `request` | 显式请求（插件采集、Topic Memory 立即刷新等） | `requested_generation` 加 1 |
| `admit` | master 的自动扫描 | dirty 大于 clean 且 requested 等于 handled 时，`requested_generation` 加 1 |
| `acknowledge` | 处理器完成时 | `handled_generation` 追平；可选地推进 `clean_generation` |
| `scan` | master 的两种扫描 | 只读。按 `pending_sequence` 分页，可加 `requested_only` 或 `dirty_only` 过滤 |
| `pending_observation` | master 每 30 秒一次 | 只读。统计 requested 大于 handled 的行数 |

**`pc_artifact_processing_leases`**（仓储 `persistence/supervision.py`）

每个逻辑 Supervisor 一行：`supervisor_group`、`holder_id`、`supervisor_generation`、`lease_expires_at`。
`require_fence` 在调用方事务中以 `FOR UPDATE` 锁定该行，并校验持有者、代次和未过期。时间取 `database_utc_now`。

**`pc_artifact_processing_binding_states`**

每个制品一行，保存自动扫描的进度：是否在进行、扫描代次、冻结的序号上界、上次调度检查点。本文不改动。

**`pc_topic_memory_work_budgets`**（仓储 `persistence/topic_memory_budget.py`）

Topic Memory 独有。按 Source 区间记录一次处理窗口的尝试次数、请求数和 token 数。其中 `supervisor_group`、
`supervisor_generation`、`holder_id` 三列保存开始这次尝试的 Supervisor 任期，`processing_status.py` 和
`persistence/topic_memory_recovery.py` 用它们与 Lease 行比较，判断"这次尝试是否仍在进行"。

### 2.2 Supervisor 循环

`runtime/artifact_processing.py` 的 `ArtifactProcessingSupervisor`。只有持有 Lease 的实例执行 `_cycle`，
对每个制品依次：

| 步骤 | 方法 | 行为 |
|---|---|---|
| 回收 | `_reap` | 处理已退出的 Worker 进程：核对完成确认、分类失败、写入内存退避 |
| 发现 | `_discover_requested` | 事务中校验任期，`scan(requested_only=True)` 读一页，放入内存就绪队列 |
| | `_discover_automatic` | 到调度间隔时开始一轮自动扫描，`scan(dirty_only=True)` 分页并 `admit` |
| 积压观测 | `_observe_pending_requests` | 每 30 秒调用 `pending_observation` |
| 激活重试 | `_activate_retries` | 把到期的退避项放回就绪队列 |
| 派发 | `_dispatch` | 从就绪队列取出，做调用准入过滤和领域阻塞检查，启动 Worker 进程 |

相关常量：

| 常量 | 值 | 含义 |
|---|---|---|
| `_OCEANBASE_TICK_SECONDS` | 1.0 | 扫描间隔，不可配置 |
| `_OCEANBASE_LEASE_SECONDS` | 15.0 | Lease 时长 |
| `_DISCOVERY_PAGE_SIZE` | 100 | 扫描页大小，也是就绪队列上限 |
| `_DISCOVERY_TIMEOUT_SECONDS` | 2.0 | 一次发现的超时；连续 3 次失败后该制品标记为降级 |
| `_RETRY_BASE_SECONDS` / `_RETRY_CAP_SECONDS` | 30 / 1800 | 退避起点和封顶 |
| `_RETRY_STATE_LIMIT` | 1000 | 内存退避记录的上限 |
| `_BLOCKED_CHECK_SECONDS` | 300 | 领域阻塞的重查间隔 |
| `_CONTROL_CONFLICT_RETRY_SECONDS` | 0.1 | 进度冲突后的重试延迟 |

循环的唤醒方式取决于 Lease 模式：

- 多进程后端：每个 `_OCEANBASE_TICK_SECONDS` 醒来一次。显式请求可能由其他进程接受，只能靠周期查询发现。
- 单进程后端：不做空闲轮询。循环在一个事件上等待，并带一个由 `_next_wake_seconds` 算出的超时。事件由
  三处触发：接受显式请求的代码调用 `wake()`、Worker 任务结束的回调、制品配置变更。超时取以下时间中最早的
  一个：内存退避记录的到期时间、阻塞的重查时间、自动扫描的下一次调度时间、积压观测的下一次时间。

两种模式下进入自动扫描事务的频率也不同。`_discover_automatic` 一进入就开启事务、校验任期（锁定 Lease 行）
并锁定该制品的调度状态行，然后才判断是否到期；没有开启自动处理的制品也一样。

- 多进程后端：`_discovery_deadline` 对它总是返回当前可发现的时间，所以每个扫描间隔、每个制品都执行一次这个
  事务，绝大多数时候只是确认没有到期。
- 单进程后端：`_discovery_deadline` 用内存中的下次调度时间 `next_schedule_at` 把关。它由上一次自动扫描事务
  按数据库时间算出；没到这个时间、没有进行中的扫描、也没有待发现的通知时，不进入 `_discover`，也就不开启
  这个事务。

在 SQLite 上 `FOR UPDATE` 不生效，仓储用一条不改变取值的 `UPDATE` 取得写锁，所以这个事务每次都是一次真实的
写事务。

内存状态 `_FamilyState` 保存：就绪队列（`ready`、`queued`）、运行中的 Worker（`running`）、退避与阻塞
（`retries`）、扫描游标、以及各项计数。失去任期时 `_lose_leadership` 取消全部 Worker 并清空这些状态。

### 2.3 执行权校验

Worker 进程收到 `ArtifactProcessingWorkAssignment`（`runtime/processing_contracts.py`）：`binding_name`、
`scope_id`、`artifact_family`、`claimed_request_generation`、`fence`、`worker_id`。`worker_id` 是每次调用新生成
的 UUID。

- 大多数处理器通过 `ScopeInvocation`（`runtime/processing_execution.py`）。它的 `guard` 在每个业务事务中先
  `require_fence`，再以 `FOR UPDATE` 读取 intent 行；`complete` 调用 `acknowledge` 后再次 `require_fence`。
- Topic Memory 不使用 `ScopeInvocation`，在 7 处直接调用 `require_fence`：`runtime/topic_memory_scope.py`
  4 处、`runtime/topic_memory_processing.py` 2 处、`persistence/topic_memory_budget.py` 1 处。

`global` 模式下所有制品的所有 Worker 进程的业务事务都锁定同一个 Lease 行。

### 2.4 制品注册的回调

`ArtifactProcessingBinding` 上与本文相关的可选回调：

| 回调 | 注册者 | 用途 |
|---|---|---|
| `automatic_scope_filter` | Profile | 自动扫描准入时过滤 Scope |
| `invocation_scope_filter` | 部分制品 | 派发前确认 Scope 仍允许调用 |
| `work_block` | 仅 Topic Memory | 派发前的领域阻塞检查，不调用模型。它在 Supervisor 校验任期的事务中、确认本地没有运行该 Scope 之后被调用，按"Worker 已停止"判断，发现额度耗尽时会插入阻塞记录（`pc_topic_memory_work_blocks`），不是只读操作 |
| `work_failure` | 仅 Topic Memory | 失败后在校验任期的事务中保存领域诊断：写入当前额度行的结束时间和错误码。Supervisor 调用它时不传尝试标识 |
| `pending_provider` | 部分制品 | 任期开始时对账，补登记遗漏的 intent |

### 2.5 状态与指标

- `family_status`：Supervisor 的只读属性，每个制品一组数字，来自 `_FamilyState`。`server/metrics.py` 定期把它
  复制为指标快照，`/metrics` 被抓取时只读快照，不访问数据库。
- 单个 Scope 的处理观察使用同一个模型 `ProcessingObservation`，由两部分组成：
  - 持久状态：`project_processing_observation` 从 intent 行的四个计数器算出 `pending`（有未完成请求）、
    `dirty`（有未处理内容）、`acknowledged` 或 `idle`。任何节点都能算。
  - 调度观察：`observe_scope(scope_id)` 是同步方法，从 Supervisor 的内存返回状态（`running`、`queued`、
    `retry_wait`、`blocked`、`idle`）和原因。只有本进程是 Leader 时才有结果，否则为空。
- 两个接口按 Scope 返回这个模型，都调用上面两个函数，组合方式不同：

  | 接口 | 路径 | 组合方式 |
  |---|---|---|
  | `GET /v1/scopes/{scope_id}/processing-status`，以及 Dashboard 的处理状态页和 Source 消费页 | `processing_status.py` 的 `status` 和 `source_consumption` | 分成两个字段返回：`invocation` 是持久状态，`executor` 是调度观察 |
  | `POST /v1/stats` 带 `include_processing` 时的 `by_scope[].processing` | `runtime/processing_observation.py` 的 `observe_processing` | 一次查询读出所选 Scope 的全部 intent 行，再用 `merge_processing_observation` 把两部分合成一条：调度观察为 `idle` 时状态取持久状态 |

- 原因的枚举有 8 个值。`waiting_capacity` 在 Scope 已排队且本节点 Worker 额度用完时产生。`waiting_schedule`
  今天没有任何代码产生：它原先在制品配置了定时扫描时对该制品下所有空闲的 Scope 输出，连没有任何内容的
  Scope 也带着它和下次扫描时间，因此被移除，枚举值和 Dashboard 文案保留了下来。

## 3. 总体结构

```mermaid
flowchart LR
    subgraph DB[数据库]
        I[(intents)]
        L[(leases)]
        QT[(队列表<br/>仅 database 队列)]
    end
    subgraph N1[节点 A：master 节点 + worker 节点]
        M[生产循环]
        W1[消费循环]
        P1[Worker 进程]
    end
    subgraph N2[节点 B：worker 节点]
        W2[消费循环]
        P2[Worker 进程]
    end
    Q{{队列实现类}}
    M -- 扫描 --> I
    M -- 续租 --> L
    M -- put --> Q
    W1 -- pop --> Q
    W2 -- pop --> Q
    W1 -- 登记 / 失败报告 --> I
    W2 -- 登记 / 失败报告 --> I
    P1 -- 业务提交 + 登记校验 --> I
    P2 -- 业务提交 + 登记校验 --> I
```

现有 Supervisor 的职责按下表拆分：

| 现有职责 | 归属 | 变化 |
|---|---|---|
| 竞选、续租 | 生产循环 | 不变 |
| 请求扫描、自动扫描 | 生产循环 | 查询改用标记列；结果 `put` 到队列，不再进内存就绪队列 |
| 退避判断 | 生产循环 | 由读取行上的 `last_report` 计算，不再保存在内存 |
| 领域阻塞检查 | 消费循环 | 在登记之后、启动 Worker 进程之前，由持有登记的节点执行（7.3）；结果写入行上的 `last_report`，生产循环只读报告 |
| 调用准入过滤 | 消费循环 | 在登记事务中执行 |
| 启动、超时、终止、回收 Worker 进程 | 消费循环 | 每个 worker 节点各自进行 |
| 失败记录 | 消费循环 | 写入行上的 `last_report` |
| 积压观测 | 生产循环 | 查询改用标记列 |

每个 `all` 和 `background` 节点都运行消费循环。持有 Lease 的节点额外运行生产循环。使用共享队列时，失去任期
只停止生产循环；使用内存队列时还要排空本地队列（第 9 节）。

## 4. 数据模型变更

### 4.1 intents 表

```sql
ALTER TABLE pc_artifact_processing_intents
  ADD COLUMN is_requested     BOOLEAN NOT NULL DEFAULT 0,
  ADD COLUMN is_dirty         BOOLEAN NOT NULL DEFAULT 0,
  ADD COLUMN claim_token      VARCHAR(36) NULL,
  ADD COLUMN claim_expires_at DATETIME(6) NULL,
  ADD COLUMN last_report      MEDIUMBLOB NULL,
  ADD COLUMN report_generation BIGINT NOT NULL DEFAULT 0;

CREATE INDEX ix_pc_processing_intent_requested
  ON pc_artifact_processing_intents (binding_name, is_requested, pending_sequence);
CREATE INDEX ix_pc_processing_intent_dirty
  ON pc_artifact_processing_intents (binding_name, is_dirty, pending_sequence);

UPDATE pc_artifact_processing_intents SET is_requested = 1
 WHERE requested_generation > handled_generation;
UPDATE pc_artifact_processing_intents SET is_dirty = 1
 WHERE dirty_generation > clean_generation;
```

- `last_report` 使用表定义中现有的规范载荷类型 `_canonical_payload_type()`，内容是规范 JSON。
- `report_generation` 是 `last_report` 的版本号：任何给 `last_report` 赋值的语句（写入或清空）都在同一条
  `UPDATE` 中把它加一。它不建索引，从不清零。
- 现有索引 `(binding_name, pending_sequence)` 保留，`max_sequence` 和不带过滤的 `scan` 仍使用它。
- 回填是一次全表更新，随迁移执行。大表上应分批提交。

### 4.2 标记列的维护

标记列在修改计数器的同一条 `UPDATE` 中写入：

| 方法 | `is_requested` | `is_dirty` |
|---|---|---|
| `ensure`（插入） | 0 | 0 |
| `mark_dirty_many` | 不写 | 置 1 |
| `request` | 置 1 | 不写 |
| `admit` | requested 被加 1 时置 1 | 不写 |
| `acknowledge` | 按更新后的 `requested > handled` 写入 | 按更新后的 `dirty > clean` 写入 |

`acknowledge` 已经在行锁下读到了全部四个计数器，可以直接算出两个标记的新值。

把标记置为它已有的值不会改变索引：OceanBase 只在索引列的值变化时才为旧索引行写删除标记
（`ObLSTabletService::process_old_row`）。因此连续写入只在第一次把 `is_dirty` 从 0 变 1 时产生索引变更。

一致性保护：实现时评估能否增加检查约束
`is_requested = (requested_generation > handled_generation)` 和对应的 `is_dirty` 约束，使标记列无法与计数器
不一致。这需要在三个后端上验证表达式支持后决定。

### 4.3 扫描查询

请求扫描：

```sql
SELECT ... FROM pc_artifact_processing_intents
 WHERE binding_name = :binding AND is_requested = 1 AND pending_sequence > :after
 ORDER BY pending_sequence LIMIT :n
```

自动扫描：

```sql
SELECT ... FROM pc_artifact_processing_intents
 WHERE binding_name = :binding AND is_dirty = 1
   AND pending_sequence > :after AND pending_sequence <= :upper
 ORDER BY pending_sequence LIMIT :n
```

积压计数（每 30 秒，两个标记各一次）：

```sql
SELECT COUNT(*) FROM (
  SELECT 1 FROM pc_artifact_processing_intents
   WHERE binding_name = :binding AND is_requested = 1 LIMIT 100001
) AS bounded
```

计数达到上限时指标输出上限值，并置一个"已截断"标志。

`scan` 返回的模型增加 `claim_token`、`claim_expires_at`、`last_report` 和 `report_generation`，供生产循环判断
和放入。

### 4.4 队列表

```sql
CREATE TABLE pc_artifact_processing_queue (
  binding_name VARCHAR(...) NOT NULL,
  scope_id     VARCHAR(...) NOT NULL,
  put_at       DATETIME(6)  NOT NULL,
  report_generation BIGINT  NOT NULL,
  PRIMARY KEY (binding_name, scope_id),
  KEY ix_pc_processing_queue_put (binding_name, put_at)
) TABLE_MODE = 'EXTREME';
```

- 迁移总是创建这张表，不论配置选择哪种队列，使所有部署的结构一致。
- `TABLE_MODE` 是 OceanBase 的表属性，取值 `NORMAL`（默认）、`QUEUING`、`MODERATE`、`SUPER`、`EXTREME`。它只
  控制一件事：表上累计多少更新和删除后触发自动合并。档位越高触发越早。
- 该属性只影响快慢，不属于表结构：迁移框架解析它但不把它计入结构比对，运维之后用 `ALTER TABLE` 改成别的档位不会
  被判为结构不一致。下表列出的引擎都接受这个属性，迁移不提供不带该属性的退回路径。

`TABLE_MODE = 'EXTREME'` 的实际执行结果：

| 引擎 | 建表 | 建表后修改 | `SHOW CREATE TABLE` 显示 |
|---|---|---|---|
| OceanBase CE 4.3.5.6 | 接受 | 接受 | 是 |
| OceanBase CE 4.4.2.1 | 接受 | 接受 | 是 |
| seekdb 服务端 1.4.0 | 接受 | 接受 | 是 |
| seekdb 嵌入式（`pylibseekdb==1.4.0.post2`） | 接受 | 接受 | 是 |

不存在的档位会被拒绝（错误 1235），说明该属性被校验而不是被忽略。seekdb 上只验证了属性被接受和记录，
没有验证它是否改变合并节奏；合并效果只在 OceanBase 4.3.5.6 上测量过。OceanBase 源码中这些档位要求的
最低数据版本是 4.2.1.5、4.2.3 或 4.3.2（按分支）。

### 4.5 Topic Memory 工作额度表

表结构不变。`holder_id` 列是 36 位字符串，开始一次尝试时写入本次调用的登记标识（`worker_id`）；
`supervisor_group` 和 `supervisor_generation` 写入空值。

"尝试是否仍在进行"的判断改为：额度行的 `holder_id` 等于 intent 行的 `claim_token`，不比较登记是否到期（8.2）。

## 5. 队列

### 5.1 抽象类

新模块 `runtime/processing_queue.py`：

```python
@dataclass(frozen=True, slots=True)
class QueuedScope:
    scope_id: str
    report_generation: int    # 放入时 intent 行上的版本
    put_at: datetime | None   # 数据库时间，由 master 节点在扫描事务中读取；放入时不填


class ArtifactProcessingQueue(ABC):
    shared: ClassVar[bool]    # 是否能被其他进程取到

    @abstractmethod
    async def put(self, binding_name: str, items: Sequence[QueuedScope], put_at: datetime) -> None: ...

    @abstractmethod
    async def pop(self, binding_name: str, limit: int) -> tuple[QueuedScope, ...]: ...

    @abstractmethod
    async def size(self, binding_name: str) -> int: ...

    async def close(self) -> None: ...
```

契约：

- `put` 不重复放入已在队列中的 Scope，尽力而为。已在队列中的消息不被覆盖，放入时间和版本保持原值。
- `pop` 取出即移除，返回最早放入的若干个；队列为空时返回空，不阻塞。
- 三个方法都可以失败。调用方记录失败并在下一次间隔到期时重试，不做其他补偿。
- 实现类不得在消息中携带 `scope_id`、版本和放入时间以外的内容。

### 5.2 三个实现类

| | 内存 | 数据库表 | Redis |
|---|---|---|---|
| `shared` | 否 | 是 | 是 |
| 存储 | 每个制品一个有序字典，键为 `scope_id` | `pc_artifact_processing_queue` | 每个制品一个有序集合，成员为 `<版本>:<scope_id>` |
| `put` | 键不存在时追加 | `INSERT IGNORE` | `ZADD NX`，分值为放入时间 |
| `pop` | 从头部弹出 | 见下 | `ZPOPMIN` |
| `size` | 长度 | `COUNT(*)` | `ZCARD` |
| 依赖 | 无 | 无 | 可选依赖，选择该队列时才导入 |

数据库表的 `pop`：

```sql
SELECT scope_id, report_generation, put_at FROM pc_artifact_processing_queue
 WHERE binding_name = :binding ORDER BY put_at LIMIT :over;

-- 对读到的每一行，直到取够 limit：
DELETE FROM pc_artifact_processing_queue
 WHERE binding_name = :binding AND scope_id = :scope
   AND report_generation = :generation AND put_at = :put_at;   -- 影响 1 行的一方取得该消息
```

多个节点会读到同一批队首行，删除成功的一方取得消息。删除条件带上读到的版本和放入时间：读取之后被别的节点取走
又重新放入的是另一条消息，不会被这次删除带走。同一次 `put` 的消息放入时间相同，按 `scope_id` 排序。为减少落空，读取数量取 `limit` 的 2 倍。每条语句独立
提交，不持有跨行的锁。

生产循环 `put` 之后唤醒本进程的消费循环，不论使用哪个实现类；其他节点的消费循环按取出间隔取出。

数据库表队列的语句按方言提供等价写法（例如"已存在则跳过"的插入），与现有仓储的做法一致。

Redis 的成员以整数版本开头、冒号分隔，其余部分是 `scope_id`，解析没有歧义。`ZADD NX` 使已在队列中的成员
保持原来的分值，重复放入不会改变它的先后位置。放入时间由 master 节点从数据库读取后传入。

**滞留的旧版本消息。** 一个 Scope 的版本只在有调用登记并结束之后才变化，而登记之前它的消息已被取走。因此
消息仍在队列中时版本不会变，`put` 不需要更新已有消息。只有队列自身出现重复（例如 Redis 主从切换丢失一次
删除）才会留下旧版本的消息；它在登记时被丢弃，master 节点之后重新放入。Redis 中此时同一 Scope 可能有新旧
两个成员并存，处理相同。

### 5.3 队列长度上限

由 `runtime.artifact_processing_queue_limit` 配置，每个制品默认 100，沿用现有就绪队列的上限。生产循环每次
扫描最多放入 `上限 - size` 个；队列已满时不扫描。处理一个 Scope 通常要数秒到数分钟，默认值不构成吞吐瓶颈。

## 6. 生产循环

对每个制品，每个扫描间隔：

```text
capacity = queue_limit - queue.size(binding)
if capacity <= 0: return

now  = 数据库时间
rows = 请求扫描(after = 游标, limit = capacity)          # 普通读取，不校验任期

for row in rows:
    游标 = row.pending_sequence
    if row.claim_token 且 row.claim_expires_at > now:      计入"处理中"; continue
    if row.last_report 是 failure 且 退避未到期:            计入"退避中"; continue
    if row.last_report 是 blocked
       且 未到重查时间 且 没有更新的请求:                   计入"被阻塞"; continue
    to_put.append((row.scope_id, row.report_generation))

queue.put(binding, to_put, now)
if len(rows) < capacity: 游标 = 0                          # 一轮扫完，从头开始
```

请求扫描不校验任期，也不需要事务提供的一致性。扫描只读取 intents 并向队列放入，读到过时的
数据与队列出现重复是同一类问题，由同一套机制纠正：

| 读到的情况 | 后果 | 纠正 |
|---|---|---|
| 本节点已失去任期，仍在扫描和放入 | 队列中出现重复消息 | 队列去重；其余在登记时被拦 |
| 两个节点同时认为自己是 master 节点 | 同上 | 同上 |
| 读到的登记随后被释放 | 这一轮跳过了该 Scope | 下一次扫描放入 |
| 读到没有登记，随后被别人登记 | 多放入一条消息 | 登记时发现已被登记，丢弃 |
| 读到的失败报告随后变化 | 放入了带旧版本的消息 | 登记时版本不等，丢弃 |

- 游标绕回后，仍处于待处理且未登记的 Scope 会再次被 `put`。已在队列中的由 `put` 去重，丢失的由此补回。
- 自动扫描的流程不变，只是 `admit` 之后不再直接入队：`admit` 使 `is_requested` 变为 1，由请求扫描发现。
  它不向队列放入，因此不受队列剩余容量限制，仍按每页 100 行进行。
- 生产循环不调用 `work_block`。该检查会插入阻塞记录，并以"这个 Scope 当前没有执行者"为前提；生产循环读到
  "没有登记"之后，其他节点可能已经登记并开始最后一次额度内的尝试，凭扫描时的状态会把它误记为阻塞。检查
  改由持有登记的 worker 节点执行（7.3），生产循环只读取行上的 `blocked` 报告。
- 生产循环的内存中不再有阻塞记录，原有的 1000 条上限和超出后的整体重扫随之删除。
- 到了重查时间的 Scope 重新放入，由取得登记的 worker 节点重做检查。仍被阻塞的 Scope 每 5 分钟发生一次
  放入、登记和检查，不启动 Worker 进程。

### 6.1 触发时机

生产循环在所有后端上使用同一个结构：在一个事件上等待，超时为扫描间隔；醒来后执行一次扫描。

| 触发 | 来源 |
|---|---|
| 扫描间隔到期 | 超时 |
| 本进程接受了显式请求 | 现有的 `wake()`，立即扫描 |
| 本地 Worker 进程结束 | 消费循环通知本进程的生产循环 |
| 制品配置变更 | 现有机制 |

其他进程接受的显式请求、退避到期、登记到期、阻塞重查时间到达，都由下一次扫描发现。生产循环不为它们维护
定时，`_next_wake_seconds` 中按 Lease 模式区分的分支和对内存退避到期时间的计算一并删除。

每次醒来执行的是请求扫描。自动扫描的事务不随每次扫描执行，由内存中的下次调度时间把关，所有后端相同。
生产循环只在以下情况进入该事务：

| 情况 | 说明 |
|---|---|
| 任期开始后的第一次 | 内存中还没有下次调度时间 |
| 到达内存中的下次调度时间 | 沿用现有的 `next_schedule_at`，由上一次事务按数据库时间算出 |
| 有一轮自动扫描正在分页 | 沿用现有的 `scan_in_progress` |
| 上一次进入该事务失败 | 重新读取调度状态 |
| 制品的配置被替换 | 调度策略可能变化 |

没有开启自动处理的制品只在任期开始和配置被替换时进入一次，用来结束可能遗留的进行中扫描。

内存中的下次调度时间在一个任期内是可信的：调度状态行只由 master 节点在校验任期的事务中写入，任期内没有
别的写入者。本地时钟只决定什么时候进入事务，是否到期仍在事务内按数据库时间和持久化的调度检查点判断。
失去任期的节点按过时的时间进入事务时，任期校验失败。

这沿用了单进程后端今天的做法，并把它推广到多进程后端。多进程后端今天每个扫描间隔、每个制品都执行一次
这个事务（2.2），改动后不再执行。

多进程后端因此有一个行为变化。今天每个扫描间隔的请求扫描和自动扫描事务都校验任期，master 节点失去任期后
最多一个扫描间隔就会发现。改动后这两处校验都不再每个扫描间隔执行，失去任期由续租任务发现：续租每
`Lease 时长 / 3`（默认 5 秒）一次，失败时置位并唤醒循环。发现时间从最长 1 秒变为最长约 5 秒。续租本身
不变。这段时间里旧 master 节点继续扫描和放入，多出的消息由队列去重和登记纠正（见第 6 节的表）。

这改变了单进程后端的现有行为：它今天不做空闲轮询。改动后：

- 本进程内的通知仍然立即触发，显式请求的响应时间不变。
- 重试、阻塞重查和自动扫描最多晚一个扫描间隔。
- 空闲时每个扫描间隔对每个制品执行一次请求扫描和一次队列长度查询。

空闲时每次醒来只执行请求扫描和队列长度查询，两者都是读取，不校验任期，不获取写锁。自动扫描的事务仍然
校验任期并锁定调度状态行，但它只在上表的情况下执行，频率与单进程后端今天相同：每个制品每个调度间隔一次。

### 6.2 退避计算

```text
category = failure:
    delay = min(1800, 30 * 2 ** min(failures - 1, 20)) * jitter(scope_id, failures)
    到期时间 = failed_at + delay
category = blocked:
    视为被阻塞，重查时间 = blocked_at + 300 秒
    row.requested_generation > report.request_generation 时立即重查
```

`jitter` 是 0.8 到 1.2 之间的值，由 `scope_id` 和 `failures` 的哈希确定性导出。同一次失败在每次扫描、每个
节点上算出相同的到期时间，状态接口可以用同一函数给出"下次检查时间"。

## 7. 消费循环

每个 worker 节点，对每个制品，在取出间隔到期、本地 Worker 进程退出或本进程的生产循环放入之后：

```text
free = max_workers - 本地运行数
if free <= 0: return
deadline = 现在 + 2 秒
for item in queue.pop(binding, free):
    if 现在 >= deadline: break                # 其余消息丢弃，由下一次扫描重新放入
    登记(item)  →  成功则做阻塞检查(7.3)  →  未被阻塞则启动 Worker 进程
```

一轮消费中的登记和阻塞检查共用 2 秒的时间额度，沿用 RFC 1515 第 7 节的规定：检查变慢的一批 Scope 要让出
控制循环，使其他制品继续运行。额度只决定是否开始处理下一条消息，不缩短已经开始的检查；每次检查仍有自己
完整的 2 秒超时。额度用完时已取出而未处理的消息直接丢弃，它们的 Scope 仍是待处理，下一次扫描重新放入。

### 7.1 登记事务

```text
BEGIN
  if invocation_scope_filter 拒绝该 Scope:                               丢弃
  row = SELECT ... FROM intents WHERE (binding, scope) FOR UPDATE
  now = 数据库时间
  if row 不存在 或 row.requested_generation <= row.handled_generation:   丢弃
  if row.claim_token 且 row.claim_expires_at > now:                      丢弃
  if row.report_generation != item.report_generation:                    丢弃
  worker_id = 新 UUID
  UPDATE intents SET claim_token = worker_id,
                     claim_expires_at = now + worker_timeout + 60 秒
COMMIT
```

调用准入过滤读取领域行，放在锁定 intent 行之前，与内容写入"先领域行、后 intent 行"的加锁顺序一致。各项
判断都在同一个事务中，先后只影响加锁顺序，不影响结果。

`last_report` 和 `report_generation` 在登记时不变，使失败次数跨尝试累计。排队等待时间为 `now - item.put_at`。

版本比对的含义：这条消息只在"放入之后 `last_report` 没有变过"时有效。worker 节点只做相等比较，不计算退避。

`ArtifactProcessingWorkAssignment` 去掉 `fence` 字段。`worker_id` 同时是登记标识。

### 7.2 各种结局的处理

通用规则：

- **登记**：除标注"保留"的两种和释放事务自身失败的情况，其余结局都清空 `claim_token` 和 `claim_expires_at`。
- **`report_generation`**：`last_report` 一栏为"写入"或"清空"时加一，"不动"时不变。
- **失败次数**：只有类别为 `failure` 的写入使 `failures` 加一。`blocked` 沿用原值。
- **关闭优先**：节点处于关闭过程中时，不论 Worker 进程返回什么，都按"正常关闭"处理。滚动重启不应让正在
  处理的 Scope 被记一次失败。

**取出后、启动 Worker 进程之前**（登记事务中判断，尚未登记，不涉及清空）

| 情况 | 现有实现 | 本设计 | `last_report` | 之后 |
|---|---|---|---|---|
| 已没有未完成的请求 | 派发前丢弃 | 丢弃消息 | 不动 | 结束 |
| 已被登记且未到期 | 不会出现 | 丢弃消息 | 不动 | 由持有登记的一方处理 |
| 消息的版本与行上不等 | 不存在 | 丢弃消息 | 不动 | 生产循环按当时的状态决定何时放入 |
| 调用准入过滤拒绝 | 派发前丢弃 | 丢弃消息 | 不动 | 条件变化后再放入 |
| 登记事务出错 | 不存在 | 丢弃消息 | 不动 | 下次扫描再放入 |

**登记之后、启动 Worker 进程之前**（7.3，仅注册了 `work_block` 的制品）

| 情况 | 现有实现 | 本设计 | `last_report` | 之后 |
|---|---|---|---|---|
| 阻塞检查通过 | 派发 | 启动 Worker 进程 | 不动 | 进入下表 |
| 阻塞检查报告阻塞 | 内存记录，5 分钟后重查 | 同一事务写报告并清空登记，不启动 Worker 进程 | 写入 `blocked`，带阻塞的 `error_code`、`stage` 和 `request_generation` | 5 分钟后重新放入并重做检查，或有更新的请求时提前 |
| 阻塞检查出错或超时，登记时行上没有 `blocked` 报告 | 内存中计一次失败并退避 | 按失败写报告并清空登记 | 写入 `failure` | 按退避重试 |
| 阻塞检查出错或超时，登记时行上已是 `blocked` 报告 | 保留阻塞、间隔和原有失败历史，记下已尝试的请求代次 | 重写同一份 `blocked` 报告并清空登记：只更新 `failed_at` 和 `request_generation`，`failures`、`error_code`、`stage` 不变 | 写入 `blocked` | 5 分钟后重新放入并重做检查，或有更新的请求时提前 |
| 检查事务中发现登记已不属于自己 | 对应"失去任期" | 事务回滚，释放本地额度 | 不动；登记也不动 | 由接手的一方处理 |

**Worker 进程运行结束**

| 情况 | 现有实现 | 本设计 | `last_report` | 之后 |
|---|---|---|---|---|
| 成功，有完成确认 | 清除内存中的退避记录 | 处理器已在完成事务中清空登记，worker 节点不写 | 清空 | 有新请求则下次扫描放入 |
| 成功，但没有完成确认 | 按失败处理 | worker 节点写报告 | 写入 `failure`，`missing_durable_acknowledgement` | 按退避重试 |
| 抛出异常 | 调用 `work_failure`，进入退避 | worker 节点在写报告的事务中调用 `work_failure`（7.3） | 写入 `failure` | 按退避重试 |
| 超时 | 终止进程，按失败处理，另计超时 | worker 节点终止进程后写报告 | 写入 `failure`，`worker_timeout` | 按退避重试 |
| 进程报告自己被取消（节点未在关闭） | 按失败处理 | 同异常 | 写入 `failure` | 按退避重试 |
| `CURSOR_CONFLICT` / `HEAD_CONFLICT` | 0.1 秒后重试，不计失败，保留上次错误信息 | worker 节点只清空登记 | 不动 | 下次扫描放入 |
| 处理器运行中发现领域阻塞 | 记为阻塞，5 分钟后重查 | worker 节点写报告 | 写入 `blocked`，带阻塞的 `error_code`、`stage` 和 `request_generation` | 5 分钟后重新放入并重做阻塞检查，或有更新的请求时提前 |
| 提交时发现登记已不属于自己 | 对应"失去任期" | Worker 进程退出，worker 节点只释放本地额度 | 不动；登记也不动 | 由接手的一方处理 |
| 终止后无法确认进程退出 | 保留额度，作废任期 | **保留登记**和本地额度，继续尝试终止 | 不动 | 登记到期后可被接手 |

**节点层面**

| 情况 | 现有实现 | 本设计 | `last_report` | 之后 |
|---|---|---|---|---|
| worker 节点正常关闭 | 取消全部 Worker，丢弃内存状态 | 终止 Worker 进程，清空自己的登记 | 不动 | 其他节点可立即接手 |
| worker 节点崩溃 | 换主后立即重新派发 | **保留登记** | 不动 | 登记到期后放入 |
| master 节点更换，共享队列 | 取消旧 Leader 的全部 Worker | 正在执行的调用不受影响 | 不动 | 新任期开始后继续放入 |
| master 节点更换，内存队列 | 同上 | 新任期清空全部登记；旧节点排空本地队列，不取消 Worker 进程，不释放登记（9.2） | 不动 | 立即重新放入 |
| 同一进程失去任期后又取回，中间没有其他节点上任，内存队列 | 取消全部 Worker 后重新派发 | 不清空登记，正在执行的调用不受影响（9.1） | 不动 | 新任期开始后继续放入 |

**生产循环放入之前**（尚无登记）

| 情况 | 现有实现 | 本设计 | `last_report` | 之后 |
|---|---|---|---|---|
| 有未到期的登记 | 不存在 | 跳过 | 不动 | 下一轮扫描再看 |
| `failure` 报告仍在退避时间内 | 内存退避未到期，跳过 | 跳过 | 不动 | 到期后放入 |
| `blocked` 报告未到重查时间，且没有更新的请求 | 内存阻塞记录未到重查时间，跳过 | 跳过 | 不动 | 到重查时间后放入，由 worker 节点重做阻塞检查 |

由此得到三条不变式：

已被阻塞的 Scope 复查出错时不按失败处理（RFC 1515 第 7 节）：检查没能执行，没有带来关于这个 Scope 的新
信息，按失败处理会让它进入不断变长的退避，而阻塞的复查间隔本应固定。`artifact_processing.block_recheck_failed`
日志在每个节点上对同一 Scope 的同一种错误只输出一次，直到该 Scope 的检查成功；去重记录在节点内存中，有上限，
不保证跨节点只输出一次。

读取 `last_report` 时遇到本版本不认识的 `category` 或 `version`（例如更新的版本写入的结构）按没有报告处理：
该 Scope 不经退避即可放入，一行读不懂的报告不会使整个扫描失败。

1. 写入 `last_report` 的只有两类：真实失败写 `failure`，启动前的阻塞检查或运行中发现阻塞写 `blocked`。
   写入者都持有登记。
2. 清空 `last_report` 的只有一种：成功且有完成确认。
3. 自己的登记不被清空的只有三种：无法确认进程退出、节点崩溃、释放事务重试后仍然失败。三者都由登记到期
   兜底。

"成功但没有完成确认"指 Worker 进程正常退出并返回成功，但 `handled_generation` 没有达到本次调用的代次。
处理器某条分支没有执行确认，或确认事务未真正提交时会出现。不按失败处理的话，该 Scope 仍是待处理，生产循环
每次扫描都会重新放入，处理器每个扫描间隔空转一次。按失败处理使它进入退避并留下错误码。此时登记没有被处理器清空，
所以由 worker 节点清空。

`last_report` 是一个 JSON 对象，不同类别的报告有各自的结构。所有报告都带 `category`（类别，决定其余字段）和
`version`（该类别结构的版本，从 1 开始）。

`failure`：

| 字段 | 含义 |
|---|---|
| `failures` | 连续真实失败次数，含本次 |
| `failed_at` | 失败时的数据库时间 |
| `request_generation` | 写报告的那次调用所确认的请求代次 |
| `error_code`, `stage` | 现有的稳定错误词表 |
| `worker_id`, `trace_id` | 写报告的那次调用的标识 |

`blocked`：

| 字段 | 含义 |
|---|---|
| `blocked_at` | 最近一次确认阻塞时的数据库时间 |
| `request_generation` | 写报告的那次调用所确认的请求代次 |
| `block_code`, `stage` | 现有的稳定阻塞词表 |
| `failure` | 可空。被这次阻塞取代的那份未解决的 `failure` 报告，原样保留；状态接口在阻塞期间仍返回它的错误信息，阻塞之后的失败从它的 `failures` 继续计数 |

结构的演进规则（不需要迁移已有的行）：

- 新的一类报告使用新的 `category`，自带一套字段。
- 增加读取方可以忽略的字段时不改 `version`，读取方忽略不认识的字段。
- 改变已有字段的含义，或增加读取方必须理解的字段时，该类别的 `version` 加一。
- 读取方不认识 `category` 或 `version` 时按没有报告处理。

实现上两个类别是两个模型（`FailureReport`、`BlockedReport`），按 `category` 区分解析。

写入事务：

```text
BEGIN
  row = SELECT ... FOR UPDATE
  if row.claim_token != worker_id: ROLLBACK        # 已被接手
  UPDATE intents SET claim_token = NULL, claim_expires_at = NULL
                     [, last_report = :report, report_generation = report_generation + 1]
COMMIT
```

现有的 `LEADERSHIP_LOST` 结果改为表示"登记已丢失"。

每种结局对应上表中的一次释放事务，不存在另外的"无条件清空登记"。释放事务失败时 worker 节点重试；仍然
失败则保留登记直到到期，这一次失败不计入 `failures`。需要写报告的结局不能退化为只清登记，否则失败的 Scope
会绕过退避。

### 7.3 阻塞检查与失败收尾回调

两个回调都由持有登记的 worker 节点调用，并且与登记校验在同一个事务中。回调内部先锁定 Source head 等领域
行，intent 行必须在它们之后锁定（与内容写入的顺序一致），因此事务的顺序固定为先回调、后校验：

```text
BEGIN                                   # 2 秒超时
  result = 回调(connection, scope, binding)        # 回调按自己的顺序加锁并写入
  row = SELECT ... FROM intents WHERE (binding, scope) FOR UPDATE
  if row.claim_token != worker_id: ROLLBACK        # 回调的写入一并撤销
  按结果写 last_report、清空登记（见下）
COMMIT
```

| 回调 | 时机 | 校验通过后的写入 |
|---|---|---|
| `work_block` | 登记提交之后、启动 Worker 进程之前 | 报告阻塞：写 `blocked` 报告并清空登记。未报告阻塞：不写，保留登记，启动 Worker 进程 |
| `work_failure` | 确认 Worker 进程已退出之后 | 写 `failure` 报告并清空登记（7.2 的失败行） |

- `work_block` 按"Worker 已停止"判断的前提在这里成立：登记属于本次调用，本次调用尚未启动 Worker 进程，更早
  的执行者的登记已被覆盖，它的提交必然失败。
- `work_failure` 不在释放登记之后补写。登记被覆盖后它的写入随事务回滚，不会改到接手者新开始的尝试。
- 事务本身失败时按 7.2 "释放事务重试后仍然失败"处理，保留登记直到到期。

## 8. 提交校验的改动

### 8.1 `ScopeInvocation`

| 位置 | 现有 | 改为 |
|---|---|---|
| `__init__` | 校验 `fence.supervisor_group` 属于本制品 | 删除 |
| `guard` | `require_fence`，然后 `FOR UPDATE` 读 intent 行 | `FOR UPDATE` 读 intent 行，校验 `claim_token == worker_id` |
| `complete` | `acknowledge` 后再次 `require_fence` | `acknowledge` 在同一条 `UPDATE` 中清空登记和 `last_report`、把 `report_generation` 加一、更新标记列 |

`guard` 原本就锁定 intent 行，校验不增加锁，并少锁一个 Lease 行。

`guard` 发现登记已不属于自己时，先看 `handled_generation` 是否已达到本次调用的代次：已达到说明这是一次
已完成调用的重放（确认事务已经清空了登记），按"已处理"返回，不报告登记丢失。

`acknowledge` 增加 `claim_token` 参数：传入时校验并清空登记。

### 8.2 Topic Memory

7 处 `require_fence` 逐一替换为登记校验，位置按加锁顺序确定，不沿用任期校验的位置。现有的任期校验都在
事务开头（锁定 Lease 行），其后各事务的加锁不同：

| 位置 | 任期校验之后的加锁 | 登记校验的位置 |
|---|---|---|
| `topic_memory_scope.py` 的 `_target` | Source head，然后 intent 行 | 原本 `FOR UPDATE` 读 intent 行的位置 |
| `topic_memory_scope.py` 的 `_generation_failure`、`_process_target`（两处） | 不锁或只锁 Source head | 事务已有的锁之后；末尾的第二次校验删除 |
| `topic_memory_processing.py` 的发布事务（两处） | Source head、Cursor 等 | 同上；末尾的第二次校验删除 |
| `topic_memory_budget.py` 的 `_lock` | Source head、Cursor、额度行 | 这些锁之后 |

内容写入和管理员重试都是先锁 Source head 再锁 intent 行。登记校验要锁 intent 行，放在事务开头会变成先
intent 后 Source head。intent 行锁持有到提交，校验通过后登记不会在提交前改变，因此事务末尾不需要再校验。

Topic Memory 的一次调用可能先结束一个更早的处理目标，再处理自己的目标。结束更早的目标时确认的代次低于
本次调用的代次，此时 `acknowledge` 不传登记标识，只在同一事务中单独校验登记，登记保留；只有确认的代次达到
本次调用的代次时才传入登记标识，在同一条语句中清空登记。重放已处理的调用与 8.1 相同，按"已处理"返回。

额度仓储的构造参数从 `fence` 改为登记标识，写入见 4.5。`processing_status.py` 的 `_topic_block` 和
`topic_memory_recovery.py` 的 `observe_topic_memory_block` 中与 Lease 行比较的逻辑改为与 intent 行的登记比较：

| 额度行与 intent 行 | 判断 |
|---|---|
| `holder_id` 等于 `claim_token`（不论登记是否到期） | 尝试仍在进行，不保存阻塞，状态显示为待处理 |
| `holder_id` 不等于 `claim_token`，或行上没有登记 | 尝试已终止，可以保存阻塞 |

只比较标识、不比较时间，与 8.1 的提交校验一致：登记到期但尚未被覆盖的执行者仍可以提交，把它记为阻塞会
出现"已阻塞的尝试随后发布成功"。到期的登记由生产循环重新放入、由接手的节点覆盖，之后旧执行者的提交必然
失败，这段时间有界。`blocked` 因此始终表示尝试已终止、迟到的结果不能发布，与 RFC 2018 一致。

`observe_topic_memory_block` 读取 intent 行时沿用它已有的顺序：先锁 Source head，再读 intent 行。它原本为了
读到最新的 Lease 而在最前面锁定 Lease 行，这一步随比较对象的更换删除。

`work_block` 和 `work_failure` 的调用方式见 7.3。

### 8.3 仍然校验任期的地方

只有修改调度状态的写入仍在事务中校验任期：

| 操作 | 不校验的后果 |
|---|---|
| 自动扫描的事务（读取调度状态、开始、结束和 `admit`） | 两个节点各自推进扫描进度，漏掉或重复准入 |
| `pending_provider.reconcile` | 同上 |
| 内存队列下任期开始时清空登记（第 9 节） | 失去任期的节点误清登记，打断正在运行的调用 |

请求扫描和积压计数是只读操作，不校验任期。自动扫描的事务只在到达调度时间等情况下执行（6.1），
不随每次扫描执行。

## 9. 内存队列

内存队列（`shared` 为否）下，只有 master 节点所在的进程能取到任务。换主时有两件事要处理：上一任期留下的
登记，以及旧 master 节点进程里还在排队和运行的工作。

### 9.1 任期开始时清空登记

生产循环在任期开始时，对它负责的每个制品执行：

```sql
UPDATE pc_artifact_processing_intents SET claim_token = NULL, claim_expires_at = NULL
 WHERE binding_name = :binding AND is_requested = 1 AND claim_token IS NOT NULL
```

登记只存在于 `is_requested = 1` 的行上（登记要求有未完成的请求，完成时在同一事务清空），因此这条语句使用
标记列索引，成本只与待处理数量有关。它在校验任期的事务中执行（8.3）。

清空之后，上一任期启动的 Worker 进程在下一次业务提交时校验失败并退出，被中断的 Scope 立即可以重新放入。

**同一进程连任时不清空。** 节点失去任期后又自己取回、中间没有其他节点上任时，行上的登记通常属于它自己
仍在运行的 Worker 进程，清空只会让它们白跑。少数可能属于更早的 master 节点在发现失去任期之前启动的调用
（9.2），它们的登记同样有效；这样的节点若已崩溃，它的登记要等到期。判断依据是 Lease 行，现有实现已经提供所需的信息：

- 持有者标识 `holder_id` 在 Supervisor 构造时生成（`uuid4`），进程每次启动都不同。
- 每次取得任期，`supervisor_generation` 加一并写入自己的 `holder_id`。
- 节点放弃任期时，`_lose_leadership` 会尝试作废任期：把 Lease 行写成一个新生成的随机持有者、代次加一、
  已过期。Lease 已过期或数据库出错时这次写入不成功，行保持原样。

节点在内存中记住自己上一个任期的 `(holder_id, 代次)`，以及作废时写入的 `(随机持有者, 代次 + 1)`。重新取得
任期时，`try_acquire` 和 `start_single_process_term` 已经在同一事务中以 `FOR UPDATE` 读到了取得之前的 Lease
行；让它们把这一行的持有者和代次一并返回，与内存中的两组值比较：

| 取得之前的 Lease 行 | 含义 | 处理 |
|---|---|---|
| 等于自己上一个任期的持有者和代次 | 作废没有写成，之后没有人取得过 | 不清空 |
| 等于自己作废时写入的持有者和代次 | 作废写成了，之后没有人取得过 | 不清空 |
| 其他，或内存中没有上一个任期（进程启动后的第一次） | 进程重启过，或中间有其他节点上任 | 清空 |

任何一次取得都会改写持有者并把代次加一，所以中间有其他节点上任时两组值都不会相等。作废事务的提交结果
不确定时，行只可能是前两种之一，两种都按不清空处理。

节点因一次续租失败就放弃任期（`_renew` 中任何异常都会置位），数据库短暂抖动时这种情况并不少见，随后往往由
同一节点取回。不清空使这种情况下正在运行的调用不受影响。

### 9.2 失去任期的节点

节点发现失去任期后：

- 停止生产循环。
- 排空本地队列：对每个制品反复 `pop` 直到取空，丢弃取到的消息。
- 不取消 Worker 进程，不释放登记。消费循环继续管理已经启动的 Worker 进程直到它们结束。

之后它的 Worker 进程分两种情况：

| Worker 进程 | 登记 | 结果 |
|---|---|---|
| 新 master 节点任期开始之前启动的 | 已被新 master 节点清空 | 下一次业务提交校验失败并退出，按 7.2 的"提交时发现登记已不属于自己"处理 |
| 新 master 节点任期开始之后、本节点发现失去任期之前启动的 | 有效 | 正常执行并提交。新 master 节点的扫描看到未到期的登记，跳过该 Scope |

第二种情况来自发现失去任期之前的那段时间（最长一个续租周期，6.1）：本节点的本地队列里还有消息，消费循环
仍会取出并登记。这段时间里旧 master 节点和新 master 节点的进程同时在执行，该制品的并发最多短暂达到两个
节点的 `max_workers` 之和。

旧 master 节点进程崩溃时，它的 Worker 进程随之消失，新 master 节点清空登记后立即重新放入。

相对现有实现的变化：今天节点失去任期时取消全部 Worker 进程。改动后，第一种 Worker 进程要到下一次业务提交
才发现登记已失效，在此之前继续运行，可能与新 master 节点为同一 Scope 启动的调用重复调用模型，最长到 Worker
超时。提交校验保证它们不能推进进度、发布或确认。

### 9.3 共享队列

`shared` 为是时不执行 9.1 的清空，9.2 中也没有本地队列需要排空：其他节点上的调用不受换主影响。单进程部署
选择共享队列也是允许的，代价是进程崩溃重启后要等登记到期才能恢复被中断的调用。

## 10. 状态接口与指标

### 10.1 单个 Scope 的状态

调度观察改为从 intent 行计算。2.5 的两条路径都已经读出了 intent 行，因此新增一个与
`project_processing_observation` 并列的纯函数，输入是这一行、制品的配置和当前时间，不增加查询；
`POST /v1/stats` 仍然是一次查询读出全部所选 Scope。`observe_scope` 保持同步，只补充本节点内存里才有的两个值
（`running_seconds`、`pending_since`）。两个接口的结果因此由同一个函数决定，任何运行后台处理的节点都能回答。

按顺序匹配第一条：

| 行的状态 | 状态 | 原因 | 其他字段 |
|---|---|---|---|
| 登记未到期 | `running` | `executing` | `worker_id` 为 `claim_token` |
| 无登记，`last_report.category = failure` 且退避未到期 | `retry_wait` | `retry_backoff` | 失败次数、错误码、下次检查时间 |
| 无登记，`last_report.category = blocked` | `blocked` | `policy_block` | 阻塞码 |
| `is_requested = 1`，其他 | `queued` | `waiting_dispatch` | |
| `is_requested = 0`，`is_dirty = 1` | `dirty` | `idle` | |
| `is_requested = 0`，`is_dirty = 0` | `idle` | `idle` | |
| 该 Scope 和制品没有 intent 行 | `idle` | `idle` | 仅状态接口；`POST /v1/stats` 不为它返回条目 |

原因由状态唯一决定。

有未处理内容但还没有请求的 Scope（第五行）不显示为空闲。两个接口上它的结果：

| 接口 | 结果 |
|---|---|
| `processing-status` | 顶层状态 `pending`（现有逻辑：`invocation` 为 `dirty` 即算有工作）；`invocation.state = dirty`；`executor.state = dirty`，原因如上表 |
| `POST /v1/stats` | 合并后 `state = dirty`，原因如上表 |

今天这种 Scope 在 Leader 节点上的调度观察是 `idle` / `idle`，合并后是 `dirty` / `idle`。

- `waiting_capacity` 不再产生。Scope 的状态只由它自己的一行决定（`is_requested`、`is_dirty`、登记、上次
  报告），容量是制品级的信息，不挂在 Scope 上。想知道是不是处理不过来，看 10.2 的队列长度（`ready`）和各
  节点的 Worker 占用（`used_workers`、`available_workers`）。枚举值和 Dashboard 文案保留不删，HTTP 契约不变。
- 判断登记和退避是否到期使用调用方已有的当前时间。它只影响显示，不决定是否执行。
- `pending_since`（首次观察到待处理的时间）仍是 master 节点内存中的观察，其他节点返回空。
- `running_seconds` 只有执行该调用的节点知道，其他节点返回空。
- 没有运行后台处理的节点（没有 Supervisor）与今天一样只返回持久状态，原因为 `unobserved`。

Dashboard 的处理状态页、Source 消费页和自动状态页通过 `processing-status` 取数，模板按状态和原因取文案。
`dirty` 状态已有文案（`ps_exec_dirty`），不需要新增文案键。`waiting_capacity` 的三条文案不再被用到。现有
文案中有一批称观察来自"本进程"或"本地"，在观察改为来自 intent 行之后不再准确；实现时在两种语言的文案
文件中全量检索这两个词并改写，不限于某一组键。

Dashboard 的提取诊断（`runtime/extraction_diagnostics.py`）读取本进程 `family_status` 中的 `last_success_at`、
`last_error`、`last_error_at` 和 `supervisor_role`。这些值变为节点本地：多个 worker 节点时，它反映的是提供
页面的节点自己执行的调用。该页面已将这部分标注为本地观察，本设计不改动它，在文档中说明这一含义。

### 10.2 `family_status` 的键

| 现有键 | 之后的来源 | 输出节点 |
|---|---|---|
| `unacknowledged_requests` | `is_requested` 索引上的计数，30 秒一次 | master 节点 |
| `ready` | `queue.size` | master 节点 |
| `retry_wait`, `blocked`, `blocked_wait` | 最近一轮扫描的观察值 | master 节点 |
| `used_workers`, `available_workers`, `max_workers` | 本节点 | 每个 worker 节点 |
| `completed`, `failed`, `timeouts` | 本节点累计 | 每个 worker 节点 |
| `last_success_at`, `last_error`, `last_error_stage`, `last_error_at`, `last_invocation_seconds` | 本节点执行的调用 | 每个 worker 节点 |
| `oldest_observed_pending_*` | 内存中的首次观察时间 | master 节点 |
| `discovery_seconds`, `degraded`, `leader`, `supervisor_role` | 生产循环 | 每个节点报告自己是否为 master 节点；发现耗时只有 master 节点有值 |

不新增键。多进程执行时部署级的并发数由各节点的 `used_workers` 相加得到，排队等待时间见派发日志的
`queue_wait_ms`。

"观察值"指生产循环在最近一轮扫描中读到的行里统计出的数量。队列已满而没有扫描时，它不更新；待处理数量
超过一轮扫描读到的范围时，它小于真实值。

## 11. 配置

| 配置 | 默认 | 校验 |
|---|---|---|
| `runtime.artifact_processing_queue` | `memory` | 与数据库后端无关，任何组合都可以配置 |
| `runtime.artifact_processing_queue_redis_url` | 无 | `redis` 时必填；按现有凭证约定处理，不进入日志 |
| `runtime.artifact_processing_queue_limit` | `100` | 正整数 |
| `runtime.artifact_processing_scan_interval_seconds` | `1` | 大于 0 |
| `runtime.artifact_processing_pop_interval_seconds` | `1` | 大于 0 |

`<制品>_max_workers` 和 `<制品>_worker_timeout_seconds` 名称不变，含义按 RFC 第 4 节变为节点本地。

## 12. 实测报告

### 12.1 环境

- 单节点 OceanBase CE 4.3.5.6 容器，8 核，租户内存 12.6G。
- 表结构按 intents 建立，加上标记列和索引。共 1100 万行，被测处理器 1000 万行。
- 单个客户端，同机连接，无其他并发负载。
- 每组数字基本只运行一轮。

### 12.2 现有查询与标记列索引（1000 万行）

| 场景 | 现有查询 | 标记列索引 |
|---|---|---|
| 没有待处理的 | 25 秒（刚导入数据时 54 秒） | 0.3 毫秒 |
| 100 个待处理 | 27 秒 | 0.8 毫秒 |
| 1 万个待处理，取前 100 | 0.27 秒 | 0.8 毫秒 |
| 统计待处理数量（1 万个时） | 6.4 秒 | 3 毫秒 |

现有查询在 100 万行时 4.2 秒，300 万行时 18 秒（刚导入数据时测得）。强制走主表扫描为 7.1 秒。优化器不加
提示即选择标记列索引。

### 12.3 完成后留下的旧索引记录

Scope 完成时 `is_requested` 由 1 变 0，索引中旧的 `(binding, 1, seq)` 记录被打上删除标记，直到数据库合并才
真正清除。扫描 `is_requested = 1` 时要跳过这些记录。下面两组数据量的都是"没有待处理 Scope 时扫描一次"的
耗时。

集中完成（每秒约 1 万次，数据库来不及合并）：

| 累计完成 | 扫描耗时 |
|---|---|
| 5 万 | 25 毫秒 |
| 10 万 | 51 毫秒 |
| 20 万 | 107 毫秒 |
| 40 万 | 213 毫秒 |
| 80 万 | 580 毫秒 |
| 120 万 | 884 毫秒 |

每 1000 次完成约增加 0.5 到 0.7 毫秒。停止写入后，240 秒内由 890 毫秒降到 118 毫秒。

稳定速率（每秒 300 次完成，12 分钟），耗时呈锯齿形：

| 表的 `TABLE_MODE` | 峰值 | 合并后 | 两次合并之间的完成数 |
|---|---|---|---|
| `NORMAL` | 约 230 毫秒 | 约 18 毫秒 | 约 15 万 |
| `EXTREME` | 约 55 毫秒 | 约 8 毫秒 | 约 6 万 |

这与 OceanBase 源码中的自适应合并阈值一致（`NORMAL` 为 25 万行更新加删除，`EXTREME` 为其一半）。`EXTREME`
下 1000 万行的主表在 12 分钟内也多合并了 2 次，其 IO 代价未测量。

达不到自适应合并阈值的部署由每日合并清理。这一点是按数据库机制推断的，没有实测。

### 12.4 数据库表队列

每轮放入 100 条、取出 100 条：

| 场景 | 取出耗时 |
|---|---|
| 每秒 100 条，累计 0.9 万条 | 2.5 毫秒 |
| 每秒 100 条，累计 7.2 万条 | 18 毫秒 |
| 集中压测，累计 30 万条 | 70 毫秒 |
| 集中压测，累计 50 万条 | 200 毫秒 |

放入 100 条约 6.5 毫秒。每秒 100 条时 `NORMAL` 与 `EXTREME` 没有差别，12 分钟内未到合并阈值。集中压测时
`EXTREME` 在 45 万条后回落到 54 毫秒，`NORMAL` 与 `QUEUING` 继续上升。

### 12.5 单进程后端的空闲扫描

模拟没有任何待处理 Scope 时生产循环的负载，7 个制品。各档的内容：

| 档 | 内容 |
|---|---|
| 不查询 | 只打开数据库 |
| 现有做法 | 每 30 秒对每个制品执行一次不走索引的积压计数。现有单进程后端空闲时只有这一项周期查询 |
| 每 N 秒扫描 | 每 N 秒对每个制品执行一次 4.3 的请求扫描，另外每 30 秒各执行一次走索引的积压计数。这是本设计空闲时的负载 |
| 每 1 秒扫描，自动扫描事务不把关 | 在上一档之外，每次扫描还对每个制品执行一次自动扫描的事务：锁定 Lease 行、锁定调度状态行、读取数据库时间、提交，没有到期的扫描。用于说明 6.1 的把关省掉了什么 |

每档运行 120 秒，统计整个进程树。CPU 是占一个核的百分比。机器是 16 核的 Linux 虚拟机。

**SQLite 3.45.1**，经由 SQLAlchemy 异步引擎和 aiosqlite 访问，使用默认的回滚日志，与项目一致。

| 档 | 每制品 2 万行：CPU | 每制品 20 万行：CPU | 每秒线程唤醒 |
|---|---|---|---|
| 不查询 | 0.01% | 0.00% | 0 |
| 现有做法 | 0.08% | 0.64% | 2 |
| 每 1 秒扫描 | 0.47% | 0.45% | 73 |
| 每 5 秒扫描 | 0.12% | 0.11% | 17 |
| 每 30 秒扫描 | 0.02% | 0.04% | 5 |
| 每 1 秒扫描，自动扫描事务不把关 | 1.76% | 1.77% | 354 |

- 请求扫描单次中位数 0.58 毫秒，95 分位约 1 毫秒，与行数无关。
- 积压计数在每制品 20 万行时，不走索引为 27 毫秒，走索引为 0.55 毫秒。因此这一规模下每 1 秒扫描的占用低于
  现有做法。
- 自动扫描的事务单次中位数 1.9 毫秒。SQLite 上的锁定是一条不改变取值的 `UPDATE`，事务期间持有数据库的
  写锁。
- 所有档位下进程统计到的磁盘写入字节数都是 0，包括执行自动扫描事务的一档。没有进一步确认 SQLite 对不改变
  取值的更新是否落盘。

**内嵌 seekdb**（`pylibseekdb==1.4.0.post2`），经由它的同步接口访问，每制品 2 万行。引擎以一个独立的子进程
运行，有 61 个线程。导入数据后先空转 15 分钟，再依次测量。

| 档 | CPU | 每秒线程唤醒 | 120 秒内写入磁盘 |
|---|---|---|---|
| 不查询（开始时） | 2.41% | 743 | 27.2 MB |
| 每 1 秒扫描 | 2.62% | 768 | 27.2 MB |
| 每 5 秒扫描 | 2.62% | 779 | 27.2 MB |
| 每 30 秒扫描 | 2.48% | 749 | 27.1 MB |
| 每 1 秒扫描，自动扫描事务不把关 | 3.25% | 960 | 31.4 MB |
| 不查询（结束时） | 2.42% | 744 | 27.2 MB |

- 引擎在没有任何查询时就有约 2.4% 的占用、每秒约 740 次唤醒和每秒约 230 KB 的磁盘写入。
- 三档扫描的读数在 2.48% 到 2.62% 之间，每 1 秒和每 5 秒两档相同。每档只运行一次，这些差别与基线的差距
  不超过约 0.2 个百分点，一次运行分辨不出扫描间隔的影响。扫描不增加磁盘写入。请求扫描单次中位数 0.26 毫秒。
- 自动扫描的事务单次中位数 5.2 毫秒。不把关时比基线多约 0.8 个百分点、每秒约 220 次唤醒和每秒约
  35 KB 的磁盘写入，明显超出三档扫描之间的差别。
- 导入数据后的 15 分钟空转期间平均占用为 4.6%，高于稳定后的基线，属于导入后的后台活动。

结论：空闲时每 1 秒扫描在 SQLite 上占约 0.5% 的一个核；在内嵌 seekdb 上增加的占用不超过约 0.2 个百分点，
被引擎自身约 2.4% 的空闲占用盖过。这以自动扫描的事务由下次调度时间把关为前提；不把关时 SQLite 上约为 4 倍并每秒 7 次取得写锁，
内嵌 seekdb 上还会增加磁盘写入。

局限：每档只运行一次；负载是模拟的循环，不是真实的 Server 进程；机器是服务器规格，没有在笔记本上测量，
也没有测量耗电。每个调度间隔一次的自动扫描事务没有包含在"每 N 秒扫描"各档中，它的频率与单进程后端的
现有实现相同。使用数据库表队列时每次扫描还有一次队列长度查询，没有包含在内。

### 12.6 未测量

- 真实业务负载并发时的表现。
- 多节点。
- 额外合并的 IO 代价。
- 维护标记列和登记列对写入路径的开销。
- seekdb 上 `TABLE_MODE` 对合并节奏的实际影响。

## 13. 调优指导

以下内容在实现时写入运维文档。

| 现象 | 调整 |
|---|---|
| 发现耗时在两次合并之间持续上升，峰值接近发现超时 | 把 intents 表改为更积极的合并档位：`ALTER TABLE pc_artifact_processing_intents SET TABLE_MODE = 'EXTREME'`。代价是主表更频繁地合并 |
| 数据库上 master 节点的查询占用明显 | 增大 `artifact_processing_scan_interval_seconds`，取出间隔不必跟着调整。每个繁忙制品在默认设置下平均每次扫描约 0.1 秒 |
| 新任务开始得慢 | 减小扫描间隔或取出间隔。任务从被接受到开始执行，最多经过一个扫描间隔加一个取出间隔 |
| worker 节点很多，对队列的访问过于频繁 | 增大 `artifact_processing_pop_interval_seconds` |
| 模型服务被限流 | 按 worker 节点数下调 `<制品>_max_workers` |
| 节点崩溃后任务很久才被接手 | 下调该制品的 `worker_timeout_seconds`。接手等待约为超时加 60 秒 |

需要观察的指标：发现耗时、`unacknowledged_requests`、队列长度、各节点的 `used_workers`、排队等待时间。

## 14. 代码改动清单

| 文件 | 改动 |
|---|---|
| `persistence/tables.py` | intents 新列和索引；队列表 |
| `persistence/migrations/` | 新迁移：加列、建索引、回填、建队列表（带退回） |
| `persistence/processing_intents.py` | 标记列维护；`scan` 改查询并返回新列；`pending_observation` 改查询；新增登记、释放、写报告、清空登记的方法；`acknowledge` 清空登记和报告并推进版本 |
| `runtime/processing_queue.py`（新） | 抽象类和内存实现 |
| `runtime/processing_database_queue.py`（新） | 数据库表实现。放在 `runtime` 下：抽象类在 `runtime`，而 `runtime` 包的初始化会导入 `persistence`，反向放置会形成循环导入 |
| `runtime/processing_queue_redis.py`（新） | Redis 实现，可选依赖 |
| `runtime/artifact_processing.py` | 拆分生产循环与消费循环；删除内存就绪队列和退避时间；失去任期时不再取消 Worker，内存队列下排空本地队列并记住上一个任期；`family_status` 改来源；`observe_scope` 只保留本节点内存中的 `running_seconds` 和 `pending_since` |
| `persistence/supervision.py` | `try_acquire` 和 `start_single_process_term` 一并返回取得之前 Lease 行的持有者和代次，供内存队列判断是否连任（9.1） |
| `runtime/processing_contracts.py` | `ArtifactProcessingWorkAssignment` 去掉 `fence` |
| `server/worker_tracing.py` | 读取工作指派；随 `fence` 字段的去除调整 |
| `runtime/processing_discovery.py` | 任期开始时的对账。任期校验保留，经由 `mark_dirty` 维护标记列 |
| `runtime/processing_observation.py` | 新增从 intent 行计算调度观察的函数（10.1）；`observe_processing` 用它，再合并 `observe_scope` 的本地值 |
| `statistics/models.py`、`server/dashboard/labels.json`、`labels.en.json` | 类型不改：`waiting_capacity` 不再产生但保留。文案：全量检索并改写称观察来自"本进程""本地"的文案，不新增键，`waiting_capacity` 的三条保留 |
| `runtime/processing_execution.py` | `ScopeInvocation` 改为登记校验 |
| `runtime/topic_memory_scope.py`、`runtime/topic_memory_processing.py`、`persistence/topic_memory_budget.py` | 7 处校验替换，位置按加锁顺序（8.2）；额度行写登记标识；`work_block` 和 `work_failure` 改由消费循环在登记校验的事务中调用（7.3） |
| `processing_status.py`、`persistence/topic_memory_recovery.py` | 尝试存活判断改为比较登记；`processing_status.py` 的 `executor` 改用从 intent 行计算的调度观察 |
| `runtime/config.py`、`runtime/composition.py` | 新配置；按配置构造队列；每个后台节点启动消费循环 |
| `server/operational_metrics.py` | 新增和调整的指标 |
| 两种语言的配置、可观测性、部署文档 | 新配置、指标含义、调优指导、`max_workers` 含义变化 |

HTTP 契约：处理状态响应的字段和枚举不变；行为上 `waiting_capacity` 不再出现，调度观察的状态可以取 `dirty`，
`evidence` 中 `executor` 一项的来源为 `processing_schedule`、持久性为 `durable`。`openapi/powercontext.yaml`
中把调度状态描述为"本地调度采样"的说明文字改为"读取自处理 intent"，并重新生成 Python 与 Desktop 代码、
补一条 Desktop 契约资格记录。

## 15. 测试

| 类别 | 内容 |
|---|---|
| 队列契约 | 同一组测试运行于三个实现类：`put` 去重、`pop` 移除且按放入顺序、`size`、空队列、并发 `pop` 不重复交付 |
| 标记列 | 每个仓储方法之后，标记列与计数器一致；迁移回填正确 |
| 登记 | 两个消费者同时登记同一 Scope 只有一个成功；到期后可被覆盖；未到期不可覆盖 |
| 版本比对 | 消息排队期间 Scope 失败、被阻塞或完成后，该消息被丢弃；遇到冲突、正常关闭或登记到期后，该消息仍可登记；三个队列实现类往返后版本值不变 |
| 结局 | 7.2 中每一行的登记、`last_report` 和 `report_generation` 结果；节点关闭期间返回"被取消"的调用不计失败 |
| 提交校验 | 登记被覆盖后，旧 Worker 的每一种业务事务都失败，进度、发布和确认均未改变 |
| 退避 | 失败报告在重启和换主后仍然生效；冲突不改动报告；确定性抖动在不同节点一致；更新的请求使被阻塞的 Scope 提前重查 |
| 丢失与重复 | 清空队列、重复放入、取出后丢弃，已接受的工作最终完成且只完成一次 |
| 多节点 | 两个真实进程在同一数据库上并发处理不同 Scope；终止其中一个后另一个在登记到期后接手 |
| 内存队列下的换主 | 旧 master 节点在新任期开始前启动的 Worker 不能提交并自行退出；新任期开始后启动的正常完成；失去任期的节点不再从本地队列启动新的调用；同一进程失去任期后又取回且中间无人上任时，正在执行的调用正常完成；进程重启或中间有其他节点上任时登记被清空 |
| 兼容 | 不配置队列时不导入 Redis 依赖；现有 Supervisor 行为测试在内存队列下通过 |
| 触发 | 两种后端上：本进程的显式请求立即触发扫描；没有任何通知时，到期的重试在一个扫描间隔内被放入；空闲且未到调度时间时不执行写事务；到达调度时间后自动扫描在一个扫描间隔内开始 |
| 负载 | 一个和多个 worker 节点下的吞吐、工作分布、排队等待、数据库开销和标记列写入开销 |

真实多节点和真实数据库的结果与进程内替身的结果分别报告。

## 16. 实施顺序

每一步都可以单独合并，前一步不依赖后一步：

1. **标记列和索引。** 加列、回填、改两个扫描查询和积压计数。不改变任何行为，单独解决规模问题。
2. **登记与失败报告。** 加四列；`ScopeInvocation` 和 Topic Memory 改为登记校验；退避改为读行上的报告。
   此时仍是进程内派发，只有 master 节点执行。
3. **队列抽象与内存实现。** 拆分生产循环和消费循环，用内存队列连接。行为与第 2 步相同。
4. **数据库表队列。** 加表和实现类，开放配置。多节点执行从这一步开始可用。
5. **状态接口和指标。** 改为读行；新增指标；文档。
6. **Redis 队列。**

提交为四个 PR，每个 PR 合并后都可以发布：

| PR | 包含的步骤 | 合并后的行为 |
|---|---|---|
| 一 | 第 1 步 | 行为不变，发现查询走标记列索引 |
| 二 | 第 2、3 步，以及第 5 步中单个 Scope 的状态改为读行 | 单节点执行，登记、失败报告、生产与消费循环、内存队列全部生效 |
| 三 | 第 4 步，队列类型的 `database` 取值，第 5 步中的队列指标和调优文档 | 多节点执行可用 |
| 四 | 第 6 步 | 增加 Redis 队列 |

第二个 PR 开放队列类型、扫描间隔、取出间隔和队列长度上限四项配置。队列类型（`runtime.artifact_processing_queue`）
此时只接受 `memory`，`database` 和 `redis` 两个取值随各自的队列实现加入。

## 17. 爆炸范围

本节用于判断改动的影响面，并据此确定测试要覆盖到哪里。每一项改动列出它波及的调用方和行为、需要回归的
现有测试，以及需要新增的覆盖。调用方清单来自对代码基线的检索，路径相对于 `src/powercontext/`。

总的判断：改动落在所有部署都在使用的调度和执行路径上，不是可选的旁路，不配置队列的默认部署同样走新
路径。它不改动业务数据的结构和内容。

### 17.1 受影响的部署

| 部署 | 走到的新路径 |
|---|---|
| 单进程后端（SQLite、内嵌 seekdb），默认配置 | 标记列扫描、登记校验、行上的退避、周期扫描 |
| 多进程后端，一个后台节点，默认配置 | 同上，另加自动扫描事务的把关和失去任期的发现时间变化（6.1） |
| 多进程后端，多个后台节点，内存队列 | 同上，另加内存队列下的换主（第 9 节） |
| 配置了数据库表或 Redis 队列 | 以上全部，另加多节点执行、队列实现类 |
| 只有 `api` 角色的节点 | 不运行生产和消费循环，但接受写入和显式请求时维护标记列 |

测试矩阵因此至少要有：SQLite、内嵌 seekdb、OceanBase 三种后端各自的默认配置，以及 OceanBase 上的数据库表
队列和 Redis 队列。

### 17.2 标记列（实施步骤 1）

intents 的计数器只通过 `builtin/persistence/processing_intents.py` 的仓储方法写入，没有其他模块直接更新这张
表。因此标记列是否一致，取决于这几个方法和它们的全部调用方：

| 方法 | 调用方 | 所在路径 |
|---|---|---|
| `ensure` | `builtin/dream/service.py`、`builtin/artifacts/profile/service.py`、`review.py`、`builtin/persistence/processing_migration.py`；`request` 内部也先调用它 | 首次登记 Scope。它只插入一行，四个计数器和两个标记列都是 0，不接受也不标记任何工作 |
| `mark_dirty_many` | `builtin/persistence/sources.py`（两处） | **前台的 Source 写入**，与业务写入同一事务 |
| `mark_dirty` | `builtin/artifacts/profile/service.py`（两处）、`management.py`、`review.py` | Profile 的写入、管理和审阅 |
| | `builtin/runtime/processing_discovery.py` | 任期开始时的对账 |
| | `builtin/persistence/processing_migration.py` | 旧待处理记录的迁移 |
| `request` | `server/plugins.py`（两处） | 插件采集 |
| | `builtin/dream/service.py`（三处） | Dream |
| | `builtin/runtime/relational.py`（`request_topic_memory_flush`） | Topic Memory 立即刷新 |
| | `builtin/persistence/topic_memory_recovery.py` | Topic Memory 管理员重试 |
| | `builtin/persistence/processing_migration.py` | 旧待处理记录的迁移 |
| `admit` | `builtin/runtime/artifact_processing.py` | 自动扫描准入 |
| `acknowledge` | `builtin/runtime/processing_execution.py`、`builtin/runtime/topic_memory_scope.py` | 所有处理器的完成确认 |

这张表按两种方式检索后核对一致：按方法名检索调用点，以及列出所有导入该仓储的模块（共 15 个，其余只调用
`load` 或 `max_sequence`）。

读取方：`scan` 和 `pending_observation`（Supervisor）、`load`（`builtin/processing_status.py`、两个处理器的
提交校验、迁移框架的就绪检查）、`max_sequence`（`builtin/persistence/supervision.py`），以及直接读这张表的
`builtin/runtime/processing_observation.py`。

这一步最需要防的缺陷是标记为 0 而计数器显示待处理：该 Scope 不再被发现，也不报错。其次是 Source 写入
事务因新增的列写入而失败或变慢，这是本设计唯一触及前台路径的地方。

| 覆盖 | 内容 |
|---|---|
| 回归 | `tests/builtin/persistence/test_processing_intents.py`、`test_processing_storage_backends.py`、`test_processing_pending_age.py`、`test_processing_migration.py`；`tests/builtin/runtime/test_processing_scheduler.py`、`test_profile_automatic_admission.py`；`tests/e2e/test_dashboard_source_consumption.py`、`test_server_metrics_oceanbase.py` |
| 新增：一致性 | 上表每个方法、每种分支（`ensure` 新建和已存在、首次插入、已存在、批量、`increment` 大于 1、`acknowledge` 部分确认、带 `clean_generation` 和不带、`admit` 加一和不加一）之后，两个标记都等于由计数器算出的值。在三种后端上运行 |
| 新增：端到端 | 经由每个调用方的公开入口（写入 Source、Profile 的写入、管理和审阅、插件采集请求、Dream 请求、Topic Memory 立即刷新、Topic Memory 管理员重试、任期开始时的对账）产生的待处理 Scope 都能被请求扫描或自动扫描发现；只经过 `ensure` 的 Scope 不被发现 |
| 新增：迁移 | 从已发布版本升级后，现有行的标记与计数器一致；重复执行回填结果不变；迁移框架登记的各升级来源都通过 |
| 新增：查询 | 两个扫描和积压计数在三种后端上使用新索引；积压计数达到上限时输出截断标志 |
| 测量 | Source 写入事务在加入标记列前后的耗时（第 18 节的"写入路径开销"） |

### 17.3 登记校验与失败报告（实施步骤 2）

任期校验（`require_fence`）今天出现在这些模块，改动后各自的去向：

| 模块 | 今天 | 改动后 |
|---|---|---|
| `builtin/runtime/processing_execution.py`（`ScopeInvocation`） | 每个业务事务和完成确认 | 登记校验 |
| `builtin/runtime/topic_memory_scope.py`、`topic_memory_processing.py`、`builtin/persistence/topic_memory_budget.py` | 7 处 | 登记校验 |
| `builtin/runtime/artifact_processing.py` | 请求扫描、自动扫描、作废任期 | 请求扫描不再校验；其余保留 |
| `builtin/runtime/processing_discovery.py` | 对账 | 保留 |

`ScopeInvocation` 的使用方，即提交方式随之改变的全部处理器：`builtin/runtime/family_processing.py`、
`atomic_memory_processing.py`、`dream_processing.py`、`relational.py`，`builtin/artifacts/profile/service.py`，
`builtin/dream/service.py`，`builtin/plugins/collector.py`、`executor.py`。加上不使用它的 Topic Memory，后台
处理的所有制品都在范围内，包括插件制品。

`ArtifactProcessingWorkAssignment` 去掉 `fence` 字段，波及构造或读取它的模块：上述处理器，以及
`server/worker_tracing.py`。

| 覆盖 | 内容 |
|---|---|
| 回归 | `tests/builtin/runtime/test_artifact_processing.py`、`test_family_processing.py`、`test_topic_memory_processing.py`、`test_topic_memory_scope.py`、`test_topic_memory_security.py`、`test_topic_memory_recovery.py`、`test_topic_memory_terminal_frontier.py`、`test_topic_memory_head_conflict.py`、`test_work_continuity.py`、`test_processing_scan_rollback.py`；`tests/builtin/persistence/test_supervision.py`；`tests/e2e/test_artifact_processing_persistence.py`、`test_topic_memory_processing.py`、`test_topic_memory_recovery_migration.py`、`test_artifact_dreaming.py`、`test_atomic_memory_supervisor_generation.py`、`test_rfc2086_worker_acceptance.py`、`test_worker_logging.py`、`test_worker_otlp.py`；`tests/plugin_support.py` 支撑的插件处理测试 |
| 新增：每个处理器 | 对上面列出的每个处理器：登记有效时能提交；登记被覆盖或清空后，它的每一种业务事务都失败，进度、发布和确认都没有改变 |
| 新增：结局 | 7.2 每一行的登记、`last_report`、`report_generation` 结果 |
| 新增：退避 | 失败报告在进程重启和换主后仍生效；冲突不改动报告；抖动在不同节点一致 |
| 新增：Topic Memory | 额度行与登记比较后，正在运行的尝试不被判为中断；登记到期但未被覆盖时仍不被判为中断；登记被覆盖或清空后被判为中断。最后一次额度内的尝试在另一个节点执行时，生产循环的扫描、状态查询和阻塞恢复都不保存阻塞。被接手后旧执行者不能发布，它的 `work_failure` 不修改接手者的额度行。7 处校验所在的事务与内容写入、管理员重试并发时不死锁。`processing_status.py` 的阻塞展示和 `topic_memory_recovery.py` 的恢复结果与改动前一致 |
| 新增：追踪和日志 | Worker 进程的日志和追踪中仍有 `worker_id`；原先取自 `fence` 的字段有明确去向 |

### 17.4 生产与消费循环、触发、内存队列（实施步骤 3）

`builtin/runtime/artifact_processing.py` 的 Supervisor 被拆分，它的内存状态（就绪队列、退避、阻塞）改变来源。
波及读取这些状态的模块（17.6），以及依赖现有调度行为的测试。

| 行为变化 | 波及 |
|---|---|
| 单进程后端改为周期扫描 | SQLite 和内嵌 seekdb 的全部部署；依赖"空闲时不访问数据库"的测试 |
| 自动扫描事务在所有后端由下次调度时间把关 | 多进程后端的自动处理节奏 |
| 失去任期的发现时间变长 | 多进程后端换主期间 |
| 失去任期的节点不取消 Worker 进程 | 内存队列下的换主；依赖"失去任期即取消"的测试 |
| 阻塞检查从派发前移到登记之后，由消费循环执行；生产循环不再保存阻塞记录 | 仅 Topic Memory（唯一注册 `work_block` 的制品） |
| 调用准入过滤移到登记事务 | 注册了 `invocation_scope_filter` 的制品（`server/plugins.py`） |

| 覆盖 | 内容 |
|---|---|
| 回归 | `tests/builtin/runtime/test_processing_scheduler.py`、`test_artifact_processing.py`、`test_processing_composition.py`、`test_processing_scan_rollback.py`、`test_profile_automatic_admission.py`、`test_processing_observations.py`；`tests/e2e/artifact_supervisor_real.py` 支撑的真实 Supervisor 测试；`tests/e2e/test_topic_memory_privacy.py` |
| 新增：触发 | 两类后端上：本进程的显式请求立即触发；没有通知时到期的重试在一个扫描间隔内放入；空闲且未到调度时间时不执行写事务；到调度时间后自动扫描在一个扫描间隔内开始 |
| 新增：内存队列换主 | 9.1 和 9.2 的每种情况：新任期清空；同一进程连任不清空；进程重启后清空；旧节点排空本地队列；两种 Worker 进程的结果 |
| 新增：阻塞与准入 | 带 `blocked` 报告且未到重查时间的 Scope 不进入队列；到重查时间后被放入，仍被阻塞时重写报告且不启动 Worker 进程；更新的请求使它提前放入；7.2 中启动前的四种情况；准入过滤拒绝的 Scope 不被登记 |

### 17.5 队列实现（实施步骤 4、6）

只影响选择了对应队列的部署。数据库表队列新增一张表；Redis 队列新增一个可选依赖和一个外部服务。

| 覆盖 | 内容 |
|---|---|
| 契约 | 同一组测试运行于三个实现类（第 15 节） |
| 新增：多节点 | 两个真实进程在同一数据库上处理不同 Scope；同一 Scope 被两个节点取到时只有一个执行；终止一个节点后另一个在登记到期后接手 |
| 新增：队列故障 | 清空队列、重复放入、取出后丢弃、队列连接中断并恢复，已接受的工作最终完成且只完成一次 |
| 新增：配置 | 不配置时不导入 Redis 依赖；选择 `redis` 而未提供地址时启动失败；任意数据库后端与队列的组合都能启动 |
| 新增：建表 | 在项目支持的各数据库版本上实际创建队列表，`TABLE_MODE` 被接受或正确退回 |

### 17.6 状态接口与指标（实施步骤 5）

读取 Supervisor 状态的模块：

| 读取的内容 | 模块 |
|---|---|
| `family_status` | `builtin/runtime/application.py`、`builtin/runtime/extraction_diagnostics.py`、`server/metrics.py`、`server/operational_metrics.py` |
| `observe_scope` 和调度观察 | `builtin/processing_status.py`（`processing-status` 接口、Dashboard 的处理状态页和 Source 消费页）、`builtin/runtime/processing_observation.py`（`POST /v1/stats` 的 `by_scope[].processing`） |
| `waiting_capacity` | 产生：`builtin/runtime/artifact_processing.py`。类型：`builtin/statistics/models.py`；`openapi/powercontext.yaml` 的枚举及由它生成的 `http/_generated/models.py`、`schema.py`，Desktop 的 `desktop/ui/src/generated/api.d.ts`、`ipc.ts` 和 `desktop/src-tauri/src/transport/wire.rs`。文案：`server/dashboard/labels.json` 和 `labels.en.json`，各三个键（`source_consumption_reason_waiting_capacity`、`auto_clue_waiting_capacity`、`ps_schedule_waiting_capacity`） |
| `max_workers` | `server/dashboard/runtime.py`、`server/metrics.py`、`server/plugins.py`、`plugins.py` |

对外可见的变化：部署级的数量只由 master 节点输出；各节点的 Worker 计数需要由采集端相加；`waiting_capacity`
不再出现；有未处理内容、尚无请求的 Scope 调度观察的状态由 `idle` 变为 `dirty`，原因仍是 `idle`；Dashboard 的
提取诊断变为节点本地；`max_workers` 的含义变为每节点。

| 覆盖 | 内容 |
|---|---|
| 回归 | `tests/builtin/test_processing_status.py`；`tests/builtin/runtime/test_extraction_diagnostics.py`、`test_processing_error_metrics.py`、`test_processing_observations.py`；`tests/test_dashboard_artifact_processing.py`、`test_dashboard_processing.py`、`test_dashboard_processing_status.py`、`test_dashboard_runtime_configuration.py`、`test_processing_metrics.py`、`test_operational_metrics.py`、`test_operational_metrics_scaling.py`、`test_metrics_merge.py`、`test_metrics_snapshot_publication.py`、`test_observability_health.py`、`test_runtime_readiness_observations.py`、`test_service_flow_observability.py`；`tests/e2e/test_extraction_diagnostics.py`、`test_server_metrics_oceanbase.py` |
| 新增：状态 | 10.1 表中每种行状态的返回，在 `processing-status` 和 `POST /v1/stats` 两个接口上各验证一遍，结果一致；非 master 节点也能回答；`pending_since` 和 `running_seconds` 在不掌握它们的节点上为空；原因由状态唯一决定，任何情况下不返回 `waiting_schedule`；`POST /v1/stats` 选中多个 Scope 时查询次数不随 Scope 数增加 |
| 新增：指标 | 10.2 每个键的来源和输出节点；多副本下部署级数量不重复；积压计数的截断标志 |
| 契约 | 枚举不改，`make contract-test` 继续通过；Worker 全部占满时排队的 Scope 返回 `waiting_dispatch`，任何情况下不返回 `waiting_capacity` |
| 新增：文案 | Dashboard 的处理状态页、Source 消费页和自动状态页对调度观察为 `dirty` 的 Scope 显示正确；两种语言的文案中不再有称观察来自本进程或本地的说法；两种语言的文案键保持一致 |

### 17.7 运行时的故障域

改动完成后单个组件故障波及的范围。每一行对应一个要做的故障注入测试。

| 故障 | 波及 | 持续 |
|---|---|---|
| master 节点宕机 | 它负责的制品不再有新任务放入，`global` 模式下是全部制品。共享队列下正在执行的调用不受影响 | 到新 master 节点当选，最长约一个 Lease 时长（默认 15 秒） |
| 一个 worker 节点宕机 | 它正在执行的 Scope | 共享队列下到登记到期（默认约 11 分钟）；内存队列下到新任期清空登记 |
| 队列后端不可用 | 所有制品的新任务。正在执行的调用继续并能提交 | 到队列恢复 |
| 数据库不可用 | 全部，与今天相同 | 到数据库恢复 |
| 一个 Scope 反复失败 | 仅该 Scope | 直到输入或处置变化 |
| 一个制品的队列满 | 仅该制品暂停放入，其他制品继续 | 到消费跟上 |
| 一个制品的发现查询变慢或超时 | `global` 模式下所有制品共用一个循环，其他制品的扫描被推迟 | 与今天相同 |
| `max_workers` 没有按节点数折算 | 对模型服务的并发成倍增加。后台与前台共用同一模型额度时是否波及前台，没有验证 | 到配置修正 |

### 17.8 不在范围内的部分

以下部分没有被改动，测试不需要为本设计扩展覆盖，运行现有回归即可：

- Source 和制品的表结构与内容。
- 召回、检索和上下文准备路径。
- 各处理器的输入选择、生成、审阅和发布逻辑。
- 除处理状态之外的 HTTP 接口。
- 迁移框架中读取 intents 表的就绪检查（`migrations/server_resources/` 下的几个模块只读取 `scope_id` 和
  `binding_name`）。

## 18. 风险与待确认

| 项 | 说明 |
|---|---|
| 写入路径开销 | 每次计数器翻转多一次索引维护，每次调用多一次登记写入。未测量，第 1、2 步各自需要给出数据 |
| 内存队列下换主时的重复调用 | 旧 master 节点上登记已被清空的 Worker 进程要到下一次业务提交才退出，期间可能与新 master 节点重复调用模型（9.2）。今天是立即取消 |
| 失去任期的发现时间 | 多进程后端上由最长一个扫描间隔变为最长一个续租周期（默认约 5 秒）。期间旧 master 节点多放入的消息由队列去重和登记纠正（6.1） |
| 崩溃后的接手等待 | 使用共享队列时最长约为 Worker 超时加 60 秒。续期可以缩短，留作后续 |
| 检查约束 | 标记列与计数器的一致性约束需要在三个后端上验证 |
| 单进程后端的周期扫描 | 模拟测量中，每 1 秒扫描在 SQLite 上占约 0.5% 的一个核，在内嵌 seekdb 上增加的占用不超过约 0.2 个百分点，在单次运行的波动范围内（12.5）。前提是自动扫描的事务由下次调度时间把关（6.1）。未在真实 Server 进程和笔记本上验证 |
| 数据库表 `pop` 的竞争 | 多个节点读到同一批队首行。节点很多时落空比例上升，需要在多节点负载中观察 |
