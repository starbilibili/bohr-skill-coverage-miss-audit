# 检索覆盖率与遗漏分析（V4）

在包根运行以下命令，仅依赖 Python 3.9+ 标准库，无需联网或安装第三方包：

~~~sh
python3 -B examples/run_minimal_demo.py
python3 -B scripts/self_check.py --strict-github --stdlib-only
~~~

## 一键流水线与异质输入支持

按 `SKILL.md` 设置 `S`、`I`、`W`、`O` 四个隔离路径后，可直接执行单入口全链路：

~~~sh
python3 -B "$S/scripts/skill_runner.py" run-auto --input "$I" --work "$W" --output "$O"
python3 -B "$S/scripts/skill_runner.py" status --work "$W"
~~~

- **输入范围与隔离**：自动识别 `case.json` 中的 `materials_dir` / `corpus_dir`、支持从材料子目录启动向上定位 `case.json` / `task.md`，自动隔离 `work` / `output` / `.git` / `__pycache__` 等控制目录与评测无关控制文件。
- **语义角色与多格式协议**：除 `case.json` 显式声明外，基于表头、结构键与综述/指南标题特征识别真实命名的独立参考集；自动解析散文段落、Markdown 表格、YAML/JSON 中的多轮检索式、字段、时间窗与来源库。
- **PDF 与参考文献边界**：作为参考集输入的综述/指南支持全文、页脚与文末参考文献区 DOI / PMID / PMCID / arXiv / OpenAlex 抽取；一般正文及检索命中文档的 `References` 区域严格隔离，不充当命中证据或非参考文献区锚点。
- **分阶段精修与异常恢复**：`run-auto` 支持 `--resume-from <step>`、`--plan`、`--payload`、`--review-overlay`、`--exclude` 与 `--stdlib-only`；所有阶段失败均写入 `blocking_issues.json` 与 `fix_hint` 并按契约降级 `partial`。

## 格式、规则与局限

- **离线适配器**：支持 JSON、JSONL、Crossref、EuropePMC JSON/XML、PubMed/JATS XML、HTML citation 元数据、OpenAlex、CSL、BibTeX、RIS、CSV、TSV、SQLite、XLSX 及含文字层 PDF/DOCX/MD/TXT/TeX。
- **PDF 模式一致性**：默认模式可调用本机 `fitz`、`pdftotext`、`pypdf`、`pdfminer` 恢复损坏字体映射，`--stdlib-only` 强制纯标准库解码；无 OCR 能力，扫描件标记缺层并强制降级。
- **匹配与守恒**：L1 精确标识（DOI/PMID/PMCID/arXiv_base/OpenAlex），L2 模糊书目（标题 Jaccard `>= 0.90`、姓氏交集非空、年差 `<= 2`），L3 仅限真实 `review_overlay`。严格核验参考、候选、净增与基线/终态四重守恒。

## 交付物清单

- `result.json`：遵循 `output_contract`；超过 72 KB 时自动执行分层保真压缩（保留关键矩阵、遗漏与归因条目），并在 `_index/result_full.json` 写入无损全集。
- `report.md`：七节可审计报告与原句证据链。
- `reference_coverage_matrix.csv` & `iteration_and_miss_audit.csv`：逐篇对齐矩阵与逐轮净增/遗漏归因表。
- `coverage_snapshot.json` & `repro_coverage_audit.py`：携带同目录执行 `python3 -B -I repro_coverage_audit.py` 可离线复算并校验核心结果 SHA-256。
- `tool_trace.json` & `final_reply_brief.md`：路径脱敏工具轨迹与不超过 400 tokens 的精炼简报。
