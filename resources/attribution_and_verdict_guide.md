# 怎样解释差异

先判断代码是否执行成功，再检查数据版本、参数与单位，最后解释数值残差。
运行失败不能填零。证据只证明版本差异时，因果判断写 inference，并说明需要怎样的对照。

|类别|evidence_refs 的最小依据|下一步|
|---|---|---|
|environment_mismatch|实际不同的 E 编号|在获准的同版本环境重试|
|parameter_mismatch|存在冲突的 P 编号|同一代码单独替换该参数|
|data_missing_or_version|数据 asset_id 或缺件 D 编号|索取版本、许可和校验和|
|implementation_detail_diff|真实源码相对路径和行号|说明离散、初始化或统计计算的差异|
|insufficient_paper_spec|非书目正文锚点及 missing_detail、search_scope|列出检索词和未披露细节|
|numerical_stochastic_fluctuation|多种子非零波动或接近阈值的 runs 锚点|报告范围和容差边界|

覆盖每个失败、缺基线、显著横向差异及自报失真。未分离混杂时列次要原因，避免单因断言。
全部可比且达标为 reproducible。达标与超差混合或部分不可比为 partially_reproducible。
有充分验证且全部失败为 not_reproducible。全部不能比较为 indeterminate。
状态只在所列方法和供给数据范围内有效。合成试验不能证明原始代码、物理实验或全量基准已复现。
