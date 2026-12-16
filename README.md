# 检索覆盖率与遗漏分析 1.0

在包根运行以下命令。Python 3.9+，标准库即可，无需联网或安装依赖。

~~~sh
python3 -B examples/run_minimal_demo.py
python3 -B scripts/self_check.py --stdlib-only
~~~

## 新案例

按 SKILL.md 设置 S、I、W、O，分别指向本包、只读案例、独立工作区与发布目录。每案使用新目录。输入至少包含 case.json 的 case_id 及任务要求。用 reference_set_files 声明独立文件，或给出 reference_set 数组。assets 项可用 path、source_role、iteration_id、source_db 标注来源。推荐角色 reference_set_source、search_result_batch、incremental_import_state、retained_reference_graph_or_doc。图中只有明确的 seeds、seed_records 或带 is_seed 的节点可作已知条目。独立性需要提供者确认，文件命名本身无法证明研究设计独立。

1. 运行 scripts/coverage_corpus_inventory.py 并用 scripts/inspect_coverage_corpus.py 查看轮次、定位与工作流。scripts/tool_runner.py --work "$W" -- wc -l "$I/task.md" 可留痕检查原件。
2. 按 schemas/coverage_audit_plan.schema.json 写计划，运行 scripts/reference_set_builder.py 与 scripts/query_and_iteration_auditor.py。日期用 YYYY-MM-DD。计划按真实来源命名轮次。未标批次默认 iter_0。缺失检索记录时保留早期结果，注明所缺查询，禁止编造计划。
3. 运行 scripts/coverage_and_miss_analyzer.py，再加 --rollback-verify。可在分析时传 --review-overlay。覆盖按冻结有效分母计算，补检按唯一编号计。未人工裁决的一致率为空。
4. 按 schemas/coverage_audit_payload.schema.json 填写结论和工作流。省略六张机器账表即可自动填充，显式传入必须完全相同。写 draft.md 后执行 scripts/coverage_reconciler.py。
5. scripts/contract_compiler.py --append-missing-claims 生成报告。--projection 接额外字段 JSON 对象或路径。优先遵守原始 output_contract。支持本地指针、组合、封闭对象、枚举、可空与常用类型界限，不提供完整 JSON Schema 规范实现。无法满足的契约保留诊断。
6. scripts/consistency_auditor.py 检查原件、规则、契约、守恒、回放、报告、轨迹和摘要。完整参数见 SKILL.md。退出 0 时查实际状态，退出 2 时看工作区 blocking_issues.json 或 gate_report.json。从受影响阶段重跑。不得手改候选或结果。

## 格式与局限

JSON、JSONL、Crossref、EuropePMC JSON/XML、JATS、HTML citation 元数据、OpenAlex、CSL、BibTeX、RIS、CSV、TSV、SQLite、XLSX 由离线适配器读取。表格用首行列名。文档可读 Markdown、文本、TeX、DOCX 和含文字层的 PDF。仅使用可信的本地输入。私有附件键从回放移除，原始材料和工作快照应保留在授权环境。
标准库解析普通 PDF 和部分空密码加密。默认模式可调用已有的 fitz、pdftotext、pypdf、pdfminer 修复解码，--stdlib-only 关闭这些后端。无 OCR。特殊字体、无文字层、缺失查询或未标来源可限制结果，不能保证所有文档在不同环境的提取文本相同。
查询仅支持词组、括号、AND、OR、NOT，按规范化词串核对，复杂数据库语法须保留原句并在计划中转写。不能直接推断某库完整收录范围。离线命中只按真实批次比对，反事实检查只解释缺席，不能创造记录。
配置是 YAML 1.2 的 JSON 子集。阈值与类别见 config，方法和人工复核模板见 resources。

## 输出

- result.json 保存契约字段、来源、状态和工作流。封闭契约不允许的列见旁表。
- report.md 给出七节审计和原句链。
- reference_coverage_matrix.csv 每篇一行，含撤稿。
- iteration_and_miss_audit.csv 按轮次、基线遗漏、终态残余分行。
- tool_trace.json 为工具记录。复跑前准备同样的计划、复核、草稿、载荷和路径变量。
- final_reply_brief.md 为简报。
- 将 coverage_snapshot.json 与 repro_coverage_audit.py 放在同一目录，用 python3 -B -I repro_coverage_audit.py 离线复算。成功打印核心结果 SHA-256。该校验验证计算一致性，不能替代对原件的核查。
