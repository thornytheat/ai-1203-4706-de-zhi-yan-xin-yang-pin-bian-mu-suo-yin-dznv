> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 地质岩芯样品编目索引（`core_sample_index`）

面向地质岩芯库编目工程师的钻孔岩芯样品增量编目索引与勘误回滚后端系统。系统仅依赖 Python 3.11 标准库，围绕「增量分段发布 → 勘误撤回原子回滚 → 半开孔深区间检索 → 数值稳定重排 → 谱系原子快照」构建可审计的检索工作流。

## 核心能力

- **钻孔编目记录清洗与脏行隔离**：自动归一全角数字、千分位逗号和长度/密度/采取率单位后缀，保留地质描述文本到原文的字符级 `[offset_begin, offset_end)` 精确跨度映射，对深度倒置或非法数值行执行隔离。
- **岩芯清单 SQLite WAL 持久化与乐观锁**：基于 `row_version` 校验阻止陈旧提交无锁覆盖，保障多人修订同一钻孔岩芯记录时的版本安全。
- **增量倒排分段与配置驱动缓存失效**：支持按分段构建岩性/矿物倒排表与 Tombstone 过滤；内置三色 DFS 阶段计算图无环校验，并以 `epoch_id + config_digest` 驱动配置变更后的自动缓存重建。
- **勘误撤回与世代单调递增回滚**：撤回误编岩芯样品并恢复目标安全世代，强制签发严格递增的新世代号（`after_epoch > before_epoch`）同时清空内存旧缓存；同一勘误单超时重试按 `errata_id` 幂等返回首次回执，不新增世代或撤回记录。
- **勘误入口与同号补测复录闭环（M8）**：增量入库与勘误单一次联合提交并签发唯一生效世代；世代发布冻结样品全字段快照，回查/回退旧世代时岩性与孔深按当时记录呈现；同号补测件到库后沿原号可追溯来件与复检依据，当前检索以 `supplementary_evidence`/`rerecorded` 标签分清旧样与新证据；勘误入口依据补测材料裁定 `RERECORD`/维持撤回，并把原号绑定到复录记录（如 `CORE-ZK204-006 → CORE-ZK204-006-R1`）。
- **半开孔深区间检索与批不变打分**：严格遵循 `[top_m, bottom_m)` 左闭右开语义，相邻区间不重不漏；批查询通过显式有效掩码隔离 Padding 位，保持单条与混长拼批输出完全一致。
- **数值稳定岩性重排与空正样本安全评估**：采用极值平移 LogSumExp/Softmax 避免极端 Logits 溢出；批评估对无正样本和无命中查询显式返回约定状态码，避免除零崩溃。
- **谱系账本与原子 JSON 快照**：每次世代发布、检索重排与勘误回滚均写入 SQLite 谱系表并同步通过临时文件 `fsync + os.replace` 落盘原子快照，支持 SHA-256 完整性核验。

## 目录结构

```text
configs/
  stratigraphy_rules.json          # 孔深范围、最小厚度、容重边界与分段大小配置
  rerank_profile.json              # 岩性/矿物权重、Softmax 温度与切词开关
sample_data/
  zk204_core_baseline.tsv          # 基线钻孔编目批次 B-2026-01
  zk204_delta_batch.tsv            # 增量钻孔编目批次 B-2026-02
  zk_dirty_errata_samples.tsv      # 含全角/千分位/厘米单位及脏行隔离样例
  errata_revert_notice.json        # 勘误撤回通知单样例（M4）
  zk204_errata_incremental.tsv     # 勘误入口同批增量台账 B-2026-03（M8）
  errata_entry_submission.json    # 勘误入口联合提交单，引用增量 TSV（M8）
  supplemental_materials.json      # 同号补测件/复检来件样例（M8，JSON 列表）
  supplemental_materials.tsv       # 同号补测件 TSV 台账样例（M8）
  errata_adjudication_rerecord.json # 依据补测材料裁定复录请求（M8）
src/core_sample_index/
  borehole_record_clean/           # M1 编目记录清洗与字符 Offset 对齐
  lithology_manifest/              # M2 SQLite WAL 清单库与乐观锁控制
  incremental_postings/            # M3 倒排增量分段、缓存失效与世代快照
  errata_revert_ctl/               # M4 勘误撤回、世代回滚与单号幂等
  depth_interval_search/           # M5 半开孔深区间检索与批不变打分
  mineral_rerank_eval/             # M6 数值稳定重排与多指标安全评估
  archive_lineage_log/             # M7 谱系账本与原子 JSON 快照
  errata_entry/                     # M8 勘误入口：联合提交/补测追溯/复录裁定/原号绑定
  errata_entry_ctl/                # M8 兼容门面（_ctl 命名）
  errata_rerecord_ctl/             # M8 兼容门面（复录裁定命名）
  supplementary_retest/             # M8 兼容门面（同号补测复检命名）
  core_repository.py               # SQLite WAL 连接管理与原子 JSON 落盘
  catalog_orchestrator.py          # 全链路业务编排层
  http_service.py                  # 纯标准库 ThreadingHTTPServer 诊断 API
  console_app.py                   # 纯标准库 argparse 命令行入口
docs/
  DEPTH.md                         # 功能模块矩阵与深度陷阱登记表（TRAP-06~58）
  SPEC.md                          # 数据契约、状态机与接口规范
tests/                             # 覆盖 8 个子包与端到端的 68 条测试
```

## 快速运行

### 1. 运行单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 2. 命令行端到端演示（正常批次 + 脏数据隔离 + 勘误回滚）

```bash
PYTHONPATH=src python3 -m core_sample_index demo --data-dir sample_data
```

### 3. 命令行分步操作

```bash
# 导入基线与增量台账
PYTHONPATH=src python3 -m core_sample_index ingest --input sample_data/zk204_core_baseline.tsv --note baseline
PYTHONPATH=src python3 -m core_sample_index ingest --input sample_data/zk204_delta_batch.tsv --note delta

# 导入含全角数字、厘米单位与脏行的测试台账
PYTHONPATH=src python3 -m core_sample_index ingest --input sample_data/zk_dirty_errata_samples.tsv --note dirty_check

# 半开孔深区间与岩性检索
PYTHONPATH=src python3 -m core_sample_index search --query "黄铜矿 斑铜矿 石英脉" --borehole ZK-204 --top 120 --bottom 590

# 执行勘误撤回并回滚至基线安全世代
PYTHONPATH=src python3 -m core_sample_index revert --notice sample_data/errata_revert_notice.json

# 核验谱系账本与磁盘快照完整性
PYTHONPATH=src python3 -m core_sample_index lineage --limit 10
```

### 4. 勘误入口闭环：联合提交 → 超时重试 → 同号补测 → 原号追溯 → 裁定复录

```bash
# 基线 + 增量先行（生成世代 1、2）
PYTHONPATH=src python3 -m core_sample_index ingest --input sample_data/zk204_core_baseline.tsv --note baseline
PYTHONPATH=src python3 -m core_sample_index ingest --input sample_data/zk204_delta_batch.tsv --note delta

# 勘误入口联合提交：ERR-2026-0418 撤回 CORE-ZK204-006，并同批入库 B-2026-03 增量（一个新世代）
PYTHONPATH=src python3 -m core_sample_index errata-submit --notice sample_data/errata_entry_submission.json
# 模拟超时重试：同一勘误单返回首次结果，不新增撤回记录/世代
PYTHONPATH=src python3 -m core_sample_index errata-submit --notice sample_data/errata_entry_submission.json

# 同号补测件到库（JSON 或 TSV），新证据进入孔深检索并沿原号可追
PYTHONPATH=src python3 -m core_sample_index supplement --input sample_data/supplemental_materials.json
PYTHONPATH=src python3 -m core_sample_index trace --original-sample-id CORE-ZK204-006

# 依据补测材料裁定复录：原号 CORE-ZK204-006 绑定到 CORE-ZK204-006-R1
PYTHONPATH=src python3 -m core_sample_index adjudicate --request sample_data/errata_adjudication_rerecord.json

# 孔深检索：旧样不可见，复录记录与补测证据以不同 record_role 呈现
PYTHONPATH=src python3 -m core_sample_index search --query "黄铜矿 斑铜矿 石英脉" --borehole ZK-204 --top 460 --bottom 600

# 一键演示上述全流程（独立临时库即可）
PYTHONPATH=src python3 -m core_sample_index --db /tmp/errata_flow.sqlite3 errata-flow --data-dir sample_data
```

HTTP 等价接口：`POST /api/errata/submit`、`POST /api/errata/supplements`、`POST /api/errata/adjudicate`、`GET /api/errata/cases`、`GET /api/errata/trace?original_sample_id=CORE-ZK204-006`（详见 `docs/SPEC.md`）。

### 5. 启动 HTTP 诊断服务与容器部署

```bash
# 本地直接启动（容器内默认 8000，compose.yaml 映射宿主机 18325:8000）
PYTHONPATH=src python3 -m core_sample_index serve --bind 127.0.0.1 --port 8000

# 使用 Docker Compose 部署（映射 18325:8000）
docker compose up --build -d
curl http://127.0.0.1:18325/healthz
curl http://127.0.0.1:18325/routes
```
