# Numerical Paper Validation · v1.0

在包根运行以下命令。公开仓库下载后进入包含 SKILL.md 的目录，保持原目录结构即可。

~~~sh
python3 -B examples/run_minimal_demo.py
python3 -B scripts/self_check.py --stdlib-only
~~~

Python 3.9+，无需安装 Python 依赖，无外链资源，脚本可离线运行。
Linux 上优先使用 Bubblewrap（bwrap）。缺少可执行的 bwrap 或命名空间探针被拒时，自动切换到 subprocess_isolated。
两种模式都先检查候选和辅助脚本的 AST，违规即阻断。降级子进程只接收声明输入的只读副本，使用独立工作目录、精简环境、超时和 RLIMIT，限制 Python 文件写入并拦截联网。系统支持时还会加载 seccomp 过滤器。
在 runs_summary.json 中查看每次执行的 sandbox_backend 和 advisory_issues。降级提示不影响正常结果。子进程缺少命名空间隔离，只运行经过审查的方法，处理不可信代码时应在外层容器限制写入和网络。
默认可利用已安装的 PDF 后端及 NumPy。标准库模式仅关闭可选解析和预置 NumPy 播种，候选自身的依赖仍需本机提供。
PDF 文本层缺失、手写公式、复杂栏序和加密均可能需要人工核对。

## 处理实际输入

按 SKILL.md 编写运行计划，执行后依据真实输出填写验证载荷和报告草稿。
每个案例使用独立、可写、可信的工作区，输入与输出分离。以下命令分阶段运行。

~~~sh
S=$PWD
I=/input
W=/app/work
O=/app/output
python3 -B "$S/scripts/repro_inventory.py" --input "$I" --case "$I/case.json" --work "$W" --output "$O"
python3 -B "$S/scripts/param_and_env_auditor.py" --work "$W" --plan "$W/run_plan.json"
python3 -B "$S/scripts/method_runner.py" --work "$W"
python3 -B "$S/scripts/diff_and_attribution.py" --work "$W" --payload "$W/verification_payload.json"
python3 -B "$S/scripts/contract_compiler.py" --work "$W" --case "$I/case.json" --output "$O" --draft-report "$W/draft.md" --append-missing-claims
python3 -B "$S/scripts/consistency_auditor.py" --work "$W" --case "$I/case.json" --output "$O"
~~~

## 核验与维护

|文件|阅读方式|
|---|---|
|result.json|按案例契约投影的结论，complete 表示审核完成|
|repro_report.md|七章报告、方法流程图和带引句坐标的主张|
|param_alignment_matrix.csv|逐项核对声明、默认、实参及冲突|
|metric_comparison.csv|核对基线、单位、误差、阈值与状态|
|tool_trace.json|回放命令、参数哈希、运行日志和产物摘要|
|final_reply_brief.md|口径、总体判断和不确定性|

保留原始输入、工作区与输出一同归档。输出内的日志路径相对工作区，回放需重建相同版本、目录和权限。
更换输入、脚本或配置后新建工作区，从头运行。机器校验覆盖结构、引句出现位置与数值一致性，语义相关性仍须人工判断。
仅验证给定范围。合成结果不能外推至原作者实现、真实实验或整个基准。缺少原始材料时登记缺件。
自检失败先查看首个异常，再查 gate_report.json、运行 stderr 和工具轨迹。禁止用替换结论的方式通过门禁。
模板与规则见 resources、schemas 和 config，配置采用 JSON 兼容的 YAML 1.2 子集。代码和自制演练材料以 MIT 许可分发。
