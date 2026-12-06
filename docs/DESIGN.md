# 系统设计文档 · 医用缝合线多路召回与灭菌效期禁售联动（`surgical_suture_recall`）

## 1. 系统定位与架构概览

- 领域：AI/ML - 搜索与推荐
- 核心机制：融合 USP 规格词法归一、分字段 BM25+ 稀疏召回、12 维组织张力半衰期致密向量召回、IPS/SNIPS 曝光位置纠偏与 Z-Score/RRF 融合，联动环氧乙烷（EtO）灭菌半开区间效期闸门与 SQLite WAL 乐观锁策略传播。
- 使用者与场景：医院耗材科与消毒供应中心（CSSD）在临床科室申领缝合线时，实时生成位置纠偏后的可采缝线清单与召回批号/失活禁售清单。
- **业务对象与输出**：对象：医院耗材科可吸收缝线规格检索与环氧乙烷灭菌效期台账；结果：位置纠偏多路可采缝线单与召回批号/失活禁售单
- **运行与存储基线**：零第三方运行时依赖；持久化采用本地 SQLite WAL 事务与原子 JSON 快照写入，支持只读目录挂载下自动回退临时运行目录。

## 2. 子系统职责与模块边界

各功能子系统采用物理子包隔离，仅通过公开契约（`contracts.py` / `service.py` / `__init__.py`）交互，模块依赖保持严格有向无环图（DAG）。

| 子系统 | 核心职责 | 调用入口 | 关键源码 | 对应测试 |
| --- | --- | --- | --- | --- |
| 缝线规格词法归一 | 解析 USP 线径、中英聚合物别名、针型针长及张力天数 | `POST /api/v1/suture/lex` | `src/surgical_suture_recall/suture_spec_lexer/usp_tokenizer.py` `src/surgical_suture_recall/suture_spec_lexer/contracts.py` `src/surgical_suture_recall/suture_spec_lexer/service.py` | `tests/test_suture_spec_lexer.py` |
| 针型规格稀疏召回 | 执行分字段 BM25+ 倒排检索并验证策略哈希缓存 | `POST /api/v1/suture/recall/bm25` | `src/surgical_suture_recall/needle_bm25_recall/sparse_matcher.py` `src/surgical_suture_recall/needle_bm25_recall/contracts.py` `src/surgical_suture_recall/needle_bm25_recall/service.py` | `tests/test_needle_bm25_recall.py` |
| 组织张力向量召回 | 基于 12 维生物力学向量与指数张力衰减曲线计算致密召回 | `POST /api/v1/suture/recall/tissue` | `src/surgical_suture_recall/tissue_vector_recall/tensile_ann.py` `src/surgical_suture_recall/tissue_vector_recall/contracts.py` `src/surgical_suture_recall/tissue_vector_recall/service.py` | `tests/test_tissue_vector_recall.py` |
| EtO 灭菌禁售闸门 | 核验批号效期区间、BI 召回、EtO 残留及多规则优先级冲突 | `POST /api/v1/suture/gate/evaluate` | `src/surgical_suture_recall/eto_sterile_ban_gate/sterile_guard.py` `src/surgical_suture_recall/eto_sterile_ban_gate/contracts.py` `src/surgical_suture_recall/eto_sterile_ban_gate/service.py` | `tests/test_eto_sterile_ban_gate.py` |
| 位置纠偏融合校准 | 执行 Z-Score+RRF 融合、IPS 位置纠偏、禁售剥离与稳定概率校准 | `POST /api/v1/suture/rank/calibrate` | `src/surgical_suture_recall/suture_ips_calibrator/ips_fusion.py` `src/surgical_suture_recall/suture_ips_calibrator/contracts.py` `src/surgical_suture_recall/suture_ips_calibrator/service.py` | `tests/test_suture_ips_calibrator.py` |
| 灭菌策略版本存储 | 乐观锁提交 EtO 策略新版本并向 M4/M5/M2 广播缓存失效 | `POST /api/v1/suture/policy/publish` | `src/surgical_suture_recall/sterile_policy_store/sterile_wal.py` `src/surgical_suture_recall/sterile_policy_store/contracts.py` `src/surgical_suture_recall/sterile_policy_store/service.py` | `tests/test_sterile_policy_store.py` |
| 召回评估与审计账本 | 安全计算 NDCG/Recall@k 并落盘可采单与禁售单审计台账 | `POST /api/v1/suture/audit/evaluate` | `src/surgical_suture_recall/suture_recall_audit/recall_ledger.py` `src/surgical_suture_recall/suture_recall_audit/contracts.py` `src/surgical_suture_recall/suture_recall_audit/service.py` | `tests/test_suture_recall_audit.py` |
| 请领禁售范围裁决 | 按请领用途与药监备查进度裁决闸门扫描范围并拆分召回/规则封禁批号 | `POST /api/v1/suture/requisition` | `src/surgical_suture_recall/suture_requisition/scope_resolver.py` `src/surgical_suture_recall/suture_requisition/contracts.py` `src/surgical_suture_recall/suture_requisition/service.py` | `tests/test_suture_requisition.py` |

## 3. 边界条件与可靠性设计

下表汇总系统在数值计算、时间窗口、并发版本、数据隔离及状态同步等关键边界上的工程保护策略：

| 边界场景 | 异常风险与背景 | 工程实现方案 | 代码位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| 规则优先级冲突仲裁 | BI 召回、包装异常与科室限用规则同时命中同一批号；直觉处理易导致：按规则列表出现顺序覆盖，调换输入顺序后判决改变 | 按 `(-priority, rule_id)` 确定性裁决并保留全量候选冲突轨迹 | `src/surgical_suture_recall/eto_sterile_ban_gate/sterile_guard.py:242` | `tests/test_eto_sterile_ban_gate.py::TestEtOSterileBanGate::test_rule_priority_order_invariance` |
| 半开时间与数值区间边界 (灭菌批号恰好在 `expires_at` 边界时刻或相邻批号衔接时刻被查询) | 闭区间两端都算有效导致过期批号放行或相邻批号重复计入 | 严格使用半开区间 `[sterile_at, effective_expires_at)` 判定 | `src/surgical_suture_recall/eto_sterile_ban_gate/sterile_guard.py:34` | `tests/test_eto_sterile_ban_gate.py::TestEtOSterileBanGate::test_half_open_sterile_expiry_boundary` |
| 版本生效时间窗重叠控制 | 同批号/材质/科室作用域内两条策略生效区间存在时间交集；直觉处理易导致：静默覆盖或同时生效，无法感知区间重叠冲突 | 对 `[effective_from, effective_to)` 做区间扫描并输出 `WindowOverlapWarning` | `src/surgical_suture_recall/sterile_policy_store/sterile_wal.py:25` | `tests/test_sterile_policy_store.py::TestSterilePolicyStore::test_overlapping_effective_windows_detected_and_adjacent_allowed` |
| 并发更新乐观锁冲突拦截 (并发提交携带过期 `expected_version` 的旧策略覆盖已生效新策略) | 后提交无条件覆写主表，导致召回批号被错误解禁 | SQLite WAL 事务内校验 `expected_version` 并抛出 `STALE_POLICY_VERSION` | `src/surgical_suture_recall/sterile_policy_store/sterile_wal.py:83` | `tests/test_sterile_policy_store.py::TestSterilePolicyStore::test_stale_version_rejected_without_overwrite` |
| 极端得分数值溢出稳定性 | 融合或致密向量层输入含 `±500` 极端 Logits 差；直觉处理易导致：直接 `exp(x)` 上溢 `inf` 或下溢 `0/0` 导致 `NaN` | 先减去最大值 `max(x/tau)` 再归约 `LogSumExp`，对齐 Decimal 参考基线 | `src/surgical_suture_recall/tissue_vector_recall/tensile_ann.py:49` | `tests/test_tissue_vector_recall.py::TestTissueVectorRecall::test_extreme_logits_logsumexp_vs_decimal` |
| 空集与零正样本安全评测 (全部匹配批次被禁售或无库存规格导致 `relevant_skus` 为空集) | 计算 `NDCG/Recall` 时 `0/0` 除零崩溃或误报虚高指标 | 显式标注 `EMPTY_RELEVANT_SET` 并分别汇总有效查询与空集查询 | `src/surgical_suture_recall/suture_recall_audit/recall_ledger.py:27` | `tests/test_suture_recall_audit.py::TestSutureRecallAudit::test_empty_relevant_set_safe_ndcg_recall` |
| 多路异构分数融合与位置纠偏 | BM25 与致密向量量纲悬殊且首屏高频批号垄断目录曝光；直觉处理易导致：原始分直接相加致某路失真，目录尾部高质缝线长期被埋没 | Welford Z-Score + RRF 尺度不变融合结合 IPS/SNIPS 曝光纠偏 | `src/surgical_suture_recall/suture_ips_calibrator/ips_fusion.py:112` | `tests/test_suture_ips_calibrator.py::TestSutureIPSCalibrator::test_scale_invariance_and_ips_tail_recall` |
| 版本与参数变更缓存自动失效 | 上游 EtO 召回策略发布新版本后下游仍复用旧缓存命中结果；直觉处理易导致：静默返回旧版缓存中的已召回批号导致医疗安全隐患 | 以 `(policy_version, policy_hash)` 作缓存键并在发布时主动清空下游缓存 | `src/surgical_suture_recall/needle_bm25_recall/sparse_matcher.py:80` | `tests/test_needle_bm25_recall.py::TestNeedleBM25Recall::test_policy_hash_cache_invalidation` |
| 多策略并行请领的缓存隔离 | 主/辅策略同时用于请领，辅助策略发布后主策略已算好的推荐结果仍需复用；直觉处理易导致：任一策略发版即清空全部缓存，主策略请领被迫全量重算 | 缓存键与失效广播按 `policy_id` 分域，仅淘汰同策略族内更旧版本条目 | `src/surgical_suture_recall/needle_bm25_recall/sparse_matcher.py:88` | `tests/test_suture_requisition.py::TestSutureRequisition::test_auxiliary_publish_keeps_primary_results_reusable` |
| 并发切版旧单迟到完成 | 并发切版时旧请领单携带旧版快照迟到完成；直觉处理易导致：读路径版本不一致即整表清缓存，使新版结果失效 | 读路径非回退推进：旧版本只在自有缓存键下计算，绝不清空更新版本结果 | `src/surgical_suture_recall/eto_sterile_ban_gate/sterile_guard.py:162` | `tests/test_suture_requisition.py::TestSutureRequisition::test_stale_requisition_completion_does_not_invalidate_new_version` |
| 策略切换失败版次对账 | 切换失败（陈旧 `expected_version` 或非法区间）后必须保留上一版且台账能对账到实际生效版次；直觉处理易导致：失败尝试无痕，台账版次与实际生效版次脱节 | 拒单写入 `POLICY_SWITCH_REJECTED`（记到实际生效版次）+ `policy_version_history` 实际生效版次历史 + `GET /api/v1/suture/audit/reconcile` 对账 | `src/surgical_suture_recall/sterile_policy_store/service.py:41` | `tests/test_suture_requisition.py::TestSutureRequisition::test_failed_switch_retains_previous_version_and_ledger_reconciles` |
| 请领用途驱动的禁售范围 | 手术备线等不起全院目录逐批核对，药监备查又必须查到未被本次召回却受同版灭菌规则封禁的批号；直觉处理易导致：全场景一刀切全目录核验，备线被拖慢或备查漏批号 | 按请领用途与备查进度裁决禁售范围：备线只核召回候选、备查全目录并拆分本次召回与同版规则封禁，已核实禁售范围随逐批核对进度扩张 | `src/surgical_suture_recall/suture_requisition/scope_resolver.py:46` | `tests/test_suture_requisition.py::TestSutureRequisition::test_audit_progress_gates_certified_scope` |

## 4. 核心不变式与一致性约束

- 数值精度不变量：`LogSumExp` 与 Softmax 在 `±500` 极端输入下相对 80 位 `decimal.Decimal` 参考基线最大绝对误差 `< 1e-6`。
- 尺度不变性与禁售零泄露不变量：任意正倍数缩放 BM25 原始分后最终融合排序完全一致；所有被 EtO 闸门判禁的 SKU 绝不进入 `eligible_procurement_list`（`max_ban_leakage_rate == 0.0`）。
- 跨模块传播不变量：`sterile_policy_store` 发布新策略版本后，同步使 `eto_sterile_ban_gate`、`suture_ips_calibrator`、`needle_bm25_recall` 缓存失效并写入 `suture_recall_audit` 台账。
- 策略分域缓存不变量：缓存键与失效广播以 `(policy_id, policy_version, policy_hash)` 为域；任一策略发版只淘汰同策略族内更旧版本条目，其他策略与更新版本的缓存结果保持可复用。
- 请领禁售范围不变量：禁售范围由请领用途与药监备查进度共同决定；`SURGERY_PREP` 只核召回候选并显式标注 `full_catalog_deferred`，`REGULATOR_AUDIT` 全目录核验并将禁售单拆分为本次召回（`BI_FAILURE_RECALL`）与同版规则封禁两类，已核实禁售范围随逐批核对进度单调扩张。
- 版次对账不变量：策略切换失败不改动实际生效版本；台账中传播、请领与拒单记录的版次均可对账到 `policy_version_history` 中实际生效的版次。

## 5. 运行边界与非目标范围

- 当前版本基于本地确定性医院耗材台账与纯 CPU 标准库向量检索，不接入医院实时 HIS/SPD 外部消息总线或 GPU 向量数据库。
