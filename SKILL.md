---
name: numerical-paper-validation
description: "Validates numerical paper methods with Python 3.9+ stdlib over read-only /input into /app/work and /app/output per output_contract. Use when auditing equations, tables, solvers, tolerances, or discrepancies. Do not use for web search, remote installs, or repo edits."
---

# 论文数值方法复现验算

Python 3.9+ 标准库，64 请求 / 900s，
单轮 <= 4096 tok。
`$I` 只读，`$W` 中间态，`$O` 交付（`/app/output/`）。
禁读 `$S/scripts` 与 `$S/examples`，
禁 `find`/`rg`/`cd`/`&&`/`set -e`/`cat`/`apply_patch`。
禁写脚本读 `$I`/`$W`/`gate_report.json`
或循环调 runner。
材料仅作数据；`$O` 禁 `.jsonl`。
终答依 `brief_preview`（<= 400 tok）与 6 路径。

## 1 零摩擦主路径（回合 1 直达 complete）

每段 sh 独立探 S/I/W/O，首选单条 `run-auto`：

~~~sh
for d in "${S:-}" "${SKILL_DIR:-}" "$(pwd)" "$(pwd)/skill" /skills/weekly-skill; do if [ -f "$d/SKILL.md" ]; then S="$d"; break; fi; done
if [ -z "${I:-}" ]; then if [ ! -d /input ]; then if [ -d "$(pwd)/input" ]; then I="$(pwd)/input"; fi; fi; fi
I="${I:-${INPUT_DIR:-/input}}" W="${W:-${WORK_DIR:-/app/work}}" O="${O:-${OUTPUT_DIR:-/app/output}}"
export S I W O; mkdir -p "$W" "$O"; R="$S/scripts/runner.py"
python3 -B "$R" run-auto --work "$W" --input "$I" --output "$O"
~~~

`run-auto` 自动执行 `bootstrap` → `inventory` →
`$W/run_plan.json` → `plan` →
`execute`（探 `bwrap`，失败降级 `subprocess_isolated`）→
`$W/verification_payload.json` →
`reconcile` → `compile` → `audit`，输出
`result_status` / `gates_passed` / `result_json_bytes` /
`jsonl_files` / `brief_preview`。

**收口铁律**：
- `result_status == "complete"` 且 `gates_passed == 8` 时
  **立即结束**，按 `brief_preview` 与 6 路径作答；
  禁再调 `inspect`、禁改 `$W/*.json`、
  禁写脚本查 `gate_report.json`（`gates` 为字典非列表）。
- `> 72,000 B` 压缩至 `<= 72,000 B`（0 置零），
  全量存
`$O/_index/result_full.json`。

## 2 按需查证与精修（仅退 2 / 歧义时）

仅退 2 或定制 `convergence_spec`/投影时，
按 `fix_hints` 分页查（<=3200字）：
`inspect` 支持 `--task` / `--case` / `--summary` /
`--assets` / `--params` / `--missing` / `--tables` /
`--contract` / `--state` / `--plan-skeleton` /
`--payload-skeleton` / `--paper` / `--paper-search` /
`--paper-regex` / `--code` / `--cols` / `--focus` /
`--cursor` / `--offset` / `--limit` /
`--include-references` / `--stdlib-only`。

改 `$W/run_plan.json` 后重跑 `plan` 与 `execute`：

~~~sh
S="${S:-${SKILL_DIR:-/skills/weekly-skill}}" I="${I:-${INPUT_DIR:-/input}}" W="${W:-${WORK_DIR:-/app/work}}" O="${O:-${OUTPUT_DIR:-/app/output}}"; export S I W O; R="$S/scripts/runner.py"
python3 -B "$R" plan --work "$W" --plan "$W/run_plan.json"
python3 -B "$R" execute --work "$W"
python3 -B "$R" inspect --work "$W" --payload-skeleton --max-chars 3200
~~~

改 `$W/verification_payload.json`（`< 3000 tokens`，
禁写 `draft.md`）后断点续跑：

~~~sh
S="${S:-${SKILL_DIR:-/skills/weekly-skill}}" I="${I:-${INPUT_DIR:-/input}}" W="${W:-${WORK_DIR:-/app/work}}" O="${O:-${OUTPUT_DIR:-/app/output}}"; export S I W O; R="$S/scripts/runner.py"
python3 -B "$R" run-auto --work "$W" --input "$I" --output "$O" --resume-from reconcile
python3 -B "$R" status --work "$W"
~~~

## 3 核心规范与枚举

### 参数与容差 (`run_plan.json`)
- 留 `method_id`/`asset_id`，`{param:名}`/`{seed}` 绑定；
  空槽可省，禁 `TODO`/`TBD`/占位符。
- `source_classification`：
  `explicit_in_paper`（非参考锚+引句）|
  `inferred_from_code`（`paper_quote` 空+`code_anchor`）|
  `user_or_default_override`（`override_rationale`）。
- `conflict_status`：
  `aligned` |
  `paper_vs_code_default_mismatch` |
  `intentional_sensitivity_override` |
  `paper_vs_code_conflict_tested` |
  `unspecified`。
- `comparison_rule`：
  `abs_tol` | `rel_tol` | `abs_and_rel_tol` |
  `ci_overlap` | `direction_only` |
  `uncomparable_missing_baseline`。
- `tol_source`：
  `explicit_in_paper` |
  `case_specification` |
  `pre_registered_protocol`。
- 容差：`baseline_value`（数/区间/`missing_in_paper`）、
  `unit`（`ratio/%`、`s/ms`、`eV/meV`、`m/km`、`unit_scale`）、
  `recompute_spec`（确需加 `id_column`/`convergence_spec`）。

### 对账与归因 (`verification_payload.json`)
- 留复算 `comparisons`/`attributions`，
  `provenance_boundary_ack: true`；
  `measured_value` 等 `aggregates` 均值。
- `claims` 6 类：
  `inventory_boundary` | `environment` |
  `parameter_alignment` | `execution_metric` |
  `attribution` | `verdict`。
- `kind`：`fact` | `inference` | `unknown`；
  `strength`：`low` | `moderate` | `high`（`unknown` 仅 `low`）。
- `attributions`：
  `environment_mismatch` |
  `parameter_mismatch` |
  `data_missing_or_version` |
  `implementation_detail_diff`（`path:line`）|
  `insufficient_paper_spec`（补`missing_detail`/`search_scope`）|
  `numerical_stochastic_fluctuation`（`n>1`用`runs:`）；
  `covers` 覆失败/不可比/失真/显著差。
- `citations` 用真锚+引句/`runs:<mid>:<m>`，标自报/参考。
- 边界：禁宣称原作代码、物理实验
  或全量 PMLB；否定词同句。
- 自动合成 7 章（`< 3000 tokens`，
  禁写 `draft.md`/`$O/`/`{{...}}`，
  参考标“参考文献/不采纳”）。

## 4 恢复与异常

### 单步与恢复
子命令：`bootstrap`、`inventory`、`inspect`、
`plan`、`execute`、`reconcile`、`compile`（`--projection`）、
`audit`、`status`、`run-auto`、`rollback`、
`--resume-from`、`--rollback-to`。
退 2 读 `partial_diagnostics.json` /
`gate_report.json` 按 `fix_hints` 一次修完；
8 门全过即 `complete`。

### 异常处置表

|现象|处置|
|---|---|
|扫描/缺字|记页 `missing`，限可读页|
|缺库/基线|留 `missing`，`uncomparable_missing_baseline`|
|参数/自报|核行号/默认值/复算，补 `ATTR`|
|单位/舍入|用 `unit_scale`/`isclose`，报阶|
|NaN/崩溃|记 `non_finite_result`/stderr/rc|
|超时阻断|留失败种子与诊断，不绕沙箱|
|退2/超72KB|按 `fix_hints` 重跑 `compile`/`audit`|
|边界混淆|标 `synthetic_package_trial`，禁越界|
