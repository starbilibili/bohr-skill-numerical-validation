<!-- ILLUSTRATIVE_EXAMPLE_ONLY: Synthetic report excerpt, not an official test case output. -->
# repro_report.md 精选摘录（合成演练 grid-demo）

## 1. 范围和来源
provenance_class = synthetic_package_trial；is_original_author_code = false。
缺件 D01（original repository）、D02（original physical experiment data）已登记，结论仅限供给样本。

## 2. 环境（节选）
| env_id | name | declared | actual | status |
|---|---|---|---|---|
| E03 | numpy | 1.10.0 | not_installed | missing_dependency |

## 3. 三源参数（节选）
| param_id | name | paper_value | code_default_value | actual_run_value | conflict_status |
|---|---|---|---|---|---|
| P01 | h | 0.125 | 0.125 | 0.125 | aligned |
| P02 | h | 0.125 | 0.25 | 0.25 | paper_vs_code_conflict_tested |

## 4. 执行与重跑（节选）
M1_42 与 M2_42 均实际执行；replay_cmd、stdout/stderr 哈希与只读输入快照见 tool_trace.json。
~~~mermaid
flowchart LR
  P0["P01"] --> M0["M1"] --> V0["reproducible"]
  P1["P02"] --> M1["M2"] --> V1["not_reproducible"]
~~~

## 5. 事前容差与独立复算（节选）
| method_id | metric_id | baseline | measured | abs_tol | self_reported | recomputed | status |
|---|---|---|---|---|---|---|---|
| M1 | mae | 0.0 | 0.0 | 0.01 | — | 0.0 | pass |
| M2 | mae | 0.0 | 0.25 | 0.01 | 0.0 | 0.25 | fail_exceeds_tolerance |

M2 触发 self_reported_vs_recomputed_mismatch：自报 0.0，独立复算 0.25。

## 6. 差异归因（节选）
ATTR01 covers M2:mae 与 M2:mae:mismatch；primary=parameter_mismatch，secondary=implementation_detail_diff；
evidence_refs 绑定 P02 与 methods/method_b_drifted.py:15（前向差分实现行）。

## 7. 结论与不确定性
overall_verdict = partially_reproducible；缺原始仓库与物理实验数据，禁止外推至原作者实现。
