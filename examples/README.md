# 可重跑的合成演练

在包根执行 `python3 -B examples/run_minimal_demo.py`。默认写入临时目录并自动清理。
加 `--stdlib-only` 检查无第三方 Python 依赖的执行路径；加 `--keep-out /tmp/grid-rehearsal`（兼容 `--dest`）保留结果，目标必须是包外新目录。
运行结束打印首屏摘要框（案例、状态、M1/M2 实测 MAE 与容差、自报失真捕获、总体判定、归因计数、8/8 门禁与输出路径），末行固定输出 `core_sha256 <64位hex>`。
先读 minimal_case/task.md，再核对 minimal_case_replay.json 的计划与载荷。示例输出仅供阅读，运行器不读取它。

sample_outputs/expected_report_excerpt.md 与 expected_brief_excerpt.md 为合成摘录（首行均标注 ILLUSTRATIVE_EXAMPLE_ONLY）：
前者展示 7 章报告精华（环境差、三源参数、Mermaid 依赖流、事前容差对照与 ATTR01 归因）；后者并置 complete 与 partial 双态简报样板（均 <= 1100 字符）。
expected_result_example.json 带 _example_notice，同样是 ILLUSTRATIVE 合成示例，不是官方测试输出。

这是自制的平方函数求导演练，非正式案例，未运行任何原作者仓库。
中心差分对二次函数准确，前向差分误差恰为步长。第二个脚本故意打印错误标量，用于验证独立复算。
依赖清单用于演示差异，不要安装。工作流以脚本产出的预测和独立网格真值为准。
