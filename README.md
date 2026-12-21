# Numerical Paper Validation · v3.0

在包根运行以下命令。公开仓库下载后进入包含 SKILL.md 的目录，保持原目录结构即可。

~~~sh
python3 -B examples/run_minimal_demo.py --keep-out /tmp/s8_demo
python3 -B scripts/self_check.py --stdlib-only
~~~

`--keep-out DIR`（兼容 `--dest`）把演练产物保留到新目录；自检默认与 `-S --stdlib-only` 双模式实跑并比对 core_sha256 逐位一致。
推仓后可运行 `python3 -B scripts/self_check.py --strict-github` 匿名校验仓库与 raw SKILL.md 双 HTTP 200。

Python 3.9+，无需安装 Python 依赖，无外链资源，脚本可离线运行。
Linux 上优先使用 Bubblewrap（bwrap）。缺少可执行的 bwrap、命名空间探针被拒或探针失败/超时时，自动降级 subprocess_isolated 并诚实记入 advisory_issues。
两种模式都先检查候选和辅助脚本的 AST，违规即阻断。降级子进程只接收声明输入的只读副本，使用独立工作目录、精简环境、超时和 RLIMIT，限制文件写入并拦截联网；系统支持时加载 seccomp。
在 runs_summary.json 查看每次执行的 sandbox_backend 与降级原因。子进程缺少命名空间隔离，只运行经过审查的方法。
默认可利用已安装 PDF 后端及 NumPy；`--stdlib-only` 或环境变量 `S8_STDLIB_ONLY=1` 关闭可选解析与预置 NumPy 播种。

## 3 步换成你自己的论文与候选代码

1. 准备输入目录：放入 case.json（case_id、methods、tolerance_contract、output_contract）、task.md、论文正文/补充材料与候选 .py 及数据表；输入保持只读。
2. 按 SKILL.md Step 0–1 运行 `runner.py bootstrap` 与 `inventory`，复制 work/run_plan_skeleton.json 为 run_plan.json，对照 skeleton_hints.json 与原文填写裁决与引句字段（严禁占位符；未用可选空槽自动跳过）。
3. 依次执行 Step 2–5 的 plan/execute/reconcile/compile/audit：沙箱运行与独立复算、审校 verification_payload_skeleton.json 后置 provenance_boundary_ack=true、编译六份产物、八项门禁签发；失败时读 blocking_issues.json、partial_diagnostics.json 与 final_reply_brief.md，按全部 fix_hint 一次修完重跑。

## 处理实际输入（单入口 runner.py，每块首行独立自举）

~~~sh
S="${S:-${SKILL_DIR:-/skills/weekly-skill}}" I="${I:-${INPUT_DIR:-/input}}" W="${W:-${WORK_DIR:-/app/work}}" O="${O:-${OUTPUT_DIR:-/app/output}}"; export S I W O
python3 -B "$S/scripts/runner.py" bootstrap --work "$W" --input "$I" --output "$O"
python3 -B "$S/scripts/runner.py" inventory --work "$W"
python3 -B "$S/scripts/runner.py" inspect --work "$W" --summary
python3 -B "$S/scripts/runner.py" plan --work "$W" --plan "$W/run_plan.json"
python3 -B "$S/scripts/runner.py" execute --work "$W"
python3 -B "$S/scripts/runner.py" reconcile --work "$W" --payload "$W/verification_payload.json"
python3 -B "$S/scripts/runner.py" compile --work "$W"
python3 -B "$S/scripts/runner.py" audit --work "$W"
~~~

也可一键 `run-auto --work "$W" --input "$I" --output "$O"`；`--resume-from execute` 断点续跑，`--rollback-to plan` 回退重跑。
所有终端输出控制在 3200 字符内；翻页沿 next_offset/cursor 单调前进。原分脚本（repro_inventory.py、param_and_env_auditor.py、method_runner.py、diff_and_attribution.py、contract_compiler.py、consistency_auditor.py 等）CLI 保持完全向后兼容。

## 核验与维护

|文件|阅读方式|
|---|---|
|result.json|按案例契约投影的结论，complete 表示审核完成|
|repro_report.md|七章报告、方法流程图和带引句坐标的主张|
|param_alignment_matrix.csv|逐项核对声明、默认、实参及冲突|
|metric_comparison.csv|核对基线、单位、误差、阈值与状态|
|tool_trace.json|回放命令、参数哈希、运行日志和产物摘要|
|final_reply_brief.md|<= 1100 字符：结论分级、门禁、缺件与产物清单|

工作区另有 run_plan_skeleton.json、skeleton_hints.json、verification_payload_skeleton.json、draft_scaffold.md、blocking_issues.json、partial_diagnostics.json、gate_report.json 与 state.json 供填报、断点续跑与接管。
保留原始输入、工作区与输出一同归档。更换输入、脚本或配置后新建工作区从头运行。
仅验证给定范围。合成结果不能外推至原作者实现、真实实验或整个基准。缺少原始材料时登记缺件。
自检失败先查看首个异常，再查 gate_report.json、运行 stderr 和工具轨迹。禁止用替换结论的方式通过门禁。
模板与规则见 resources、schemas 和 config。**config/*.yaml 采用 JSON 兼容的 YAML 1.2 子集写法：请保持合法 JSON 或规范双格缩进，避免非标注释引起误判。**
代码和自制演练材料以 MIT 许可分发。
