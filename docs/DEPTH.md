# 地质岩芯样品编目索引深度架构与陷阱登记（DEPTH）

- **所属方向**：`AI/ML - 搜索与推荐`
- **核心任务**：钻孔岩芯岩性样品增量编目批次与勘误撤回世代 → 按半开孔深层位与可回滚索引世代输出的岩芯检索清单
- **依赖约束**：纯 Python 3.11 标准库零第三方依赖，跨模块仅经各子包公开门面（`__init__.py`）衔接，模块依赖保持严格无环 DAG。

## 功能模块

| 模块编号 | 模块名称 | 职责与核心不变量 | 核心文件 | 独立测试 |
|---|---|---|---|---|
| M1 | 编目清洗与字符对齐 (`borehole_record_clean`) | 全角数字/千分位/单位后缀归一化、含 Emoji 与组合字符的原文 `[start, end)` Offset 精确对齐、脏行隔离 | `src/core_sample_index/borehole_record_clean/__init__.py`, `src/core_sample_index/borehole_record_clean/contracts.py`, `src/core_sample_index/borehole_record_clean/service.py` | `tests/test_borehole_record_clean.py` |
| M2 | 岩芯清单持久化 (`lithology_manifest`) | SQLite WAL 持久化、基于 `row_version` 的乐观锁版本控制、防无锁与陈旧提交覆盖、样品状态转换 | `src/core_sample_index/lithology_manifest/__init__.py`, `src/core_sample_index/lithology_manifest/contracts.py`, `src/core_sample_index/lithology_manifest/service.py` | `tests/test_lithology_manifest.py` |
| M3 | 增量倒排分段 (`incremental_postings`) | 不可变倒排分段构建、Tombstone 过滤、阶段计算图三色 DFS 无环检测、`epoch_id + config_digest` 缓存自动失效 | `src/core_sample_index/incremental_postings/__init__.py`, `src/core_sample_index/incremental_postings/contracts.py`, `src/core_sample_index/incremental_postings/service.py` | `tests/test_incremental_postings.py` |
| M4 | 勘误撤回回滚 (`errata_revert_ctl`) | 错编岩芯撤回标记、安全目标世代恢复、强制签发严格单调递增新世代并主动清空内存缓存 | `src/core_sample_index/errata_revert_ctl/__init__.py`, `src/core_sample_index/errata_revert_ctl/contracts.py`, `src/core_sample_index/errata_revert_ctl/service.py` | `tests/test_errata_revert_ctl.py` |
| M5 | 孔深区间检索 (`depth_interval_search`) | 半开孔深区间 `[top_m, bottom_m)` 交集与覆盖守恒、掩码隔离批不变 BM25 召回、空命中与空世代安全返回 | `src/core_sample_index/depth_interval_search/__init__.py`, `src/core_sample_index/depth_interval_search/contracts.py`, `src/core_sample_index/depth_interval_search/service.py` | `tests/test_depth_interval_search.py` |
| M6 | 矿物重排与评估 (`mineral_rerank_eval`) | 极值平移 LogSumExp/Softmax 数值稳定重排、掩码隔离批不变归一化、空正样本与无命中多指标安全评估 | `src/core_sample_index/mineral_rerank_eval/__init__.py`, `src/core_sample_index/mineral_rerank_eval/contracts.py`, `src/core_sample_index/mineral_rerank_eval/service.py` | `tests/test_mineral_rerank_eval.py` |
| M7 | 谱系审计快照 (`archive_lineage_log`) | 绑定生效世代与配置摘要的谱系账本落库、`fsync + os.replace` 原子 JSON 快照写入与 SHA-256 篡改校验 | `src/core_sample_index/archive_lineage_log/__init__.py`, `src/core_sample_index/archive_lineage_log/contracts.py`, `src/core_sample_index/archive_lineage_log/service.py` | `tests/test_archive_lineage_log.py` |
| M8 | 勘误入口与同号补测复录 (`errata_entry`) | 增量入库与勘误单联合提交、`errata_id` 超时重试幂等返回首次结果、世代冻结快照支撑 as-of 回查、同号补测件沿原号追溯、依据补测材料裁定复录并绑定原号→复录记录、检索标签区分旧样/新证据 | `src/core_sample_index/errata_entry/__init__.py`, `src/core_sample_index/errata_entry/contracts.py`, `src/core_sample_index/errata_entry/service.py`（兼容门面 `errata_entry_ctl/`、`errata_rerecord_ctl/`、`supplementary_retest/`） | `tests/test_errata_entry_rerecord.py` |

## 模块依赖 DAG

- `M1 borehole_record_clean` → 无业务子包依赖
- `M2 lithology_manifest` → `M1`
- `M3 incremental_postings` → `M1`, `M2`
- `M4 errata_revert_ctl` → `M2`, `M3`
- `M5 depth_interval_search` → `M1`, `M3`
- `M6 mineral_rerank_eval` → `M5`
- `M7 archive_lineage_log` → `M4`, `M6`
- `M8 errata_entry` → `M1`, `M2`, `M3`, `M4`, `M7`（经编排层组合 M5 检索标签）

## 深度陷阱登记

| 陷阱编号 | 业务场景与失效风险 | 根因与防护策略 | 处理位置 | 验证测试 |
|---|---|---|---|---|
| TRAP-06 | 岩芯孔深、容重、采取率混入全角数字、千分位逗号与 `m/米/cm` 单位后缀，直接 `float()` 崩溃或截断 | 先做全角映射与正则拆解，按单位换算系数折算为标准单位，非法值或超界返回明确诊断原因并隔离脏行 | `src/core_sample_index/borehole_record_clean/service.py:70` | `tests/test_borehole_record_clean.py::TestBoreholeRecordClean::test_trap06_fullwidth_thousand_and_unit_normalization`, `tests/test_borehole_record_clean.py::TestBoreholeRecordClean::test_trap06_invalid_numeric_returns_reason_without_crash` |
| TRAP-23 | 钻孔相邻孔深段如 `[0.0, 45.5)` 与 `[45.5, 120.0)` 在分界点被两侧重复计入，导致孔深覆盖与样品归属重算 | 全链路统一采用左闭右开半开区间 `[top_m, bottom_m)`，提供重叠计算、测深点归属判定与分桶米数守恒校验 | `src/core_sample_index/depth_interval_search/service.py:23` | `tests/test_depth_interval_search.py::TestDepthIntervalSearch::test_trap23_half_open_boundary_adjacent_no_double_count`, `tests/test_depth_interval_search.py::TestDepthIntervalSearch::test_trap23_partition_depth_coverage_conserves_total_meters` |
| TRAP-26 | 多名编目工程师并发修订同一钻孔岩芯，后到达的陈旧提交无条件覆盖最新复核结果 | SQLite 记录内置 `row_version` 乐观锁，更新已有样品必须匹配 `expected_version`，缺锁或版本过期直接拒绝并返回冲突明细 | `src/core_sample_index/lithology_manifest/service.py:40` | `tests/test_lithology_manifest.py::TestLithologyManifest::test_trap26_optimistic_lock_rejects_stale_version_update`, `tests/test_lithology_manifest.py::TestLithologyManifest::test_trap26_missing_expected_version_blocks_blind_overwrite` |
| TRAP-31 | 岩性匹配放大后的极端 Logits（如 `±500`）直接 `math.exp()` 发生指数上溢/下溢，产生 `Inf`/`NaN` 或 `0/0` | `stable_logsumexp` 与 `stable_softmax` 先减去有效掩码内局部最大值 `peak` 再重缩放，保证无溢出且与高精度 `Decimal` 误差 `<1e-6` | `src/core_sample_index/mineral_rerank_eval/service.py:22` | `tests/test_mineral_rerank_eval.py::TestMineralRerankEval::test_trap31_extreme_logits_plus_minus_500_no_overflow_or_nan`, `tests/test_mineral_rerank_eval.py::TestMineralRerankEval::test_trap31_stable_logsumexp_matches_high_precision_decimal` |
| TRAP-43 | 无命中查询、空索引世代或空正样本标注桶导致 `NDCG`/`mAP`/`F1` 除零崩溃或在全负样本下混出虚假高分 | 检索层显式返回 `EMPTY_RESULT` 与原因码；评估层对空正样本标记 `NO_POSITIVE_LABELS` / `ALL_EMPTY_POSITIVES`，同步输出 PR-AUC 与宏微平均 | `src/core_sample_index/mineral_rerank_eval/service.py:241` | `tests/test_mineral_rerank_eval.py::TestMineralRerankEval::test_trap43_empty_positive_and_zero_hit_evaluation_no_zero_division`, `tests/test_depth_interval_search.py::TestDepthIntervalSearch::test_trap43_empty_result_and_empty_index_safe_return` |
| TRAP-45 | 地质编录含全角字母、化学式下标、组合附加符与 Emoji 时，NFKC 规范化后词元切片回原文偏移错位 | 词元切分逐字符追踪原始字符串索引，保留 `surface_form == raw_text[offset_begin:offset_end]` 精确跨度映射 | `src/core_sample_index/borehole_record_clean/service.py:118` | `tests/test_borehole_record_clean.py::TestBoreholeRecordClean::test_trap45_mixed_cjk_emoji_combining_offset_alignment` |
| TRAP-53 | 长短查询或变长候选动态 Padding 拼批时，补零位泄漏或跨查询统计导致 `batch=8` 与 `batch=1` 输出漂移 | 检索与重排批推理均显式构造 `valid_mask` 并严格锁定单条样本统计量，杜绝跨样本污染，单批误差 `<1e-6` | `src/core_sample_index/depth_interval_search/service.py:322` | `tests/test_depth_interval_search.py::TestDepthIntervalSearch::test_trap53_batch_invariance_single_vs_mixed_length_batch_eight`, `tests/test_mineral_rerank_eval.py::TestMineralRerankEval::test_trap53_rerank_batch_invariance_matches_single_queries` |
| TRAP-54 | 修改切词开关、权重配置或发生勘误回滚后静默复用旧倒排缓存，或阶段构建依赖图引入环导致死循环 | 构建前执行三色 DFS 环检测 `check_pipeline_acyclic`，缓存键绑定 `epoch_id + config_digest`，配置变动与回滚均主动淘汰旧缓存 | `src/core_sample_index/incremental_postings/service.py:26` | `tests/test_incremental_postings.py::TestIncrementalPostings::test_trap54_config_digest_change_invalidates_stale_cache`, `tests/test_incremental_postings.py::TestIncrementalPostings::test_trap54_dag_cycle_detection_rejects_cyclic_graph` |
| TRAP-56 | 勘误单提交后客户端超时重试，重复执行导致同一 `errata_id` 产生第二条撤回记录与第二个世代，世代链与计数失真 | `errata_revert_idempotency`/`errata_cases` 以 `errata_id` 为主键保存规范化请求摘要与首次回执；重试摘要一致即原样返回首次结果，冲突摘要显式报错；编排层重试不再追加 REVERT 谱系事件 | `src/core_sample_index/errata_revert_ctl/service.py:44` | `tests/test_errata_entry_rerecord.py::TestErrataEntryRerecord::test_same_errata_retry_returns_first_result_without_new_records`, `tests/test_errata_entry_rerecord.py::TestErrataEntryRerecord::test_orchestrator_revert_retry_is_idempotent_and_keeps_single_revert_lineage` |
| TRAP-57 | 样品记录被后续乐观锁改写后，回查/回退旧世代时岩性与孔深读到当前值，审计与复录依据无法核对 | 每次世代发布在同一事务冻结 `sample_epoch_snapshots` 全字段；`acquire_index(epoch_id=...)` 优先物化快照；勘误回退按目标快照 `restore_sample_records` 还原字段 | `src/core_sample_index/incremental_postings/service.py:95` | `tests/test_errata_entry_rerecord.py::TestErrataEntryRerecord::test_historical_epochs_render_as_of_records_and_rollback_restores_values` |
| TRAP-58 | 同号补测件与被撤旧样共用业务原号，检索若只看样品号会把新证据误当旧样或反之；复录后原号去向无绑定 | 补测件独立 `material_id` + `catalog_sample_id` 入检索并打 `supplementary_evidence` 标签；复录生成新记录号并写 `sample_number_bindings(current)`；检索结果附加 `record_role/original_sample_id/lineage`，追溯链沿原号聚合 | `src/core_sample_index/errata_entry/service.py:150` | `tests/test_errata_entry_rerecord.py::TestErrataEntryRerecord::test_full_arc_supplement_trace_adjudicate_rerecord_binding_and_search_tags` |
