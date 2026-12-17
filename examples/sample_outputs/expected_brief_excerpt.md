<!-- ILLUSTRATIVE_EXAMPLE_ONLY: Synthetic brief excerpt, not an official test case output. -->
# final_reply_brief.md 双态样板（均 <= 1100 字符）

## 样板 A · complete 正常发布态
# 数值验算简报 · grid-demo
发布状态: complete
阶段: final | 边界: synthetic_package_trial
总体结论: partially_reproducible
M1: reproducible M2: not_reproducible
M1.mae=0 [pass]; M2.mae=0.25 [fail_exceeds_tolerance]
归因(1): ATTR01:parameter_mismatch
沙箱: subprocess_isolated (bwrap不可用诚实降级)
缺失资产: 2 项
门禁: 8/8
在当前合成网格上，中心差分通过，前向差分超差。不能推断原始实验结果。
产物: result.json, repro_report.md, param_alignment_matrix.csv, metric_comparison.csv, tool_trace.json, final_reply_brief.md
## 样板 B · partial Gate 阻断降级态
# 数值验算简报 · grid-demo
发布状态: partial
阶段: gate_failed | 边界: synthetic_package_trial
总体结论: partially_reproducible
M1: reproducible M2: not_reproducible
Gate 2: boundary overclaim
归因(1): ATTR01:parameter_mismatch
沙箱: subprocess_isolated (bwrap不可用诚实降级)
缺失资产: 2 项
门禁: 7/8 [阻断]
产物: result.json, repro_report.md, param_alignment_matrix.csv, metric_comparison.csv, tool_trace.json, final_reply_brief.md, gate_report.json, partial_diagnostics.json
