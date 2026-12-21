## 好任务

复现一张论文结果表，人工对齐正文与附录参数、代码默认值、运行环境和指标口径往往要花数小时。
手工检查常漏抓四类失真：默认步长悄悄漂移、参考文献区数字混入正文证据、自报标量与预测明细不符、合成试验越界外推到原作。
本 Skill 面向拿到论文、候选 Python 方法与测试输入的研究者，在只读 /input 上完成可审计的数值验算。
原始仓库、真实实验数据缺失时如实登记缺件与不确定性，结论严格限定在供给样本；不联网、不安装依赖、不改写输入。

## 好作品

60 秒开箱（包根执行，Python 3.9+ 纯标准库）：
~~~sh
python3 -B examples/run_minimal_demo.py --keep-out /tmp/s8_demo
python3 -B scripts/self_check.py --stdlib-only
~~~
预期首屏：M1 中心差分 MAE=0.0 pass，M2 前向差分 MAE=0.25 fail_exceeds_tolerance；
M2 自报 0.0 与独立复算 0.25 的 self_reported_vs_recomputed_mismatch 被捕获；
总体 partially_reproducible，8/8 gates，末行输出 core_sha256 指纹。
自检默认与 -S --stdlib-only 双模式实跑，核心指纹逐位一致才判 PASS。

单入口 runner.py 状态机（bootstrap/inventory/inspect/plan/execute/reconcile/compile/audit/status/run-auto 十子命令，
state.json 持久化，--resume-from 断点续跑、--rollback-to 回退）；SKILL.md <= 7000 B，每块首行自举，无跨回合状态：
1. bootstrap 保底：输入缺失/损坏也先落盘契约合法 partial 结果、简报与诊断，再退 2 交接。
2. 盘点一次产出 run_plan_skeleton.json + skeleton_hints.json + draft_scaffold.md：论文候选引句（行号/页码）、AST 默认值与源码锚点、
   非标准 cli_flag、方法调用建议与合法枚举；复制骨架填裁决与引句字段，TODO/TBD/占位符高精度拦截（不误伤西语 todo 与临床占位性病变）。
3. 沙箱运行：bwrap 探针失败/超时自动降级 subprocess_isolated；多种子部分失败仍保留成功种子指标。
4. 独立复算与事前容差对比、六类归因证据绑定；核验骨架预填实测 comparisons、结论与六类 claims 真实锚点，人工审校 ack 后放行。
5. 封闭契约投影编译六份产物；6. 八项只读门禁签发，PASS/FAIL 均刷新简报与诊断，audit 幂等可重跑。
ErrorAccumulator 一次聚合全量错误与 fix_hint，一次修完；全链路输出 <= 3200 字符、单调翻页不死循环不跳页；
final_reply_brief.md <= 1100 字符 / 400 token，优先保结论分级、门禁与产物清单。

三大命名核心机制：
- 三源防偷换参数锁：论文引句、AST 默认值、实际调用三方核验，param_spec_sha256 冻结，静默替换即退 2。
- 沙箱双法独立复算：AST 拦截 + 只读快照 + 禁网环境执行候选方法，纯标准库重算指标，识别自报失真。
- 事前容差四级裁决与六类证据归因：reproducible / partially_reproducible / not_reproducible / indeterminate，每条归因绑定 P/E/D 编号或源码行号。

生态贡献：MIT 许可、零第三方依赖；config/*.yaml 规则、schemas/*.json 契约（含 partial_diagnostics）、resources/*.md 指南均可复用；
交付 result.json、repro_report.md、双 CSV、tool_trace.json、final_reply_brief.md 六件套，附可复跑合成演练与离线自检。

## 好效果

**声明：以下全部为包内合成演练（examples/run_minimal_demo.py）与离线自检结果，不代表官方测试集得分或平台白板对照，实际评分以官方 Harness 为准。**

对照效果表（包内合成演练：仅读自报标量的朴素基线 vs 本工作流）：

| 检查项 | 朴素基线 | 本工作流 |
|---|---|---|
| 静默步长替换拦截（表内实参/CLI 传值扰动） | 放行 | 三处扰动全部退 2 拦截 |
| 参考区数值污染（h=0.999 等书目数字） | 混入证据 | 参考区隔离，零污染 |
| 自报 0.0 vs 复算 0.25 失真 | 采信自报 | mismatch 检出并归因 |
| 事前容差四级分级 | 精确相等误判 | M1 pass / M2 fail，总体 partially_reproducible |
| 归因证据绑定 | 无证据 | ATTR01 绑定 P02 + drifted.py:15 双源 |
| 合成与原作边界防越界 | 无审核 | 越界宣称一律拦截，缺件如实登记 |

Before/After 反例：误抄参考区 h=0.999 作论文证据、或宣称已复现原作者物理实验，分别在参数审计与 Gate 2/4 被退 2 拦截，
保留富内容 partial 并指向 gate_report.json 与 partial_diagnostics.json；修正引句与措辞后重跑升格 complete。
缺失资产口径：原始仓库与物理实验数据缺失时登记 D01/D02，结论降级为 partial/indeterminate 并限定供给样本，不补零、不借用数字、不外推。

两个低成本复用扩展点：
- 替换 config/attribution_taxonomy.yaml 即可扩展单位换算与指标公式，适配新学科的误差口径。
- 复用 schemas/run_plan.schema.json 加 --projection 映射，可适配自定义输出契约与新的数值校验任务。
