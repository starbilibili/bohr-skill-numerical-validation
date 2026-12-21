# repro_report.md 写作提纲

1. 范围和来源。记录论文、仓库版本、许可证、数据版本与缺件影响。
2. 环境。列出声明版本、实测版本与可疑冲突。
3. 三源参数。说明参数选择、引用位置与偏离理由。
4. 执行与重跑。列命令、种子、输入输出摘要和日志位置。
5. 事前容差与独立复算。展示基线、实测、自报、复算、单位和误差。
6. 差异归因。逐项列证据、备选解释和验证办法。
7. 结论与不确定性。分别给出方法与总体等级、适用范围、未解项。

部分 DeepSeek 评测路由单次输出上限为 4096 tokens，超限会报错。run_plan.json、verification_payload.json 和 draft.md 每次工具写参均须 < 3000 tokens，复杂 JSON 可用短脚本分步写入。
所有大结构、完整比对表、Mermaid 图和 7 章报告正文必须由 contract_compiler.py 确定性生成并写入 /app/output/。draft.md 只写案例特有的解释和契约要求，严禁将整篇报告贴入草稿或对话。
每项主张独立成行，保留编号、完整原句和方括号坐标，一行最多十二个锚点。
所有终端输出经 runner.py inspect --summary --max-chars 3200 受控；工作区 blocking_issues.json 与 partial_diagnostics.json 记录各阶段 error_details、fix_hints 与 next_actions，退 2 时按全部 fix_hint 一次修完再重跑。

## final_reply_brief.md

简报由共享 compile_final_reply_brief()（兼容 make_brief() 入口）生成，严格 <= 1100 字符且 <= 400 token：优先保留头部（case_id、发布状态、阶段与边界）、结论分级（总体与各方法判定、核心指标实测）、归因/沙箱/门禁摘要（失败时置顶首个阻断门禁）与尾部产物清单，剩余预算才填 summary 与去噪 uncertainty。
最终回复必须 < 3000 tokens，直接依据该简报，只列方法级与总体结论、未解项和产物路径。结果仍为 partial 时，指出首个失败门禁与 gate_report.json、partial_diagnostics.json 修复入口。
