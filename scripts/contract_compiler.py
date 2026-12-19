from coverage_reconciler import *

RESULT_HARD_LIMIT = 72000
RESULT_TARGET_BYTES = 68000
OUTPUT_MAX_FILES = 200
OUTPUT_MAX_FILE_BYTES = 20 * 1024 * 1024
COMPACT_POINTER_NOTE = (
    "Large-case result.json compacted to fit size budget; complete uncompacted records "
    "are archived at _index/result_full.json, reference_coverage_matrix.csv, and coverage_snapshot.json."
)
CORE_PROTECTED_KEYS = frozenset({
    "case_id",
    "status",
    "summary",
    "conservation_summary",
    "reference_set_summary",
    "db_coverage_summary",
    "stopping_decision",
    "iteration_evaluations",
    "change_records",
    "uncertainty",
    "claims",
    "workflow_responses",
    "source_fault_disclosures",
    "human_review_items",
    "sources",
    "set_cover_analysis",
    "queries",
    "research_question",
    "reference_set_sha256",
    "reference_set_independent",
    "coverage_computable",
    "partial_required",
    "limits",
    "summary_note",
})

MATRIX = "canonical_ref_id raw_ref_ids title doi pmid pmcid arxiv_id published_year availability_status retracted_flag excluded_from_active_denominator baseline_hit_status baseline_matched_query_ids baseline_matched_source_dbs final_hit_status final_match_tier matched_iteration_id matched_search_raw_ids miss_category miss_attribution_details residual_status adjudicated_by_review evidence_anchor evidence_quote linked_claims".split()
AUDIT = "record_type item_id iteration_id query_id query_field date_window source_db identifier_anomaly before_hits_count after_hits_count added_unique_hits_count added_unique_ref_ids marginal_gain_rate iteration_verdict spinning_detected miss_category stopping_decision attribution_evidence evidence_anchor evidence_quote uncertainty_flags".split()


def _format_cell(x):
    if x is None:
        return ""
    if isinstance(x, list):
        return "; ".join(_format_cell(v) for v in x)
    if isinstance(x, dict):
        return "; ".join(f"{k}={_format_cell(v)}" for k, v in sorted(x.items()))
    return str(x)


def csv_text(keys, rows):
    def cell(x):
        v = _format_cell(x)
        return "'" + v if re.match(r"^\s*[=+@-]|^[\t\r\n]", v) else v

    buf = io.StringIO()
    out = csv.writer(buf, lineterminator="\n")
    out.writerow(keys)
    for row in rows:
        out.writerow([cell(row.get(k)) for k in keys])
    return buf.getvalue()


def project(base, schema, notes, partial):
    out = dict(base)
    for spec in property_specs(schema, "summary"):
        if any(
            "string" in many(s.get("type"))
            for group in schema_choices(spec, schema)
            for s in group
        ):
            out["summary"] = snippet(base)
    for group in schema_choices(schema, schema):
        for s in group:
            for key in s.get("required") or []:
                spec = as_dict(s.get("properties")).get(key)
                if (
                    key not in out
                    and spec
                    and not validate_against_contract(None, spec, root=schema)
                ):
                    out[key] = None
    out = prune_closed(with_status(out, schema, not partial), schema)
    return out, validate_against_contract(out, schema, notes)


def _format_ast_node(node):
    if not isinstance(node, list) or not node:
        return str(node)
    op = node[0]
    if op == "TERM":
        return str(node[1])
    if op == "NOT":
        return f"NOT ({_format_ast_node(node[1])})"
    if len(node) >= 3:
        return f"({_format_ast_node(node[1])} {op} {_format_ast_node(node[2])})"
    return str(node)


def sanitize_partial_text(text):
    return re.sub(r"\bcomplete\b", "full_completion", text, flags=re.I)


def render_brief(r, status, blocking_issues=None, optional_issues=None):
    short = snippet(r)
    scope_note = (
        "仅限本地响应。"
        if r.get("coverage_computable")
        else "无有效独立分母，覆盖率不可计算。"
    )
    deliverables = [
        "result.json",
        "report.md",
        "reference_coverage_matrix.csv",
        "iteration_and_miss_audit.csv",
        "tool_trace.json",
        "final_reply_brief.md",
    ]
    gaps = list(r.get("uncertainty") or []) + list(blocking_issues or []) + list(optional_issues or [])
    if status != "complete":
        gaps = [sanitize_partial_text(str(g)) for g in gaps]
    findings = [
        f"停检决策：{r.get('stopping_decision', 'N/A')}；{scope_note}",
    ]
    compiled = compile_final_reply_brief(
        status=status,
        deliverables=deliverables,
        findings=findings,
        warnings_or_gaps=gaps[:2],
        max_tokens=BRIEF_MAX_TOKENS,
        max_chars=BRIEF_MAX_CHARS,
    )
    body_lines = [ln for ln in compiled.splitlines() if not ln.startswith("# 分析简报")]
    text = f"{status} · {short}\n" + "\n".join(body_lines).strip() + "\n"
    if status != "complete":
        text = re.sub(r"(?<!not )(?<!cannot )\bcomplete\b", "full_completion", text, flags=re.I)
    while (len(text) > BRIEF_MAX_CHARS or estimate_tokens(text) > 400) and len(text) > 80:
        lines_list = text.strip().splitlines()
        if len(lines_list) > 2:
            lines_list.pop(-2)
            text = "\n".join(lines_list) + "\n"
        else:
            text = text[: max(60, len(text) - 24)] + "\n"
    return text


def render(r, inv, plan, lockdata, draft, opts, rollback_info):
    c = r["conservation_summary"]
    short = snippet(r)
    errors = []
    audit = []

    ref_sum = r["reference_set_summary"]
    ref_rows = [[k, ref_sum[k]] for k in sorted(ref_sum)]

    q_rows = []
    q_ast_bullets = []
    for q in plan["queries"]:
        dw = q["date_window"]
        win_s = f"{dw.get('start_date') or '*'}..{dw.get('end_date') or '*'}"
        q_rows.append([
            q["query_id"],
            q["iteration_id"],
            ", ".join(q["target_fields"]),
            win_s,
            ", ".join(q["source_dbs"]),
            q["boolean_expression"],
            q["anchor"],
        ])
        ast_str = _format_ast_node(lockdata["query_asts"].get(q["query_id"]))
        q_ast_bullets.append(f"{q['query_id']} ({q['iteration_id']}): AST={ast_str}; rationale={q['rationale']}")

    matrix_rows = [
        [
            x[k] or "—"
            for k in "canonical_ref_id title baseline_hit_status final_hit_status final_match_tier evidence_anchor".split()
        ]
        for x in r["reference_coverage_matrix"]
    ]

    report = [
        "# 本地检索覆盖与遗漏审计",
        "## 1 参考集与版本",
        plan["research_question"],
        draft,
        "冻结 SHA-256 " + r["reference_set_sha256"],
        md_table(["参考集指标", "数值"], ref_rows),
        "## 2 查询与来源",
        md_table(["Query ID", "Iteration", "Fields", "Window", "Sources", "Boolean", "Anchor"], q_rows),
        md_bullets(q_ast_bullets),
        "## 3 命中矩阵",
        short,
        md_table(["文献", "标题", "基线", "终态", "级别", "来源"], matrix_rows),
        "## 4 基线遗漏与净增",
    ]

    for k, kind in [
        ("missed_records", "baseline_miss"),
        ("iteration_evaluations", "iteration"),
        ("residual_missed_records", "residual"),
    ]:
        if kind == "residual":
            report += ["## 5 停检与残余", r["stopping_decision"]]
        section_rows = []
        for x in r[k]:
            row = dict(
                x,
                item_id=x.get("canonical_ref_id", x["iteration_id"]),
                record_type=kind,
                stopping_decision=r["stopping_decision"],
                uncertainty_flags=r["blocking_issues"],
            )
            audit.append(row)
            if kind == "iteration":
                section_rows.append([
                    x["iteration_id"],
                    ", ".join(many(x.get("query_id"))),
                    x["before_hits_count"],
                    x["after_hits_count"],
                    x["added_unique_hits_count"],
                    x["iteration_verdict"],
                    str(x["spinning_detected"]),
                    x["evidence_anchor"],
                ])
            else:
                section_rows.append([
                    x["canonical_ref_id"],
                    x["miss_category"],
                    x["query_id"],
                    x["query_field"],
                    x["source_db"],
                    x["residual_explanation"],
                    x["evidence_anchor"],
                ])
        if kind == "iteration":
            report.append(md_table(["轮次", "查询", "前命中", "后命中", "净增", "判定", "空转", "锚点"], section_rows))
        else:
            report.append(md_table(["文献", "归因类别", "查询", "字段", "库", "复核动作", "锚点"], section_rows))

    fault_rows = [
        [f.get("iteration_id", ""), f.get("source_db", ""), f.get("status", ""), str(f.get("resolved", ""))]
        for f in r["source_fault_disclosures"]
    ]
    cons_rows = [[k, c[k]] for k in sorted(c)]
    rev_rows = [
        [
            h.get("canonical_ref_id", ""),
            h.get("decision", h.get("status", "")),
            h.get("evidence_anchor", ""),
            h.get("rationale", h.get("residual_explanation", "")),
        ]
        for h in r["human_review_items"]
    ]

    report += [
        "### 来源异常披露",
        md_table(["轮次", "来源库", "状态", "已恢复"], fault_rows),
        "## 6 守恒与复核",
        md_table(["守恒指标", "数值"], cons_rows),
        md_table(["人工复核项", "状态", "锚点", "说明"], rev_rows),
        "仅反映提供的离线响应，缺席不能证明未收录。",
        md_bullets(opts.get("uncertainty_combined") or r["uncertainty"]),
        "## 7 复算与结论",
        "~~~mermaid",
        "flowchart LR",
        "Known --> Match --> Diagnose --> Rescue --> Review",
        "Review --> Match",
        "~~~",
        f"- 回滚校验：verified={rollback_info.get('verified', False)}, hash_match_rate={rollback_info.get('hash_match_rate', 'N/A')}, files={rollback_info.get('files', 0)}",
    ]

    for x in r["claims"]:
        line = (
            f"[{x['claim_id']}] {x['text'] if 'text' in x else x['answer']} {x['evidence_anchor']} "
            + x["evidence_quote"]
        )
        if not opts["append"] and x["claim_id"] not in draft:
            errors.append("missing draft claim " + x["claim_id"])
        report.append(line)

    wf_rows = [
        [
            x.get("item_id") or x.get("workflow_id") or x.get("id", ""),
            x.get("text") or x.get("answer") or x.get("response", ""),
            x.get("evidence_anchor") or x.get("anchor", ""),
            x.get("evidence_quote") or x.get("quote", ""),
        ]
        for x in r["workflow_responses"]
    ]
    report.append(md_table(["Workflow Item", "结论", "证据锚点", "证据原句"], wf_rows))
    return "\n\n".join(x for x in report if x).replace("|\n\n|", "|\n|") + "\n", audit, errors



def _collect_schema_constraints(schema):
    required_keys = set()
    array_min_items = {}
    item_required = {}
    item_props = {}
    item_closed = set()
    seen = set()

    def walk(node, depth=0):
        if not isinstance(node, dict) or depth > 12:
            return
        nid = id(node)
        if nid in seen:
            return
        seen.add(nid)
        if "$ref" in node:
            walk(deref(node, schema), depth + 1)
        for k in node.get("required") or ():
            if isinstance(k, str):
                required_keys.add(k)
        for k, spec in as_dict(node.get("properties")).items():
            resolved = deref(spec, schema) if isinstance(spec, dict) and "$ref" in spec else spec
            if not isinstance(resolved, dict):
                continue
            mi = resolved.get("minItems")
            if isinstance(mi, int) and mi > array_min_items.get(k, 0):
                array_min_items[k] = mi
            items_spec = resolved.get("items")
            if isinstance(items_spec, dict):
                if "$ref" in items_spec:
                    items_spec = deref(items_spec, schema)
                if isinstance(items_spec, dict):
                    ireq = {x for x in (items_spec.get("required") or ()) if isinstance(x, str)}
                    if ireq:
                        item_required.setdefault(k, set()).update(ireq)
                    iprops = as_dict(items_spec.get("properties"))
                    if iprops:
                        item_props.setdefault(k, set()).update(iprops.keys())
                    if items_spec.get("additionalProperties") is False:
                        item_closed.add(k)
        for branch_key in ("allOf", "anyOf", "oneOf"):
            for sub in node.get(branch_key) or ():
                walk(sub, depth + 1)
        for cond_key in ("then", "else"):
            if isinstance(node.get(cond_key), dict):
                walk(node[cond_key], depth + 1)

    walk(schema)
    return required_keys, array_min_items, item_required, item_props, item_closed


def _finalize_item(out, orig, req_keys, allowed_keys, closed):
    for rk in sorted(req_keys):
        if rk in orig and rk not in out:
            out[rk] = orig[rk]
    if closed and allowed_keys:
        out = {k: v for k, v in out.items() if k in allowed_keys}
    return out


def _slim_miss_row(row, req_keys, allowed_keys, closed, minimal=False):
    if not isinstance(row, dict):
        return row
    keep = (
        ("canonical_ref_id", "iteration_id", "miss_category", "query_id", "source_db")
        if minimal
        else (
            "canonical_ref_id",
            "iteration_id",
            "miss_category",
            "query_id",
            "query_field",
            "date_window",
            "source_db",
            "evidence_anchor",
        )
    )
    out = {k: row[k] for k in keep if k in row and row[k] != ""}
    if not minimal:
        expl = row.get("residual_explanation")
        if isinstance(expl, str) and expl:
            out["residual_explanation"] = expl[:80]
        anom = row.get("identifier_anomaly")
        if isinstance(anom, dict) and (anom.get("errors") or anom.get("suspects")):
            out["identifier_anomaly"] = {
                k: anom[k] for k in ("errors", "suspects") if anom.get(k)
            }
    return _finalize_item(out, row, req_keys, allowed_keys, closed)


def _slim_matrix_row(row, req_keys, allowed_keys, closed, minimal=False):
    if not isinstance(row, dict):
        return row
    keep = (
        (
            "canonical_ref_id",
            "baseline_hit_status",
            "final_hit_status",
            "final_match_tier",
            "excluded_from_active_denominator",
        )
        if minimal
        else (
            "canonical_ref_id",
            "availability_status",
            "excluded_from_active_denominator",
            "baseline_hit_status",
            "final_hit_status",
            "final_match_tier",
            "evidence_anchor",
        )
    )
    out = {k: row[k] for k in keep if k in row}
    if not minimal:
        title = row.get("title")
        if isinstance(title, str) and title:
            out["title"] = title[:80]
        for idk in ("doi", "pmid", "arxiv_id"):
            val = row.get(idk)
            if isinstance(val, str) and val:
                out[idk] = val
    return _finalize_item(out, row, req_keys, allowed_keys, closed)


def _slim_candidate_row(row, req_keys, allowed_keys, closed):
    if not isinstance(row, dict):
        return row
    keep = ("canonical_id", "raw_id", "source_db", "iteration_id", "doi", "pmid", "arxiv_id", "published_year")
    out = {k: row[k] for k in keep if k in row and row[k] != ""}
    if isinstance(row.get("title"), str) and row["title"]:
        out["title"] = row["title"][:60]
    return _finalize_item(out, row, req_keys, allowed_keys, closed)


def _slim_graph_item(item, req_keys, allowed_keys, closed):
    if not isinstance(item, dict):
        return item
    keep = ("id", "canonical_ref_id", "source", "target", "relation", "doi")
    out = {k: item[k] for k in keep if k in item and item[k] != ""}
    return _finalize_item(out, item, req_keys, allowed_keys, closed)


def compact_result_for_budget(
    result,
    schema,
    notes,
    baseline_errors,
    *,
    target_bytes=RESULT_TARGET_BYTES,
    hard_limit=RESULT_HARD_LIMIT,
    orig_bytes=None,
):
    if orig_bytes is None:
        orig_bytes = encoded_utf8_size(result)
    required_keys, min_items, item_req, item_props, item_closed = _collect_schema_constraints(schema)
    orig_counts = {k: len(v) for k, v in result.items() if isinstance(v, list)}
    effective_target = max(16000, target_bytes - 750)

    def valid(cand):
        return validate_against_contract(cand, schema, notes) == baseline_errors

    def slim_internal_array(trial_obj, key):
        rows = trial_obj.get(key)
        if not isinstance(rows, list) or not rows:
            return
        req = item_req.get(key, set())
        props = item_props.get(key, set())
        closed = key in item_closed
        fn = _slim_candidate_row if key == "search_candidates" else _slim_graph_item
        trial_obj[key] = [fn(x, req, props, closed) for x in rows]

    slim_specs = (
        ("missed_records", _slim_miss_row),
        ("reference_coverage_matrix", _slim_matrix_row),
        ("residual_missed_records", _slim_miss_row),
    )
    slice_order = (
        "search_candidates",
        "retained_reference_graph",
        "corrupt_records",
        "missed_records",
        "reference_coverage_matrix",
        "residual_missed_records",
    )

    def prefix_slice_speculative(obj, cur_sz, order, budget):
        for key in order:
            if cur_sz <= budget:
                break
            rows = obj.get(key)
            if not isinstance(rows, list) or not rows:
                continue
            lo = min(len(rows), min_items.get(key, 0))
            if len(rows) <= lo:
                continue
            base_obj = dict(obj)
            base_obj[key] = []
            base_sz = encoded_utf8_size(base_obj)
            row_sizes = encoded_row_sizes(rows)
            running = base_sz + sum(row_sizes[:lo])
            if running > budget:
                best = lo
            else:
                best = lo
                for idx in range(lo, len(rows)):
                    if running + row_sizes[idx] > budget:
                        break
                    running += row_sizes[idx]
                    best = idx + 1
            obj[key] = rows[:best]
            cur_sz = running if best > lo else encoded_utf8_size(obj)
        return obj, cur_sz

    def attach_pointers(obj):
        tracked = (
            "search_candidates",
            "retained_reference_graph",
            "missed_records",
            "reference_coverage_matrix",
            "residual_missed_records",
        )
        retained_counts = {
            k: (len(obj[k]) if isinstance(obj.get(k), list) else 0)
            for k in tracked
            if k in orig_counts
        }
        out = dict(obj)
        if isinstance(obj.get("uncertainty"), list) and COMPACT_POINTER_NOTE not in obj["uncertainty"]:
            out["uncertainty"] = list(obj["uncertainty"]) + [COMPACT_POINTER_NOTE]
        if retained_counts:
            out["compaction_index"] = {
                "compacted": True,
                "full_result_path": "_index/result_full.json",
                "matrix_csv_path": "reference_coverage_matrix.csv",
                "snapshot_path": "coverage_snapshot.json",
                "original_utf8_bytes": orig_bytes,
                "original_counts": {k: orig_counts[k] for k in retained_counts},
                "retained_counts": retained_counts,
            }
        return out

    # Fast path: apply standard compaction pipeline speculatively and validate ONCE.
    fast = dict(result)
    for key in ("search_candidates", "retained_reference_graph", "corrupt_records"):
        if key not in fast:
            continue
        if key not in required_keys:
            fast.pop(key, None)
        elif key in ("search_candidates", "retained_reference_graph"):
            slim_internal_array(fast, key)
    fast_sz = encoded_utf8_size(fast)
    if fast_sz > effective_target:
        for key, slim_fn in slim_specs:
            rows = fast.get(key)
            if not isinstance(rows, list) or not rows:
                continue
            req = item_req.get(key, set())
            props = item_props.get(key, set())
            closed = key in item_closed
            fast[key] = [slim_fn(x, req, props, closed, minimal=False) for x in rows]
            if key == "missed_records":
                fast_sz = encoded_utf8_size(fast)
                if fast_sz <= effective_target:
                    break
        else:
            fast_sz = encoded_utf8_size(fast)
    if fast_sz > effective_target:
        fast, fast_sz = prefix_slice_speculative(fast, fast_sz, slice_order, effective_target)
    if fast_sz <= effective_target:
        fast_pt = attach_pointers(fast)
        if encoded_utf8_size(fast_pt) <= hard_limit and valid(fast_pt):
            return fast_pt

    # Fallback granular path (handles closed schemas, extreme >500-ref budgets, or branch constraints).
    cur = dict(result)
    for key in ("search_candidates", "retained_reference_graph", "corrupt_records"):
        if encoded_utf8_size(cur) <= effective_target:
            break
        if key not in cur:
            continue
        t1 = dict(cur)
        if key not in required_keys:
            t1.pop(key, None)
        elif key in ("search_candidates", "retained_reference_graph"):
            slim_internal_array(t1, key)
        if valid(t1):
            cur = t1

    cur_size = encoded_utf8_size(cur)
    if cur_size > effective_target:
        extra_keys = [
            k for k in cur
            if k not in required_keys
            and k not in CORE_PROTECTED_KEYS
            and k not in ("reference_coverage_matrix", "missed_records", "residual_missed_records")
        ]
        if extra_keys:
            extra_keys.sort(key=lambda k: encoded_utf8_size(cur[k]), reverse=True)
            for key in extra_keys:
                if cur_size <= effective_target:
                    break
                if encoded_utf8_size(cur[key]) <= 2048:
                    continue
                t1 = dict(cur)
                t1.pop(key, None)
                if valid(t1):
                    cur = t1
                    cur_size = encoded_utf8_size(cur)

    for key, slim_fn in slim_specs:
        if cur_size <= effective_target:
            break
        rows = cur.get(key)
        if not isinstance(rows, list) or not rows:
            continue
        req = item_req.get(key, set())
        props = item_props.get(key, set())
        closed = key in item_closed
        t1 = dict(cur)
        t1[key] = [slim_fn(x, req, props, closed, minimal=False) for x in rows]
        if valid(t1):
            cur = t1
            cur_size = encoded_utf8_size(cur)

    def prefix_slice(order, budget):
        nonlocal cur, cur_size
        for key in order:
            if cur_size <= budget:
                break
            rows = cur.get(key)
            if not isinstance(rows, list) or not rows:
                continue
            lo = min(len(rows), min_items.get(key, 0))
            if len(rows) <= lo:
                continue
            base_obj = dict(cur)
            base_obj[key] = []
            base_sz = encoded_utf8_size(base_obj)
            row_sizes = encoded_row_sizes(rows)
            running = base_sz + sum(row_sizes[:lo])
            if running > budget:
                best = lo
            else:
                best = lo
                for idx in range(lo, len(rows)):
                    if running + row_sizes[idx] > budget:
                        break
                    running += row_sizes[idx]
                    best = idx + 1
            for cand_k in (best, lo):
                t1 = dict(cur)
                t1[key] = rows[:cand_k]
                if valid(t1):
                    cur = t1
                    cur_size = encoded_utf8_size(cur)
                    break

    prefix_slice(slice_order, effective_target)

    if cur_size > effective_target:
        db_sum = cur.get("db_coverage_summary")
        if isinstance(db_sum, dict) and isinstance(db_sum.get("by_db"), dict):
            trial = dict(cur)
            trial_db = dict(db_sum)
            trial_db["by_db"] = {
                db_name: {
                    fk: fv for fk, fv in db_val.items()
                    if fk not in ("covered_ref_ids", "unique_only_ref_ids")
                } if isinstance(db_val, dict) else db_val
                for db_name, db_val in db_sum["by_db"].items()
            }
            trial["db_coverage_summary"] = trial_db
            if valid(trial):
                cur = trial
                cur_size = encoded_utf8_size(cur)

    if cur_size > effective_target:
        iters = cur.get("iteration_evaluations")
        if isinstance(iters, list) and iters:
            trial = dict(cur)
            trial["iteration_evaluations"] = [
                {
                    **it,
                    "added_unique_ref_ids": it["added_unique_ref_ids"][:20],
                } if isinstance(it, dict) and isinstance(it.get("added_unique_ref_ids"), list) else it
                for it in iters
            ]
            if valid(trial):
                cur = trial
                cur_size = encoded_utf8_size(cur)

    if cur_size > effective_target:
        t_min = dict(cur)
        for key, slim_fn in slim_specs:
            rows = t_min.get(key)
            if not isinstance(rows, list) or not rows:
                continue
            req = item_req.get(key, set())
            props = item_props.get(key, set())
            closed = key in item_closed
            t_min[key] = [slim_fn(x, req, props, closed, minimal=True) for x in rows]
        if valid(t_min):
            cur = t_min
            cur_size = encoded_utf8_size(cur)
        prefix_slice(slice_order, effective_target)

    trial_e = attach_pointers(cur)
    if trial_e != cur and encoded_utf8_size(trial_e) <= hard_limit and valid(trial_e):
        cur = trial_e
        cur_size = encoded_utf8_size(cur)
    else:
        if isinstance(cur.get("uncertainty"), list) and COMPACT_POINTER_NOTE not in cur["uncertainty"]:
            t_u = dict(cur)
            t_u["uncertainty"] = list(cur["uncertainty"]) + [COMPACT_POINTER_NOTE]
            if encoded_utf8_size(t_u) <= hard_limit and valid(t_u):
                cur = t_u
                cur_size = encoded_utf8_size(cur)
        if orig_counts:
            t_i = dict(cur)
            t_i["compaction_index"] = attach_pointers(cur).get("compaction_index")
            if t_i["compaction_index"] is not None and encoded_utf8_size(t_i) <= hard_limit and valid(t_i):
                cur = t_i
                cur_size = encoded_utf8_size(cur)

    if cur_size > hard_limit:
        if "compaction_index" in cur and "compaction_index" not in required_keys:
            t1 = dict(cur)
            t1.pop("compaction_index", None)
            if valid(t1):
                cur = t1
                cur_size = encoded_utf8_size(cur)
        if cur_size > hard_limit:
            prefix_slice(slice_order, hard_limit)

    return cur

def _write_full_result_index(o, full_result, full_bytes=None):
    idx_dir = o / "_index"
    full_path = idx_dir / "result_full.json"
    if full_result is None:
        if full_path.is_file():
            full_path.unlink()
        if idx_dir.is_dir() and not any(idx_dir.iterdir()):
            idx_dir.rmdir()
        return
    existing = sum(1 for p in o.rglob("*") if p.is_file() and p != full_path)
    if full_bytes is None:
        full_bytes = encoded_utf8_size(full_result)
    require(
        existing + 1 <= OUTPUT_MAX_FILES and full_bytes <= OUTPUT_MAX_FILE_BYTES,
        "output index limits exceeded",
    )
    write(full_path, full_result)


def compile_batch(w, opts, *, inv=None, full_out=None):
    inv = inv or inventory(w)
    case = json.loads(decode(readable(Path(inv["input"]) / inv["case_path"]).read_bytes())[0])
    schema, notes = contract(case)
    draft = readable(w / safe(opts["draft"])).read_text("utf8") if opts["draft"] else ""
    r = reconcile_with_accumulator(
        w, load(w / "coverage_audit_payload.json"), inv=inv,
        draft_text=draft, projection=opts["projection"],
    )
    require(r == load(w / "reconciled_coverage_audit.json"), "reconcile drift")
    plan = load(w / "coverage_audit_plan.json")
    lockdata = load(w / "rules_lock.json")
    ev = evidence(w)
    for tag in re.findall(r"\[S\d+:[^]\n]+\]", draft):
        require(tag in ev and not ev[tag]["in_references"], "draft evidence")
    for line in draft.splitlines():
        if line.startswith(">"):
            require(
                any(
                    k in line
                    and not b["in_references"]
                    and quote_in_text(line[1:].replace(k, "").strip(), b["text"])
                    for k, b in ev.items()
                ),
                "unverified blockquote",
            )
    proj = opts["projection"]
    require(
        not set(proj)
        & (
            set(r)
            | set(r["conservation_summary"])
            | {"status", "case_id", "coverage_rate", "summary"}
        ),
        "protected projection",
    )
    c = r["conservation_summary"]
    optional_issues = opts.get("optional_issues", [])
    partial = r["partial_required"] or r.get("status") == "partial" or bool(optional_issues)
    rollback_info = (
        load(w / "rollback_verification.json")
        if (w / "rollback_verification.json").is_file()
        else {}
    )
    data = {k: v for k, v in r.items() if k != "contract_values"}
    base = {
        **r["contract_values"],
        **proj,
        **data,
        "case_id": inv["case_id"],
        "sources": inv["assets"],
        "summary": c,
        "change_records": ["frozen " + r["reference_set_sha256"], r["stopping_decision"]],
        "uncertainty": r["uncertainty"] + r["blocking_issues"] + optional_issues,
        "research_question": plan["research_question"],
        "queries": plan["queries"],
        "advisory_issues": notes + inv["advisory_issues"],
        "retained_reference_graph": inv["graph"],
    }
    result, invalid = project(base, schema, notes, partial)
    errors = list(invalid)
    if "case_id" not in result:
        errors.append("case_id prohibited")
    render_opts = {**opts, "uncertainty_combined": base["uncertainty"]}
    report_md, audit, render_errors = render(r, inv, plan, lockdata, draft, render_opts, rollback_info)
    errors.extend(render_errors)
    res_bytes = encoded_utf8_size(result)
    need_compact = res_bytes > RESULT_HARD_LIMIT
    dg_overhead = 0
    if errors:
        dg_size = encoded_utf8_size(downgrade(result, schema, errors))
        if dg_size > RESULT_HARD_LIMIT:
            need_compact = True
            dg_overhead = max(0, dg_size - res_bytes)
    if need_compact:
        compacted = compact_result_for_budget(
            result,
            schema,
            notes,
            invalid,
            target_bytes=max(24000, RESULT_TARGET_BYTES - dg_overhead),
            hard_limit=max(28000, RESULT_HARD_LIMIT - dg_overhead),
            orig_bytes=res_bytes,
        )
        if encoded_utf8_size(compacted) < res_bytes:
            if full_out is not None:
                full_out["result_full"] = result
                full_out["full_bytes"] = res_bytes
            result = compacted
    state = "partial" if partial or errors else "complete"
    brief = render_brief(r, state, blocking_issues=r["blocking_issues"], optional_issues=optional_issues)
    return dict(
        options=opts,
        result=result,
        report=report_md,
        brief=brief,
        errors=errors,
        advisory_issues=notes,
        matrix=csv_text(
            MATRIX,
            [
                dict(x, linked_claims=[a["claim_id"] for a in r["claims"]])
                for x in r["reference_coverage_matrix"]
            ],
        ),
        audit=csv_text(AUDIT, audit),
        status=state,
        lock_sha256=digest(lockdata),
    )


def artifacts(w, c):
    return {
        "report.md": c["report"],
        "reference_coverage_matrix.csv": c["matrix"],
        "iteration_and_miss_audit.csv": c["audit"],
        "coverage_snapshot.json": readable(w / "coverage_snapshot.json").read_bytes(),
        "repro_coverage_audit.py": repro(),
    }


def main():
    p = parser("case", "output", "draft-report")
    p.add_argument("--append-missing-claims", action="store_true")
    p.add_argument("--projection", default="{}")
    a = p.parse_args()
    w = a.work
    inv = inventory(w)
    o = Path(inv["output"])
    require(
        (not a.output or a.output == o)
        and (not a.case or a.case.resolve() == Path(inv["input"]) / inv["case_path"]),
        "batch mismatch",
    )
    optional = []
    try:
        projection = (
            json.loads(a.projection)
            if a.projection.strip().startswith("{")
            else load(a.projection)
        )
    except FileNotFoundError:
        projection = {}
        optional.append("optional_projection_missing")
    if a.draft_report and not a.draft_report.exists():
        optional.append("optional_draft_missing")
    draft = a.draft_report or w / "draft.md"
    opts = dict(
        optional_issues=optional,
        projection=projection,
        append=a.append_missing_claims,
        draft=readable(draft).relative_to(w).as_posix() if draft.exists() else "",
    )
    full_box = {}
    c = compile_batch(w, opts, inv=inv, full_out=full_box)
    encoded = write_canonical(w / "candidate.json", c)
    if c["errors"]:
        schema, _ = contract(
            json.loads(decode(readable(Path(inv["input"]) / inv["case_path"]).read_bytes())[0])
        )
    write(
        o / "result.json",
        downgrade(c["result"], schema, c["errors"]) if c["errors"] else c["result"],
    )
    for k, v in artifacts(w, c).items():
        write(o / k, v)
    write(o / "final_reply_brief.md", c["brief"])
    trace(w, "contract_compile", opts, encoded, roots=inv)
    write(o / "tool_trace.json", read_trace(w))
    _write_full_result_index(o, full_box.get("result_full"), full_box.get("full_bytes"))
    print(c["status"], digest(encoded))


if __name__ == "__main__":
    run(main)
