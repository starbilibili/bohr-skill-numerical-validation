# 可重跑的合成演练

在包根执行 `python3 -B examples/run_minimal_demo.py`。默认写入临时目录并自动清理。
加 `--stdlib-only` 可检查无第三方 Python 依赖的执行路径。加 `--dest /tmp/grid-rehearsal` 可保留结果，目标必须是新目录。
先读 minimal_case/task.md，再核对 minimal_case_replay.json 的计划与载荷。示例输出仅供阅读，运行器不读取它。

这是自制的平方函数求导演练，非正式案例，未运行任何原作者仓库。
中心差分对二次函数准确，前向差分误差恰为步长。第二个脚本故意打印错误标量，用于验证独立复算。
依赖清单用于演示差异，不要安装。工作流以脚本产出的预测和独立网格真值为准。
