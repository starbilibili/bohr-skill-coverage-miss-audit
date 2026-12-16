# 反事实核对

逐条查 query_checks，核对原查询、时间窗、字段、响应数、标识两端与故障。主因只是一条待检验的解释。多条查询并存时优先核实近似冲突、渠道受阻和已满足条件的查询，再对照字段、日期、排除与缺词。

|分类|证据及下一步|
|---|---|
|FIELD_RESTRICTION_TOO_NARROW|同一 AST 放宽到摘要后满足，核对 term_locations|
|DATE_WINDOW_TRUNCATION|主题条件满足但发表日期越界，扩窗保留原边界|
|TERM_SYNONYM_GAP|部分概念在文中缺词，对照原题名补同义词|
|QUERY_BOOLEAN_EXCLUDED|正向条件满足，检查排除词是否误杀|
|IDENTIFIER_OR_METADATA_ANOMALY|列出两端标识、相似度和异常，核对作者|
|SOURCE_FAULT_OR_TIMEOUT_TRUNCATED|定位具体批次和未恢复的状态，核对后续导入|
|SOURCE_DB_NOT_INDEXED|本地已查响应缺席，换库复查，不能推断远端未收录|
|UNRESOLVED_RESIDUAL|信息不足，返回原件复核|

对第 k 轮求 Δ = H_k 减去历史并集，边际收益为 Δ 的大小除以前一轮遗漏数，前轮无遗漏记零。不能累加跨库重复记录。零净增且未扩展字段、窗口或库属于空转。建议按原因选择下一轮，记录实际响应后才核算收益。优先停于全覆盖或预算上限，其次考虑零增与已解释的残余，否则继续定向核对。
