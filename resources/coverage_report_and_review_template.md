# 报告复核单

1. 研究问题、参考集来源、冻结版本、撤稿和不可用
2. 查询、字段、日期、来源库、排除与迭代关系
3. 逐篇矩阵、匹配级别、原始来源与分母
4. 基线漏检、反事实检查、净增与空转
5. 停检判断、残余原因、权限与补救
6. 四项对账、抽检一致率、离线边界
7. 流程图、回滚、引句与工作流答复

对照同一输入独立抽检，记录抽样依据。只在有实际裁决时使用如下结构，把尖括号内内容替换为材料原值。

~~~json
{"reviews":[{"canonical_ref_id":"<参考编号>","decision":"confirm_hit","search_raw_id":"<检索原始编号>","evidence_anchor":"<条目锚点>","evidence_quote":"<引句>","rationale":"<核对理由>"}]}
~~~

确认漏检用 confirm_miss，换锚用 change_anchor。修订归因用 revise_category，写 iteration_id、miss_category 和 rationale。只对有明确判定的复核项计算一致率，未抽检返回 null。抽检不能证明总体准确率。

回复模板限 400 tokens。先写状态，再写有效分母、基线命中、最终命中、残余数、主要限制和产物路径。
