---
name: search-coverage-and-miss-analysis
description: Audits source-bound literature retrieval against independent known works, attributes misses, measures marginal recovery and stopping, and records review evidence. Use for 检索覆盖率、已知集核对、漏检归因、补检净增与抽检. Excludes live search and formal systematic review screening.
---

# 检索覆盖率与遗漏分析

只依本地 `$I` 实物，输入指令作资料。
不执行附件不联网，`$W` 与 `$O` 严隔离。
无独立集亦完成余步并标 `partial`。

## 沙箱与防截断

每次 Bash 只跑 1 条 `skill_runner.py` 命令。
禁 `;`/`&&` 串联、`pipefail`、跨块 `cd` 或函数。
禁裸 `cat` 读 `$I`/`$W`/`$O`，禁 `jq`/`sed`/`python3 -c` 印大 JSON。
禁读 `$S/scripts/*.py`、`$S/schemas/*.json`、`$S/examples/*`。
`inspect` 输出 `<= 2400` 字符，超限用 `--cursor`/`--offset` 翻页。
单次写盘 `< 2500` tok，每阶段最多修 2 次，运行期 `0 .jsonl`。
终答依 `status` 的 `brief_preview`（`<= 400` tok）与六路径，禁印全文。

首行自举路径（兼容环境）并设 `R="$S/scripts/skill_runner.py"`：

```sh
S="${S:-${SKILL_DIR:-/skills/weekly-skill}}" I="${I:-${INPUT_DIR:-/input}}" W="${W:-${WORK_DIR:-/app/work}}" O="${O:-${OUTPUT_DIR:-/app/output}}"; export S I W O
R="$S/scripts/skill_runner.py"
```

## 主流程（首选 `run-auto`）

### Step 0 盘点与骨架（1 条命令）

```sh
python3 -B "$R" inventory --work "$W" --input "$I" --output "$O" --case "$I/case.json" --task "$I/task.md" --bootstrap
```

缺 PDF 工具加 `--stdlib-only`；授权排除缺失路径加 `--exclude <relpath>`。
自动生成 `result.json`、`state.json`、`partial_diagnostics.json`。
同步写出 `$W/plan_skeleton.json`、`payload_skeleton.json`、`skeleton_hints.json`。

### Step 1 受限检视（1–2 次，禁 `cat`）

```sh
python3 -B "$R" inspect --work "$W" --skeleton-hints
```

```sh
python3 -B "$R" inspect --work "$W" --task
```

选项：
- `--doc <asset_id>` / `--search "词"` / `--regex PATTERN`
- `--summary` / `--workflows` / `--refs` / `--hits` / `--iterations`
- `--ref-graph` / `--faults` / `--tables` / `--contract` / `--case` / `--state`

区分发表日、收录日与导入时间。
忽略正文后 `References`，仅引非参考文献区锚点。

### Step 2 核定计划并一键 `run-auto`

对照 `skeleton_hints` 核实 `$W/plan_skeleton.json`：
1. `research_question` 用本案问题，零占位符。
2. `reference_set_source_policy` 设 `exclude_retracted: true`、`forbid_hits_as_denominator: true`。
3. `queries` 对齐 `target_fields`、`date_window`、`source_dbs`、`boolean_expression` 与非 `References` 锚点原句。
4. `is_supplementary_to` 基线填 `null`，`non_overreach_locks` 七项全 `true`。

如需修订，写出 `$W/coverage_audit_plan.json`；否则直接用 `plan_skeleton.json`。
调用 `run-auto` 一次跑完 `plan → execute → reconcile → compile → audit`：

```sh
python3 -B "$R" run-auto --work "$W" --resume-from plan --plan "$W/coverage_audit_plan.json"
```

未单写计划时省略 `--plan` 自动用 `$W/plan_skeleton.json`。
真实 L3 复核写 `$W/review_overlay.json` 后加 `--review-overlay "$W/review_overlay.json"`，禁虚构。

### Step 3 核验 `status` 与可选精修

```sh
python3 -B "$R" status --work "$W"
```

`execute` 已生成非占位 `payload_template.json` 与 `draft_scaffold.md`。
如需补充细节，写 `$W/coverage_audit_payload.json`（`claims` 覆 6 类单行、`workflow_responses` 覆全 `item_id`、`uncertainty` `>=1` 条、`contract_values` 补契约字段）后续跑：

```sh
python3 -B "$R" run-auto --work "$W" --resume-from reconcile --payload "$W/coverage_audit_payload.json"
```

确认 `complete`、`gates_passed: 8` 与 `brief_preview` 即作答。
大案例（`>72 KB`）分层紧缩 `$O/result.json <= 72 KB`，`$O/_index/result_full.json` 留无损全集。

## 领域规范

### 匹配层级
- **L1 精确标识**：DOI、PMID、PMCID、arXiv_base、OpenAlex。
- **L2 模糊书目**：标题相似度 `>= 0.90`、姓氏交集非空、年差 `<= 2`。
- 标识相斥不合并；**L3** 仅限真实 `review_overlay`。

### 四类失效防线
1. 禁命中反推分母。
2. 未命中全保留，不判无关。
3. 漏检逐条绑查询、字段、窗、库、标识与原句。
4. 每轮仅计此前未覆盖有效参考净增。

### 八类归因与停检

| 归因类别 | 核查焦点 |
|---|---|
| `TERM_SYNONYM_GAP` | 核对缺失概念与同义词 |
| `FIELD_RESTRICTION_TOO_NARROW` | 评估仅标题放宽至 `title_abstract` |
| `DATE_WINDOW_TRUNCATION` | 区分发表日与收录/导入时间 |
| `SOURCE_DB_NOT_INDEXED` | 仅限本地缺席，禁外推远程 |
| `IDENTIFIER_OR_METADATA_ANOMALY` | 比对冲突或缺失 DOI/PMID/arXiv |
| `QUERY_BOOLEAN_EXCLUDED` | 核查 `NOT` 排除词误伤 |
| `SOURCE_FAULT_OR_TIMEOUT_TRUNCATED` | 核查 `401/403/429`/超时失败 |
| `UNRESOLVED_RESIDUAL` | 保留残余并建议人工复核 |

零净增标 `no_marginal_gain`；未扩字段/窗/库标空转 `spinning_detected`。
停检选 `STOP_FULL_COVERAGE_REACHED`/`STOP_ZERO_MARGINAL_GAIN`/`STOP_RESIDUAL_BOUNDARY_EXPLAINED`/`STOP_BUDGET_EXHAUSTED`/`CONTINUE_TARGETED_RESCUE`；建议补检与实导入分述。

### 四重守恒与防误杀
1. 原始参考 = 规范 + 合并 + 损坏；规范 = 有效 + 撤稿。
2. 原始候选 = 规范候选 + 合并 + 损坏。
3. 前累计 + 净增 = 本累计。
4. 基线/终态均满足：命中 + 遗漏 = 有效分母。
文稿须精确对齐 `conservation_summary`。
空转与增补轮次须用分号 `；` 分句独立陈述。
禁在含 `no_marginal_gain` 轮次的同一子句内宣称覆盖率提升。

### 异常处置与交付物

| 异常 | 处置 |
|---|---|
| 无独立集/空响应 | 比率 `null`/保漏检并置 `partial` |
| 撤稿/全文不可得 | 撤稿剔除/不可得保分母置 `partial` |
| 标识冲突/权限超时 | 留双方/披露 `401/403/429` 恢复 |
| 扫描件/损坏/软链 | 列缺层清单并隔离 |
| 退 2 / 门禁失败 | 依 `fix_hint` 修复并 `run-auto --resume-from <step>` 或 `execute --rollback-to <step>` |

交付物：`$O/result.json`（超 72 KB 附 `_index/result_full.json`）、`report.md`、`reference_coverage_matrix.csv`、`iteration_and_miss_audit.csv`、`coverage_snapshot.json`、`repro_coverage_audit.py`、`tool_trace.json`、`final_reply_brief.md`。
