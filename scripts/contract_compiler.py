from coverage_reconciler import *

RESULT_HARD_LIMIT = 72000
RESULT_TARGET_BYTES = 65500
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


DETAIL_ARRAY_KEYS = (
    "residual_missed_records",
    "reference_coverage_matrix",
    "missed_records",
    "search_candidates",
    "retained_reference_graph",
    "corrupt_records",
)


def _clip_str(val, limit, min_floor=24):
    if not isinstance(val, str):
        return val
    s = val.strip()
    cap = max(min_floor, limit)
    if len(s) <= cap:
        return s
    return s[:cap].rstrip()


def _slim_miss_row(row, req_keys, allowed_keys, closed, minimal=False):
    if not isinstance(row, dict):
        return row
    keep = (
        ("canonical_ref_id", "iteration_id", "miss_category", "query_id", "source_db", "evidence_anchor")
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
    for idk in ("doi", "pmid", "pmcid", "arxiv_id", "openalex_id"):
        val = row.get(idk)
        if isinstance(val, str) and val:
            out[idk] = val
    eq = row.get("evidence_quote")
    if isinstance(eq, str) and eq.strip():
        out["evidence_quote"] = _clip_str(eq, 56 if minimal else 96, min_floor=24)
    expl = row.get("residual_explanation")
    if isinstance(expl, str) and expl.strip():
        out["residual_explanation"] = _clip_str(expl, 64 if minimal else 110, min_floor=24)
    anom = row.get("identifier_anomaly")
    if isinstance(anom, dict):
        compact_anom = {}
        for ak in ("errors", "suspects", "reference"):
            if anom.get(ak):
                compact_anom[ak] = anom[ak]
        if compact_anom:
            out["identifier_anomaly"] = compact_anom
    ae = row.get("attribution_evidence")
    if isinstance(ae, dict) and ae:
        compact_ae = {}
        for ak in ("excluded_terms", "missing_groups", "published_date", "indexed_date", "faults", "query_anchor"):
            if ae.get(ak) not in ("", [], None):
                compact_ae[ak] = ae[ak]
        for bk in ("broad_match", "narrow_match"):
            if bk in ae:
                compact_ae[bk] = ae[bk]
        if not minimal and isinstance(ae.get("query"), str) and ae["query"].strip():
            compact_ae["query"] = _clip_str(ae["query"], 72, min_floor=24)
        if isinstance(ae.get("query_quote"), str) and ae["query_quote"].strip():
            compact_ae["query_quote"] = _clip_str(ae["query_quote"], 40 if minimal else 56, min_floor=24)
        if not compact_ae:
            for ak, av in ae.items():
                if av not in ("", [], {}, None) and ak not in ("offline_record_counts", "term_locations"):
                    compact_ae[ak] = av[:64] if isinstance(av, str) else av
                    if len(compact_ae) >= 3:
                        break
        if compact_ae:
            out["attribution_evidence"] = compact_ae
    return _finalize_item(out, row, req_keys, allowed_keys, closed)


def _slim_matrix_row(row, req_keys, allowed_keys, closed, minimal=False):
    if not isinstance(row, dict):
        return row
    keep = (
        (
            "canonical_ref_id",
            "availability_status",
            "excluded_from_active_denominator",
            "baseline_hit_status",
            "final_hit_status",
            "final_match_tier",
            "evidence_anchor",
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
    for opt_k in ("retracted_flag", "matched_iteration_id", "miss_category"):
        val = row.get(opt_k)
        if val not in ("", [], None, False):
            out[opt_k] = val
    title = row.get("title")
    if isinstance(title, str) and title.strip():
        out["title"] = _clip_str(title, 80 if minimal else 128, min_floor=24)
    for idk in ("doi", "pmid", "pmcid", "arxiv_id", "openalex_id"):
        val = row.get(idk)
        if isinstance(val, str) and val:
            out[idk] = val
    eq = row.get("evidence_quote")
    if isinstance(eq, str) and eq.strip():
        out["evidence_quote"] = _clip_str(eq, 48 if minimal else 80, min_floor=24)
    if not minimal and isinstance(row.get("matches"), list) and row["matches"]:
        out["matches"] = [
            {
                mk: mv
                for mk, mv in m.items()
                if mk in ("iteration_id", "source_db", "tier", "search_raw_id") and mv not in ("", None)
            }
            for m in row["matches"][:2]
            if isinstance(m, dict)
        ]
    return _finalize_item(out, row, req_keys, allowed_keys, closed)


def _slim_candidate_row(row, req_keys, allowed_keys, closed, minimal=False):
    if not isinstance(row, dict):
        return row
    keep = (
        "canonical_id",
        "raw_id",
        "source_db",
        "iteration_id",
        "query_id",
        "doi",
        "pmid",
        "pmcid",
        "arxiv_id",
        "openalex_id",
        "published_year",
        "screening_reason",
        "evidence_anchor",
    )
    out = {k: row[k] for k in keep if k in row and row[k] not in ("", None)}
    if isinstance(row.get("matched_refs"), list) and row["matched_refs"]:
        out["matched_refs"] = row["matched_refs"][:5]
    if isinstance(row.get("search_iteration_ids"), list) and row["search_iteration_ids"]:
        out["search_iteration_ids"] = row["search_iteration_ids"][:4]
    if isinstance(row.get("title"), str) and row["title"].strip():
        out["title"] = _clip_str(row["title"], 72 if minimal else 110, min_floor=24)
    if isinstance(row.get("evidence_quote"), str) and row["evidence_quote"].strip():
        out["evidence_quote"] = _clip_str(row["evidence_quote"], 48 if minimal else 72, min_floor=24)
    return _finalize_item(out, row, req_keys, allowed_keys, closed)


def _slim_graph_item(item, req_keys, allowed_keys, closed, minimal=False):
    if not isinstance(item, dict):
        return item
    keep = ("id", "canonical_ref_id", "source", "target", "relation", "is_seed", "role", "doi", "pmid", "arxiv_id", "evidence_anchor")
    out = {k: item[k] for k in keep if k in item and item[k] not in ("", None)}
    if isinstance(item.get("evidence_quote"), str) and item["evidence_quote"].strip():
        out["evidence_quote"] = _clip_str(item["evidence_quote"], 40 if minimal else 64, min_floor=24)
    return _finalize_item(out, item, req_keys, allowed_keys, closed)


def _slim_corrupt_row(row, req_keys, allowed_keys, closed, minimal=False):
    if not isinstance(row, dict):
        return row
    keep = ("raw_id", "asset_id", "source_role", "corrupt", "iteration_id", "source_db", "doi", "pmid", "arxiv_id", "evidence_anchor", "issues")
    out = {k: row[k] for k in keep if k in row and row[k] not in ("", None, [])}
    if isinstance(row.get("title"), str) and row["title"].strip():
        out["title"] = _clip_str(row["title"], 72 if minimal else 96, min_floor=24)
    if isinstance(row.get("evidence_quote"), str) and row["evidence_quote"].strip():
        out["evidence_quote"] = _clip_str(row["evidence_quote"], 40 if minimal else 64, min_floor=24)
    return _finalize_item(out, row, req_keys, allowed_keys, closed)


def _spread_order(indices):
    n = len(indices)
    if n <= 2:
        return list(indices)
    out = [indices[0], indices[-1]]
    used = {0, n - 1}
    step = n / 2.0
    while len(out) < n:
        pos = step / 2.0
        added = False
        while pos < n:
            i = int(pos)
            if i not in used:
                used.add(i)
                out.append(indices[i])
                added = True
            pos += step
        if not added:
            for i in range(n):
                if i not in used:
                    used.add(i)
                    out.append(indices[i])
                    break
        step /= 2.0
    return out


def _round_robin_buckets(buckets_dict):
    if not buckets_dict:
        return []
    ordered_keys = sorted(buckets_dict)
    queues = [_spread_order(buckets_dict[k]) for k in ordered_keys]
    out = []
    pos = 0
    while True:
        progressed = False
        for q in queues:
            if pos < len(q):
                out.append(q[pos])
                progressed = True
        if not progressed:
            break
        pos += 1
    return out


def _stratified_order(key, rows, residual_ids):
    n = len(rows)
    if n <= 1:
        return list(range(n))
    if key == "reference_coverage_matrix":
        t1, t2, t3 = {}, {}, {}
        for idx, r in enumerate(rows):
            if not isinstance(r, dict):
                t3.setdefault(("other",), []).append(idx)
                continue
            cid = r.get("canonical_ref_id", "")
            fstat = r.get("final_hit_status", "")
            bstat = r.get("baseline_hit_status", "")
            avail = r.get("availability_status", "")
            excl = bool(r.get("excluded_from_active_denominator") or r.get("retracted_flag"))
            if cid in residual_ids or (fstat and fstat != "hit") or excl or avail == "unavailable_fulltext":
                sk = (str(fstat), str(r.get("miss_category") or ""), str(avail), str(excl))
                t1.setdefault(sk, []).append(idx)
            elif bstat and bstat != "hit":
                sk = (str(r.get("miss_category") or ""), str(r.get("matched_iteration_id") or ""), str(r.get("final_match_tier") or ""))
                t2.setdefault(sk, []).append(idx)
            else:
                sk = (str(r.get("final_match_tier") or ""), str(avail))
                t3.setdefault(sk, []).append(idx)
        o1 = _round_robin_buckets(t1)
        o2 = _round_robin_buckets(t2)
        o3 = _round_robin_buckets(t3)
        # Seed top 2 from each non-empty tier first so even small K covers all outcomes, then drain T1 -> T2 -> T3.
        seed = []
        seen = set()
        for lst in (o1[:2], o2[:2], o3[:2]):
            for idx in lst:
                if idx not in seen:
                    seen.add(idx)
                    seed.append(idx)
        for lst in (o1, o2, o3):
            for idx in lst:
                if idx not in seen:
                    seen.add(idx)
                    seed.append(idx)
        return seed

    if key in ("missed_records", "residual_missed_records"):
        high, rest = {}, {}
        for idx, r in enumerate(rows):
            if not isinstance(r, dict):
                rest.setdefault(("other",), []).append(idx)
                continue
            ae = as_dict(r.get("attribution_evidence"))
            anom = as_dict(r.get("identifier_anomaly"))
            salient = bool(
                r.get("canonical_ref_id") in residual_ids
                or ae.get("excluded_terms")
                or ae.get("missing_groups")
                or ae.get("faults")
                or anom.get("errors")
            )
            sk = (str(r.get("miss_category") or ""), str(r.get("source_db") or ""), str(r.get("iteration_id") or ""))
            (high if salient else rest).setdefault(sk, []).append(idx)
        # Interleave high-salience strata and regular strata while guaranteeing all strata appear early
        return _round_robin_buckets(high) + _round_robin_buckets(rest)

    if key == "search_candidates":
        buckets = {}
        for idx, r in enumerate(rows):
            if not isinstance(r, dict):
                buckets.setdefault(("other",), []).append(idx)
                continue
            matched = bool(r.get("matched_refs"))
            sk = (0 if matched else 1, str(r.get("source_db") or ""), str(r.get("iteration_id") or ""))
            buckets.setdefault(sk, []).append(idx)
        return _round_robin_buckets(buckets)

    if key == "retained_reference_graph":
        seeds, rest = {}, {}
        for idx, r in enumerate(rows):
            if not isinstance(r, dict):
                rest.setdefault(("other",), []).append(idx)
                continue
            is_seed = bool(r.get("is_seed") or r.get("role") == "seed")
            sk = (str(r.get("relation") or ""), str(r.get("source") or ""))
            (seeds if is_seed else rest).setdefault(sk, []).append(idx)
        return _round_robin_buckets(seeds) + _round_robin_buckets(rest)

    buckets = {}
    for idx, r in enumerate(rows):
        sk = (str(as_dict(r).get("source_role") or ""), str(as_dict(r).get("asset_id") or ""))
        buckets.setdefault(sk, []).append(idx)
    return _round_robin_buckets(buckets)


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
    residual_ids = {
        r.get("canonical_ref_id")
        for r in as_list(result.get("residual_missed_records"))
        if isinstance(r, dict) and r.get("canonical_ref_id")
    }
    effective_target = max(16000, target_bytes - 500)

    def valid(cand):
        return validate_against_contract(cand, schema, notes) == baseline_errors

    slim_fn_map = {
        "residual_missed_records": _slim_miss_row,
        "reference_coverage_matrix": _slim_matrix_row,
        "missed_records": _slim_miss_row,
        "search_candidates": _slim_candidate_row,
        "retained_reference_graph": _slim_graph_item,
        "corrupt_records": _slim_corrupt_row,
    }

    def attach_pointers(obj):
        tracked = (
            "search_candidates",
            "retained_reference_graph",
            "corrupt_records",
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
                "sampling_strategy": "stratified_salience",
                "full_result_path": "_index/result_full.json",
                "matrix_csv_path": "reference_coverage_matrix.csv",
                "audit_csv_path": "iteration_and_miss_audit.csv",
                "snapshot_path": "coverage_snapshot.json",
                "original_utf8_bytes": orig_bytes,
                "original_counts": {k: orig_counts[k] for k in retained_counts},
                "retained_counts": retained_counts,
            }
        return out

    def prepare_base(minimal=False, trim_summaries=False):
        base = dict(result)
        if trim_summaries:
            db_sum = base.get("db_coverage_summary")
            if isinstance(db_sum, dict) and isinstance(db_sum.get("by_db"), dict):
                t_db = dict(db_sum)
                t_db["by_db"] = {
                    db_name: {
                        fk: (fv[:12] if fk in ("covered_ref_ids", "unique_only_ref_ids") and isinstance(fv, list) else fv)
                        for fk, fv in db_val.items()
                    } if isinstance(db_val, dict) else db_val
                    for db_name, db_val in db_sum["by_db"].items()
                }
                base["db_coverage_summary"] = t_db
            iters = base.get("iteration_evaluations")
            if isinstance(iters, list) and iters:
                base["iteration_evaluations"] = [
                    {
                        **it,
                        **({"added_unique_ref_ids": it["added_unique_ref_ids"][:15]} if isinstance(it.get("added_unique_ref_ids"), list) else {}),
                        **({"hit_ref_ids": it["hit_ref_ids"][:15]} if isinstance(it.get("hit_ref_ids"), list) else {}),
                    } if isinstance(it, dict) else it
                    for it in iters
                ]
        extra_keys = [
            k for k in base
            if k not in required_keys
            and k not in CORE_PROTECTED_KEYS
            and k not in DETAIL_ARRAY_KEYS
        ]
        for ek in sorted(extra_keys, key=lambda k: encoded_utf8_size(base[k]), reverse=True):
            if encoded_utf8_size(base[ek]) > 2048:
                cand_rm = dict(base)
                cand_rm.pop(ek, None)
                if valid(cand_rm):
                    base = cand_rm

        slimmed = {}
        orders = {}
        for k in DETAIL_ARRAY_KEYS:
            rows = base.get(k)
            if not isinstance(rows, list) or not rows:
                continue
            req = item_req.get(k, set())
            props = item_props.get(k, set())
            closed = k in item_closed
            fn = slim_fn_map[k]
            slimmed[k] = [fn(r, req, props, closed, minimal=minimal) for r in rows]
            orders[k] = _stratified_order(k, rows, residual_ids)
        return base, slimmed, orders

    def assemble_with_counts(base, slimmed, orders, counts_map):
        out = dict(base)
        for k, srows in slimmed.items():
            cnt = counts_map[k]
            chosen_idx = sorted(orders[k][:cnt])
            out[k] = [srows[idx] for idx in chosen_idx]
        return out

    def allocate_stratified(base, slimmed, orders, budget, min_floor_default=3):
        if not slimmed:
            return dict(base), {}
        shell = dict(base)
        for k in slimmed:
            shell[k] = []
        if "compaction_index" not in required_keys and any(
            isinstance(schema.get("properties"), dict) and schema.get("additionalProperties") is False
            for _ in (1,)
        ):
            shell_sz = encoded_utf8_size(shell) + 160
        else:
            shell_sz = encoded_utf8_size(attach_pointers(shell))
        avail = max(0, budget - shell_sz)

        row_sizes_sal = {}
        prefix_bytes = {}
        floors = {}
        for k, srows in slimmed.items():
            sal_rows = [srows[idx] for idx in orders[k]]
            rs = encoded_row_sizes(sal_rows)
            row_sizes_sal[k] = rs
            pb = [0]
            acc_b = 0
            for sz in rs:
                acc_b += sz
                pb.append(acc_b)
            prefix_bytes[k] = pb
            floors[k] = min(len(srows), max(min_items.get(k, 0), min_floor_default))

        def max_k_for_bytes(k, byte_cap, lo):
            pb = prefix_bytes[k]
            best = lo
            for idx in range(lo, len(pb)):
                if pb[idx] <= byte_cap:
                    best = idx
                else:
                    break
            return best

        counts = dict(floors)
        used_floor = sum(prefix_bytes[k][floors[k]] for k in slimmed)
        rem = max(0, avail - used_floor)

        # Priority 1: preserve residual_missed_records, retained_reference_graph, corrupt_records as fully as possible
        prio_caps = {
            "residual_missed_records": 0.45,
            "retained_reference_graph": 0.10,
            "corrupt_records": 0.10,
        }
        for k, cap_frac in prio_caps.items():
            if k not in slimmed:
                continue
            fl = counts[k]
            fl_b = prefix_bytes[k][fl]
            cap_b = fl_b + int(rem * cap_frac)
            best = max_k_for_bytes(k, min(cap_b, prefix_bytes[k][-1]), fl)
            extra_used = max(0, prefix_bytes[k][best] - fl_b)
            counts[k] = best
            rem = max(0, rem - extra_used)

        # Priority 2: water-filling fair-share across large detail arrays (never zeroing any!)
        weights = {
            "reference_coverage_matrix": 0.42,
            "missed_records": 0.35,
            "search_candidates": 0.23,
        }
        active = [k for k in ("reference_coverage_matrix", "missed_records", "search_candidates") if k in slimmed]
        while active and rem > 0:
            w_sum = sum(weights[k] for k in active)
            progressed = False
            next_active = []
            spent_round = 0
            for k in active:
                cur_k = counts[k]
                cur_b = prefix_bytes[k][cur_k]
                share = int(rem * (weights[k] / w_sum))
                best = max_k_for_bytes(k, cur_b + share, cur_k)
                if best > cur_k:
                    progressed = True
                spent_round += max(0, prefix_bytes[k][best] - cur_b)
                counts[k] = best
                if best < len(slimmed[k]):
                    next_active.append(k)
            rem = max(0, rem - spent_round)
            active = next_active
            if not progressed:
                break

        # Top up any remaining bytes round-robin across unsaturated arrays
        if rem > 0:
            unsat = [k for k in slimmed if counts[k] < len(slimmed[k])]
            while unsat and rem > 0:
                changed = False
                still = []
                for k in unsat:
                    cur_k = counts[k]
                    if cur_k < len(slimmed[k]):
                        step_cost = row_sizes_sal[k][cur_k]
                        if step_cost <= rem:
                            counts[k] = cur_k + 1
                            rem -= step_cost
                            changed = True
                    if counts[k] < len(slimmed[k]):
                        still.append(k)
                unsat = still
                if not changed:
                    break

        cand = assemble_with_counts(base, slimmed, orders, counts)
        return cand, counts

    # Try pass 1: minimal=False, full summaries
    best_cand = None
    best_counts = None
    for minimal, trim_sum, floor_def in (
        (False, orig_bytes > 150000, 3),
        (False, True, 3),
        (True, True, 2),
        (True, True, 1),
    ):
        base, slimmed, orders = prepare_base(minimal=minimal, trim_summaries=trim_sum)
        full_slim = assemble_with_counts(base, slimmed, orders, {k: len(v) for k, v in slimmed.items()})
        if encoded_utf8_size(full_slim) <= effective_target and valid(full_slim):
            best_cand = full_slim
            best_counts = {k: len(v) for k, v in slimmed.items()}
            break
        cand, counts = allocate_stratified(base, slimmed, orders, effective_target, min_floor_default=floor_def)
        if valid(cand):
            best_cand = cand
            best_counts = counts
            if encoded_utf8_size(cand) <= effective_target:
                break
        elif best_cand is None:
            best_cand = cand
            best_counts = counts

    cur = best_cand if best_cand is not None else dict(result)
    # Recompute orders/slimmed matching the winning pass if safety trim is needed
    cur_size = encoded_utf8_size(cur)

    # Attach pointers & compaction_index if schema-valid and within hard_limit
    trial_e = attach_pointers(cur)
    if encoded_utf8_size(trial_e) <= hard_limit and valid(trial_e):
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

    # Final hard-limit safety trim: never drop any non-empty array to 0 unless physically forced
    while cur_size > hard_limit:
        candidates_k = [
            k for k in DETAIL_ARRAY_KEYS
            if isinstance(cur.get(k), list) and len(cur[k]) > max(min_items.get(k, 0), 1)
        ]
        if not candidates_k:
            candidates_k = [
                k for k in DETAIL_ARRAY_KEYS
                if isinstance(cur.get(k), list) and len(cur[k]) > min_items.get(k, 0)
            ]
        if not candidates_k:
            if "compaction_index" in cur and "compaction_index" not in required_keys:
                t1 = dict(cur)
                t1.pop("compaction_index", None)
                if valid(t1):
                    cur = t1
                    cur_size = encoded_utf8_size(cur)
                    continue
            break
        k_drop = max(candidates_k, key=lambda k: encoded_utf8_size(cur[k]))
        t1 = dict(cur)
        t1[k_drop] = list(cur[k_drop][:-1])
        if valid(t1):
            cur = t1
            if isinstance(cur.get("compaction_index"), dict):
                rc = as_dict(cur["compaction_index"].get("retained_counts"))
                if k_drop in rc:
                    rc[k_drop] = len(cur[k_drop])
            cur_size = encoded_utf8_size(cur)
        else:
            break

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
    ext_map = (inv.get("scan_scope") or {}).get("ext_controls") or {}
    case_rel_eff = ext_map.get(inv["case_path"], inv["case_path"])
    case = json.loads(decode(readable((Path(inv["input"]) / case_rel_eff).resolve() if inv["case_path"] in ext_map else Path(inv["input"]) / inv["case_path"]).read_bytes())[0])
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
    ext_map = (inv.get("scan_scope") or {}).get("ext_controls") or {}
    case_path_eff = (Path(inv["input"]) / ext_map[inv["case_path"]]).resolve() if inv["case_path"] in ext_map else (Path(inv["input"]) / inv["case_path"])
    require(
        (not a.output or a.output == o)
        and (not a.case or a.case.resolve() == case_path_eff),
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
            json.loads(decode(readable(case_path_eff).read_bytes())[0])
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
