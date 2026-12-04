# 地质岩芯样品编目索引契约规范（SPEC）

## 1. 领域模型与数据契约

### 1.1 钻孔岩芯样品记录（`CleanedCoreSample` / `ManifestSampleRow`）

| 字段 | 类型 | 约束与单位 | 说明 |
|---|---|---|---|
| `sample_id` | `str` | 非空唯一主键 | 岩芯样品编号，例如 `CORE-ZK204-003` |
| `borehole_id` | `str` | 非空大写规范化 | 钻孔编号，例如 `ZK-204` |
| `top_m` | `float` | `0.0 <= top_m < bottom_m` | 岩芯段顶深（米），半开区间左端点（含） |
| `bottom_m` | `float` | `bottom_m <= max_borehole_depth_m` | 岩芯段底深（米），半开区间右端点（不含） |
| `lithology` | `str` | 非空 | 岩性命名与蚀变特征 |
| `minerals` | `tuple[str, ...]` | 去重有序元组 | 主要伴生/蚀变矿物清单 |
| `bulk_density` | `float` | `[1.0, 8.5]` g/cm³ | 岩芯容重测量值 |
| `recovery_pct` | `float` | `[0.0, 100.0]` % | 岩芯采取率百分比 |
| `description` | `str` | UTF-8 文本 | 地质编录原始描述，保留精确字符跨度 |
| `batch_code` | `str` | 非空 | 编目批次号 |
| `state` | `str` | `active` / `retracted` | 清单记录生命周期状态 |
| `row_version` | `int` | `>= 1` 严格递增 | 乐观锁版本号，防陈旧更新覆盖 |

### 1.2 半开孔深区间语义

- 所有钻孔岩芯段与检索深度窗统一采用半开区间 `[top_m, bottom_m)`。
- 单点测深 `depth_m` 归属判定为 `top_m <= depth_m < bottom_m`。
- 两区间 `[a, b)` 与 `[c, d)` 的重合长度定义为 `max(0.0, min(b, d) - max(a, c))`。
- 相邻孔深分段如 `[0.0, 45.5)` 与 `[45.5, 120.0)` 在端点 `45.5` 交集为 `0.0`，连续切分后所有分桶重合米数总和严格守恒。

## 2. 倒排世代与勘误回滚状态机

1. **增量发布（`build_and_publish_epoch`）**
   - 校验阶段计算图 `BUILD_GRAPH` 无环。
   - 过滤 `state == 'retracted'` 及 Tombstone 集合，按 `segment_size` 切分不可变倒排分段。
   - 将原 `is_live = 1` 世代置零，插入新世代记录并清空旧内存缓存。
2. **缓存命中与配置失效（`acquire_index`）**
   - 缓存键由 `epoch:{epoch_id}|cfg:{digest_rerank_profile(profile)}` 唯一确定。
   - 任意切词开关或权重参数修改都会改变 `config_digest`，自动淘汰该世代旧配置缓存并重新物化索引。
3. **勘误撤回回滚（`execute_revert`）**
   - 校验 `errata_id`、`reason`、`retracted_sample_ids` 及 `target_epoch <= live_epoch`。
   - 将撤回样品状态标记为 `retracted` 并记入累积 Tombstone 集；从 `target_epoch` 恢复未被撤回样品为 `active`，并按目标世代 `sample_epoch_snapshots` 冻结记录还原岩性/孔深字段。
   - 主动清空倒排内存缓存并签发严格递增的新世代 `after_epoch > before_epoch`，持久化至 `errata_reverts`。
   - **超时重试幂等**：`errata_revert_idempotency` 以 `errata_id` 为主键保存请求摘要与首次回执；同一勘误单（规范化摘要一致）重试直接返回首次回执，不新增 `errata_reverts` 记录、不签发新世代；摘要不一致返回 `ERRATA_IDEMPOTENCY_CONFLICT`。

### 2.1 勘误入口联合提交（M8 `errata_entry`）

1. **增量入库与勘误同时提交（`ErrataEntryService.submit` / `POST /api/errata/submit` / `errata-submit`）**
   - 一次入口调用接收 `errata_id/engineer/reason/retracted_sample_ids/target_epoch` 与同批 `records`（可选 `expected_versions`）；先预检勘误指令合法性，再清洗入库增量记录，随后执行撤回并把增量样品 ID 并入本次唯一新世代（`extra_live_ids`）。
   - 案件台账 `errata_cases` 以 `errata_id` 为主键保存完整首次结果 `first_result_json`；同单重试返回首次结果并标记 `idempotent_replay=true`，库内 `errata_reverts`/`posting_epochs`/`errata_cases` 计数不增加。
   - 撤回生效后，任何常规发版（普通 `ingest` 或 `build_and_publish_epoch`）都以 `state='active'` 候选 + 全量 `retracted`  ID 并集 Tombstone 双重过滤，已撤样品在当前检索与新世代中均不可见。

2. **世代快照与当时记录呈现（`sample_epoch_snapshots`）**
   - 每次 `build_and_publish_epoch` 在发布事务内为世代所辖每条样品冻结完整清单记录（含 `lithology/top_m/bottom_m/minerals/row_version` 等）。
   - `acquire_index(epoch_id=N)` 优先从该世代快照物化；回查旧世代或检索携带 `epoch_id=N` 时，岩性与孔深一律按 `N` 发布当时的值呈现，不受后续乐观锁改写影响。
   - 勘误回退到目标世代时，目标快照字段被还原到 `core_samples`，回退后的新生效世代同样呈现当时记录。

3. **同号补测件到库与原号追溯（`receive_materials` / `trace_original_number`）**
   - 补测件契约 `SupplementalMaterial` 以 `material_id`（来件号）为主键，携带 `original_sample_id`（原号）、`errata_id`、复检结论、检测报告号与复测孔深/岩性；支持 JSON/TSV 与中英文字段别名、单位归一。
   - 到库后既写入 `supplemental_materials` 证据台账，又以 `catalog_sample_id`（缺省取 `material_id`）作为**新证据记录**经 M1 清洗、M2 落库并发布新世代，使其可被孔深检索召回。
   - `trace_original_number(original_sample_id)` 沿原号聚合：当前旧样记录、各世代冻结快照、勘误撤回记录、案件、全部补测来件、裁定与绑定，输出有序 `chain`；复检可沿原号追到来件与复录依据。

4. **依据补测材料裁定复录与原号绑定（`adjudicate` / `POST /api/errata/adjudicate`）**
   - 裁定取值归一为 `RERECORD`（复录）或 `UPHOLD_WITHDRAWAL`（维持撤回，兼容 `REJECT`/`维持撤回` 等别名）。
   - 裁定 `RERECORD` 必须存在 `basis_material_ids` 指向的同原号补测材料（或显式 `rerecord_record`），否则抛出 `RERECORD_REQUIRES_SUPPLEMENTAL_BASIS`；材料与原号/勘误单不匹配分别抛出 `BASIS_MATERIAL_ORIGINAL_MISMATCH` / `BASIS_MATERIAL_ERRATA_MISMATCH`。
   - 复录依据首份补测材料（或显式记录）生成新的可用编目记录，默认编号 `{原号}-R{n}`，也可由 `rerecord_sample_id` 指定（样例为 `CORE-ZK204-006-R1`）；写入 `sample_number_bindings(original_sample_id → record_sample_id, is_current=1)`，并把该原号旧当前绑定置为历史。
   - 裁定结果落 `errata_decisions`（`UNIQUE(errata_id, original_sample_id)`），同键重试返回首次裁定且不产生第二条绑定/复录记录；裁定与到库事件写入 M7 谱系（事件类型 `SUPPLEMENT_ARRIVAL` / `ERRATA_ADJUDICATION`）与原子快照。
   - 当前检索结果通过编排层 `_annotate_lineage_tags` 附加 `lineage` 标签与顶层 `record_role`：`catalog`（普通样）、`original_withdrawn`（已撤旧样，仅历史世代可能出现）、`supplementary_evidence`（同号新证据，带 `original_sample_id/material_id/test_report_no`）、`rerecorded`（当前复录记录，带原号链接），从而在同一孔深检索中分清旧样与新证据。

## 3. 数值稳定重排与空集评估约定

- **LogSumExp 与 Softmax**：计算 `scaled_i = logit_i / temperature`，先减去局部最大值 `peak = max(scaled)` 再指数求和，保证极端 `±500` 输入不产生 `Inf`/`NaN`，概率和恒为 `1.0`。
- **批不变性（Batch Invariance）**：批检索与批重排均对变长样本构造显式 `valid_mask`，仅在有效位上进行打分与归一化，禁止引入批内跨查询统计量，确保 `batch=1` 与混长拼批误差 `< 1e-6`。
- **空正样本与空命中评估**：
  - 标注正样本为空的查询记为 `status = "NO_POSITIVE_LABELS"`，对应单条指标为 `None` 并计入 `empty_positive_queries`，不参与除零运算。
  - 全部查询无正样本时批状态返回 `ALL_EMPTY_POSITIVES` 且宏/微平均归零，杜绝全负桶假高分。

## 4. 谱系快照与 HTTP / CLI 协议

### 4.1 原子 JSON 快照

- 每次 `PUBLISH`、`SEARCH`、`SEARCH_BATCH`、`REVERT` 均记录至 SQLite `lineage_events` 并调用 `write_json_atomically`（同目录临时文件 + `fsync` + `os.replace`）落盘至 `CORE_INDEX_ARCHIVE_DIR`。
- 快照包含 `payload_sha256`、`epoch_id`、`revert_seq`、`config_digest`，可通过 `verify_snapshot_integrity` 随时核验文件未被截断或篡改。

### 4.2 HTTP 诊断接口（默认容器端口 `8000`，Compose 映射 `18325:8000`）

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/healthz` | 返回 WAL 状态、`live_epoch_id`、`config_digest`、`revert_seq` 与活跃样品计数 |
| `GET` | `/routes` | 返回全部已注册 HTTP 路由清单 |
| `GET` | `/api/epochs` | 返回历史世代列表与当前生效世代 |
| `GET` | `/api/lineage` | 返回谱系台账统计与最近谱系事件 |
| `POST` | `/api/ingest` | 接收 `records`、可选 `expected_versions`，完成清洗、落库与新世代发布 |
| `POST` | `/api/search` | 支持单条或 `queries` 批量半开孔深区间检索与重排，命中附加勘误谱系标签 |
| `POST` | `/api/revert` | 接收勘误撤回指令，执行世代原子回滚并写入谱系快照（同 `errata_id` 重试幂等） |
| `POST` | `/api/errata/submit` | 勘误入口联合提交：`errata_*` 指令 + 同批 `records` 增量一次生效，重试返回首次结果 |
| `POST` | `/api/errata/supplements` | 同号补测件到库登记（`materials` 列表或单件对象），证据入台账并发布检索世代 |
| `POST` | `/api/errata/adjudicate` | 依据补测材料裁定 `RERECORD`/`UPHOLD_WITHDRAWAL`，返回复录记录与原号绑定 |
| `GET` | `/api/errata/cases` | 查询勘误案件（可带 `errata_id`）、裁定、补测件与绑定 |
| `GET` | `/api/errata/trace` | 按 `original_sample_id` 沿原号追溯旧样/世代快照/撤回/来件/裁定/绑定链条 |
| `GET` | `/api/errata/supplements` | 按 `original_sample_id` 或 `errata_id` 查询补测件台账 |
| `GET` | `/api/errata/numbers/{original_sample_id}` | 原号追溯的路径参数等价路由 |

### 4.3 CLI 子命令

- `serve`：启动多线程 HTTP 服务。
- `ingest`：清洗并入库 TSV 岩芯台账，输出清洗条数、隔离脏行、锁冲突与新世代信息。
- `search`：按孔深半开区间与岩性词元执行检索重排，输出含 `record_role/original_sample_id/lineage` 标签。
- `revert`：根据勘误通知 JSON 执行撤回回滚；同一勘误单重复执行返回首次回执。
- `errata-submit`：读取勘误入口提交单 JSON（可含 `incremental_tsv` 或内联 `records`），联合完成增量入库与勘误撤回；同单重试幂等。
- `supplement`：登记同号补测件（JSON 列表/对象或 TSV），输出到库证据记录与新世代。
- `adjudicate`：读取裁定请求 JSON，依据补测材料执行复录/维持撤回并输出原号绑定。
- `trace`：按 `--original-sample-id` 输出沿原号的完整追溯链条。
- `errata-cases`：列出勘误案件、裁定与绑定（可 `--errata-id` 过滤）。
- `errata-flow`：一键演示 M8 全流程（联合提交→重试→补测→追溯→裁定复录→带标签检索）。
- `lineage`：查看谱系事件与快照完整性核验结果。
- `demo`：一键执行基线入库、增量发布、脏数据隔离、勘误撤回回滚与谱系核验演示。
