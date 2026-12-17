# 参数、数据和容差

基于 work/run_plan_skeleton.json 填报：骨架已预填 method_id、真实 asset_id、AST code_default_value/code_anchor/code_quote 与 case 给定的容差协议字段；裁决与引句字段（paper_value、paper_anchor、paper_quote、actual_run_value、source_classification、conflict_status、override_rationale、baseline_*）留空待核对原文后填写。
未填的可选空参数槽（全部裁决字段为空且未被 {param:名称} 引用）会被审计安全跳过并记 advisory_issues；半填残缺、被引用或含占位符的槽绝不跳过。
严禁 TODO/TBD/placeholder/待填/占位符等占位文本，命中即退 2；西语小写 todo（todo el mundo）与临床占位性病变等真实语义不误伤。_ 前缀引导键仅供阅读，不参与锁校验。
先把论文每个超参数的名称、单位、值、来源页行记入表。逐一比对 AST 默认值、实际入口和显式传参。
参数名称使用函数形参，CLI 选项默认将下划线改为连字符。特殊名称另填 cli_flag。
同一参数可按方法拆行，或用以方法 ID 为键的 code_default_value 与 actual_run_value。
同一方法设置多个敏感性组时使用不同 method_id，保留相同 asset_id。

|来源|可接受证据|冲突处理|
|---|---|---|
|explicit_in_paper|正文或补充材料的原句和行号|与默认值不符且采用论文值，记 paper_vs_code_default_mismatch|
|inferred_from_code|源码原行及默认表达式，论文值为空|解释推断范围，不冒充作者声明|
|user_or_default_override|明确写 override_rationale|交代授权来源、影响和复跑方式|

刻意偏离论文值须写 intentional_sensitivity_override 或 paper_vs_code_conflict_tested，并给出理由。
先核对样本划分、网格、掩码、标签、排序、正负方向、单位和统计窗口。任一关键定义不同，停止直接比值。
独立复算将预测和真值按行配对，同一 ID 列可用 id_column 强制检查。缺行或重复 ID 应回查输入。
当真值范数为零时相对二范数无定义，常数真值不输出 R²。std 使用总体标准差。

|规则|判定|
|---|---|
|abs_tol|绝对误差不大于正阈值|
|rel_tol|绝对误差除以基线绝对值，零对零取零，零对非零不通过|
|abs_and_rel_tol|两项同时满足|
|ci_overlap|点估计落入给定闭区间，点视为退化区间|
|direction_only|higher 为至少达到基线，lower 为至多达到基线|
|uncomparable_missing_baseline|保留实测，不能据此判定达标|

所有绝对阈值都用基线单位。若基线为 percent，实测为 ratio，0.85 先转换为 85。
区间误差用到最近端点的距离，落在区间内取零。跨方法只比较同名且同一基线单位的指标。
不得在看到误差后调整容差。需要修改口径时保留旧工作区并另建事前协议。
