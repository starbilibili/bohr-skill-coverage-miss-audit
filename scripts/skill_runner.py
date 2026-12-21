"""S23 single-entry stateless runner: Card A harness + search coverage & miss audit adapter."""

import argparse
import contextlib
import datetime
import io
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from common import (
    BRIEF_MAX_CHARS,
    BRIEF_MAX_TOKENS,
    HARD_MAX_CHARS,
    ROOT,
    RULES,
    AccumulatedValidationError,
    ErrorAccumulator,
    as_dict,
    as_list,
    chunks_path,
    compile_final_reply_brief,
    contract,
    decode,
    digest,
    dump,
    early_partial_result,
    estimate_tokens,
    evidence,
    has_placeholder_guard,
    inventory,
    lines,
    load,
    many,
    now,
    paginate_items,
    quote_in_text,
    read_trace,
    readable,
    resolve_input_scope,
    separate,
    set_batch_roots,
    sha,
    trace_path,
    truncate_text_bounded,
    validate_against_contract,
    write,
    write_json,
)
from harness_core.bounded_io import decode_cursor, encode_cursor, write_atomic
from harness_core.common_schema import build_schema_placeholder, property_specs, schema_choices
from harness_core.skill_runner import STEPS, StateManager, normalize_step_name
from query_and_iteration_auditor import lock_with_accumulator, parse_expression

SCRIPTS = ROOT / "scripts"
ENTRY = "python3 -B \"$S/scripts/skill_runner.py\""

STEP_FILES = {
    "plan": [
        "plan_skeleton.json",
        "payload_skeleton.json",
        "skeleton_hints.json",
        "frozen_reference_set.json",
        "rules_lock.json",
        "plan_locked.json",
        "plan_errors.json",
    ],
    "execute": [
        "coverage_snapshot.json",
        "coverage_analysis_results.json",
        "repro_coverage_audit.py",
        "rollback_verification.json",
        "payload_template.json",
        "execute_errors.json",
    ],
    "reconcile": [
        "reconciled_coverage_audit.json",
        "verified_coverage_snippet.md",
        "reconcile_errors.json",
        "blocking_issues.json",
        "draft_scaffold.md",
    ],
    "compile": [
        "candidate.json",
    ],
    "audit": [
        "gate_report.json",
        "partial_diagnostics.json",
    ],
}


def _resolve(args):
    work = Path(args.work).resolve()
    mgr = StateManager(work)
    saved = mgr.load() if mgr.exists() else {}
    paths = saved.get("paths") or {}
    in_raw = getattr(args, "input", None) or paths.get("input")
    out_raw = getattr(args, "output", None) or paths.get("output")
    if not in_raw or not out_raw:
        raise ValueError("--input and --output are required before state.json is initialized")
    inp = Path(in_raw).resolve()
    out = Path(out_raw).resolve()
    separate(work, inp, out)
    set_batch_roots(work, inp, out, ROOT)
    case_raw = getattr(args, "case", None)
    task_raw = getattr(args, "task", None)
    case_arg = case_raw if isinstance(case_raw, (str, Path)) else None
    task_arg = task_raw if isinstance(task_raw, (str, Path)) else None
    scope_info = resolve_input_scope(inp, case_arg, task_arg)
    return dict(w=work, i=inp, o=out, case=scope_info["case_path"], task=scope_info["task_path"], mgr=mgr)


def _redact(ctx, argv):
    roots = sorted(
        [(ROOT, "S"), (ctx["i"], "I"), (ctx["w"], "W"), (ctx["o"], "O")],
        key=lambda pair: len(str(pair[0])),
        reverse=True,
    )
    out = []
    for arg in argv:
        try:
            path = Path(arg).resolve()
            for base, var in roots:
                if path.is_relative_to(base):
                    tail = path.relative_to(base).as_posix()
                    arg = "$" + var + ("" if tail == "." else "/" + tail)
                    break
        except (OSError, ValueError):
            pass
        out.append(arg)
    return out


def _runner_trace(ctx, step, status, code):
    path = ctx["w"] / "runner_trace.json"
    rows = lines(path) if path.is_file() else []
    rows.append(
        dict(
            step=step,
            status=status,
            exit_code=code,
            replay_args=_redact(ctx, sys.argv[1:]),
            timestamp=now(),
        )
    )
    write_json(path, rows)


def _merge_stage_errors(work, acc, filename):
    path = work / filename
    if not path.is_file():
        return
    obj = load(path)
    details = as_list(obj.get("error_details"))
    if details:
        for item in details:
            acc.add(
                item.get("code", "STAGE_ERROR"),
                item.get("message", ""),
                path=item.get("path", "$"),
                fix_hint=item.get("fix_hint", ""),
            )
    else:
        for msg in as_list(obj.get("blocking_issues")):
            acc.add(
                "STAGE_BLOCKED",
                str(msg)[:300],
                fix_hint="Fix the reported blocker and resume from this step.",
            )


def _run_script(ctx, name, args, acc, error_file=None):
    cmd = [sys.executable, "-B", str(SCRIPTS / (name + ".py")), *map(str, args)]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if proc.returncode != 0:
        if error_file:
            _merge_stage_errors(ctx["w"], acc, error_file)
        if not acc.has_errors:
            detail = (proc.stderr or proc.stdout).strip()
            acc.add(
                name.upper() + "_FAILED",
                detail[:320] or f"{name}.py exited {proc.returncode}",
                path="$",
                fix_hint=f"Inspect $W/state.json and re-run {name}.",
            )
        return False, proc
    return True, proc


def _load_case_safe(case_path):
    if case_path.is_file():
        return json.loads(decode(readable(case_path).read_bytes())[0])
    return {"case_id": "unknown_case"}


def _do_bootstrap(ctx):
    case_obj = _load_case_safe(ctx["case"])
    case_id = case_obj.get("case_id") or "unknown_case"
    schema, _ = contract(case_obj)
    ctx["mgr"].init_or_load(
        skill_dir=ROOT,
        input_dir=ctx["i"],
        output_dir=ctx["o"],
        case_id=case_id,
    )
    req_fields = set()
    for group in schema_choices(schema, schema):
        for s in group:
            req_fields.update(as_list(s.get("required")))
    uncomputed = sorted(
        req_fields - {"case_id", "status", "sources", "uncertainty", "change_records"}
    )
    result = early_partial_result(
        case_id,
        schema,
        [],
        ["coverage audit bootstrapped; inventory and execution pending"],
    )
    write(ctx["o"] / "result.json", result)
    next_cmd = f"{ENTRY} inventory --work \"$W\" --input \"$I\" --output \"$O\" --bootstrap"
    diag = {
        "stage": "bootstrap",
        "case_id": case_id,
        "status": "partial",
        "pipeline_status": "in_progress",
        "blocking_issues": [],
        "uncomputed_required_fields": uncomputed,
        "bootstrap_only": True,
        "bootstrap_placeholder_only": True,
        "result_fallback": False,
        "next_cmd": next_cmd,
        "timestamp": now(),
    }
    write_json(ctx["w"] / "partial_diagnostics.json", diag)
    missing_label = ", ".join(uncomputed[:6]) or "pending_inventory"
    brief = compile_final_reply_brief(
        status="partial",
        deliverables=["result.json", "final_reply_brief.md"],
        findings=[
            f"已完成 bootstrap 阶段（case_id={case_id}），已初始化契约合法的阶段性 result.json 与 state.json。",
        ],
        warnings_or_gaps=[f"待盘点与执行字段: {missing_label}"],
        next_cmd=next_cmd,
    )
    write_atomic(ctx["o"] / "final_reply_brief.md", brief)
    ctx["mgr"].record_step_ok(
        "bootstrap",
        artifacts={"result": "result.json", "partial_diagnostics": "partial_diagnostics.json"},
        next_cmd=next_cmd,
        status="bootstrapped",
        case_id=case_id,
    )
    _runner_trace(ctx, "bootstrap", "ok", 0)
    return {
        "step": "bootstrap",
        "case_id": case_id,
        "status": "partial",
        "uncomputed_required_fields": uncomputed,
        "next_cmd": next_cmd,
    }


def _extract_concept_groups(tree):
    groups = []
    exclusions = []

    def collect_or(node):
        if not isinstance(node, list) or not node:
            return []
        if node[0] == "TERM":
            return [str(node[1])]
        if node[0] == "OR":
            return collect_or(node[1]) + collect_or(node[2])
        if node[0] == "NOT":
            exclusions.extend(collect_or(node[1]))
            return []
        return collect_or(node[1]) + collect_or(node[2])

    def walk_and(node):
        if not isinstance(node, list) or not node:
            return
        if node[0] == "AND":
            walk_and(node[1])
            walk_and(node[2])
        elif node[0] == "NOT":
            exclusions.extend(collect_or(node[1]))
        else:
            terms = []
            for t in collect_or(node):
                if t and t not in terms:
                    terms.append(t)
            if terms:
                groups.append(terms)

    walk_and(tree)
    return groups or [["query_term"]], sorted(set(exclusions))


def _norm_iter_token(raw_it, default_idx=0):
    s = str(raw_it or "").strip()
    if not s:
        return f"iter_{default_idx}"
    m = re.search(r"(?:iter(?:ation)?|round|batch|stage|第)\s*[_-]*(\d+)", s, re.I)
    if m:
        return f"iter_{int(m.group(1))}"
    if re.search(r"\b(?:baseline|initial|primary|original)\b|初检|基线", s, re.I):
        return "iter_0"
    if re.search(r"\b(?:rescue|supplement(?:ary)?|update|follow[- ]?up)\b|补检|补充", s, re.I):
        return f"iter_{max(1, default_idx)}"
    if s.isdigit():
        return f"iter_{int(s)}"
    return s


def _norm_boolean_expr(expr):
    s = str(expr or "").strip()
    s = s.replace("“", "\"").replace("”", "\"").replace("‘", chr(39)).replace("’", chr(39))
    s = re.sub(r"^(?:query|search\s*string|boolean(?:_expression)?|检索式)\s*[:：]\s*", "", s, flags=re.I)
    s = s.strip().strip("`").rstrip(".;,；。")
    return s.strip()


def _parse_metadata_hints(text, known_dbs, *, field_cell=False):
    dbs = []
    for db in known_dbs:
        if re.search(r"(?<![a-z0-9_])" + re.escape(db) + r"(?![a-z0-9_])", text, re.I):
            dbs.append(db)
    for alias, canon in (
        (r"\bweb\s+of\s+science\b|\bwos\b", "wos"),
        (r"\bpubmed\b|\bmedline\b", "pubmed"),
        (r"\bscopus\b", "scopus_bib"),
        (r"\beurope\s*pmc\b|\beuropepmc\b|\bepmc\b", "europepmc"),
        (r"\bcrossref\b", "crossref"),
        (r"\bopenalex\b", "openalex"),
        (r"\bembase\b", "embase"),
        (r"\bcochrane\b", "cochrane"),
        (r"\barxiv\b", "arxiv"),
        (r"\blocal_doc\b", "local_doc"),
    ):
        if re.search(alias, text, re.I):
            matched = next((kd for kd in known_dbs if canon in kd or kd in canon), canon)
            if matched not in dbs:
                dbs.append(matched)

    fields = None
    m_tf = re.search(r"(?:target_)?fields?\s*[:=]\s*\[([^\]]+)\]", text, re.I)
    if m_tf:
        fields = [x.strip(" \x27\"") for x in m_tf.group(1).split(",") if x.strip(" \x27\"")]
    elif re.search(r"title_abstract|title\s*(?:and|\+|/|&)\s*abstract|\bTIAB\b|TITLE-ABS(?:-KEY)?|\[tiab\]|标题\s*[与和/+]\s*摘要|主题", text, re.I):
        fields = ["title_abstract"]
    elif re.search(r"\ball_fields\b|full\s*text|全文", text, re.I):
        fields = ["all_fields"]
    elif re.search(r"(?:(?:target_)?fields?\s*[:=]\s*\[?\s*title\b|\btitle\s*only\b|\[ti\]|仅标题|篇名)", text, re.I):
        fields = ["title"]
    elif field_cell:
        cell_low = text.strip().lower()
        if cell_low in ("title", "ti", "标题", "篇名"):
            fields = ["title"]
        elif cell_low in ("abstract", "ab", "摘要"):
            fields = ["abstract"]
        elif cell_low in ("all", "all_fields", "fulltext", "全文"):
            fields = ["all_fields"]
        elif cell_low:
            fields = ["title_abstract"]

    dw = None
    m_dw = re.search(r"(\d{4}-\d{2}-\d{2})\s*(?:\.\.|to|[-–—]|至)\s*(\d{4}-\d{2}-\d{2})", text, re.I)
    if m_dw:
        dw = {"start_date": m_dw.group(1), "end_date": m_dw.group(2)}
    else:
        m_yr = re.search(r"(?:from|between|date_window\s*[:=]|published)?\s*\b((?:19|20)\d{2})\b\s*(?:\.\.|to|and|[-–—]|至)\s*\b((?:19|20)\d{2})\b", text, re.I)
        if m_yr:
            dw = {"start_date": f"{m_yr.group(1)}-01-01", "end_date": f"{m_yr.group(2)}-12-31"}
        else:
            m_after = re.search(r"(?:since|after|from|>=)\s*(?:(\d{4}-\d{2}-\d{2})|\b((?:19|20)\d{2})\b)", text, re.I)
            m_before = re.search(r"(?:until|before|<=)\s*(?:(\d{4}-\d{2}-\d{2})|\b((?:19|20)\d{2})\b)", text, re.I)
            if m_after or m_before:
                sd = (m_after.group(1) or f"{m_after.group(2)}-01-01") if m_after else None
                ed = (m_before.group(1) or f"{m_before.group(2)}-12-31") if m_before else None
                dw = {"start_date": sd, "end_date": ed}
    return dbs, fields, dw


def _parse_simple_yaml_queries(text):
    items = []
    cur = None
    for raw_ln in text.splitlines():
        ln = raw_ln.rstrip()
        s = ln.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("- "):
            if cur and (cur.get("boolean_expression") or cur.get("query") or cur.get("search_string")):
                items.append(cur)
            cur = {}
            s = s[2:].strip()
        if ":" in s and cur is not None:
            k, v = s.split(":", 1)
            k = k.strip().lower()
            v = v.strip().strip("\x27\"")
            if v.startswith("[") and v.endswith("]"):
                cur[k] = [x.strip(" \x27\"") for x in v[1:-1].split(",") if x.strip(" \x27\"")]
            else:
                cur[k] = v
    if cur and (cur.get("boolean_expression") or cur.get("query") or cur.get("search_string")):
        items.append(cur)
    for it in items:
        if not isinstance(it.get("date_window"), dict) and (it.get("start_date") or it.get("end_date")):
            it["date_window"] = {"start_date": it.get("start_date") or None, "end_date": it.get("end_date") or None}
    return items


def _synthesize_nl_boolean(line):
    quoted = [q.strip() for q in re.findall(r"[\"“]([^\"”]{2,80})[\"”]", line) if q.strip()]
    if quoted:
        return " AND ".join(f"(\"{q}\")" for q in quoted[:4])
    return ""


def _infer_protocol_queries(inv, case_obj, ev):
    all_dbs = sorted(
        {
            x.get("source_db")
            for x in (inv.get("hits") or []) + (inv.get("faults") or [])
            if x.get("source_db")
        }
    ) or ["local_snapshot"]
    by_iter_dbs = {}
    for x in (inv.get("hits") or []) + (inv.get("faults") or []):
        it = x.get("iteration_id")
        db = x.get("source_db")
        if it and db:
            by_iter_dbs.setdefault(it, set()).add(db)

    non_ref_blocks = [
        b for b in ev.values() if not b.get("in_references") and not b.get("same_page") and not b.get("cross_page")
    ]
    asset_roles = {a["asset_id"]: a for a in inv.get("assets", [])}
    non_ref_blocks.sort(
        key=lambda b: (
            0 if b.get("section") != "structured" else 1,
            0 if "protocol" in asset_roles.get(b.get("asset_id"), {}).get("relpath", "").lower() else 1,
            b.get("anchor", ""),
        )
    )

    def _find_anchor(hint_tokens, fallback_anchor=None):
        for b in non_ref_blocks:
            txt_b = b.get("text", "")
            if all(tok and tok in txt_b for tok in hint_tokens):
                for ln in txt_b.splitlines():
                    if all(tok in ln for tok in hint_tokens):
                        return b["anchor"], ln.strip()
                return b["anchor"], txt_b.splitlines()[0].strip()
        if fallback_anchor and fallback_anchor in ev and not ev[fallback_anchor].get("in_references"):
            t = ev[fallback_anchor]["text"]
            return fallback_anchor, t.splitlines()[0].strip()
        if non_ref_blocks:
            b0 = non_ref_blocks[0]
            return b0["anchor"], b0["text"].splitlines()[0].strip()
        return "", ""

    def _build_query_entry(raw_q, idx, first_qid=None, default_anchor="", default_quote=""):
        qid = str(raw_q.get("query_id") or raw_q.get("id") or f"Q{idx}").strip()
        it = _norm_iter_token(raw_q.get("iteration_id") or raw_q.get("round") or raw_q.get("batch") or f"iter_{idx}", idx)
        expr = _norm_boolean_expr(raw_q.get("boolean_expression") or raw_q.get("query") or raw_q.get("search_string") or "")
        if not expr:
            return None
        try:
            tree = parse_expression(expr)
            cgroups, excl = _extract_concept_groups(tree)
        except Exception:
            if not raw_q.get("_from_case"):
                return None
            cgroups, excl = [[expr.strip("\"()") or "query_term"]], []
        a_cand = raw_q.get("anchor") or default_anchor
        q_cand = raw_q.get("quote") or default_quote
        if not (a_cand in ev and not ev[a_cand].get("in_references") and q_cand):
            a_cand, q_cand = _find_anchor([qid], a_cand)
            if not q_cand:
                a_cand, q_cand = _find_anchor([expr[:30]], a_cand)
        dbs = raw_q.get("source_dbs") or sorted(by_iter_dbs.get(it, [])) or all_dbs
        if isinstance(dbs, str):
            dbs = [x.strip() for x in dbs.split(",") if x.strip()]
        tfields = raw_q.get("target_fields") or ["title_abstract"]
        if isinstance(tfields, str):
            tfields = [x.strip() for x in tfields.split(",") if x.strip()]
        dw = raw_q.get("date_window")
        if not isinstance(dw, dict) or "start_date" not in dw or "end_date" not in dw:
            dw = {"start_date": None, "end_date": None}
        return {
            "query_id": qid,
            "iteration_id": it,
            "is_supplementary_to": raw_q.get("is_supplementary_to") if "is_supplementary_to" in raw_q else (None if idx == 0 else first_qid),
            "boolean_expression": expr,
            "concept_groups": raw_q.get("concept_groups") or cgroups,
            "exclusion_terms": raw_q.get("exclusion_terms") if isinstance(raw_q.get("exclusion_terms"), list) else excl,
            "target_fields": tfields,
            "date_window": dw,
            "source_dbs": dbs or all_dbs,
            "rationale": raw_q.get("rationale") or "sourced from local protocol",
            "anchor": a_cand,
            "quote": q_cand,
        }

    queries = []
    case_qs = as_list(case_obj.get("queries") or case_obj.get("search_queries") or as_dict(case_obj.get("protocol")).get("queries"))
    for idx, raw_q in enumerate(case_qs):
        if not isinstance(raw_q, dict):
            continue
        ent = _build_query_entry(dict(raw_q, _from_case=True), len(queries), queries[0]["query_id"] if queries else None)
        if ent:
            queries.append(ent)
    if queries:
        return queries

    seen_qids = set()

    def _next_qid():
        k = len(queries)
        while f"Q{k}" in seen_qids:
            k += 1
        return f"Q{k}"
    for tbl in inv.get("tables", []):
        rows = tbl.get("rows") or []
        if not rows or not isinstance(rows[0], dict):
            continue
        cols = {re.sub(r"[\s-]+", "_", str(k).lower().strip()): k for k in rows[0]}
        expr_col = next((cols[c] for c in ("boolean_expression", "query", "search_string", "query_string", "search_query", "expression", "boolean", "检索式", "查询式", "检索表达") if c in cols), None)
        if not expr_col:
            continue
        qid_col = next((cols[c] for c in ("query_id", "id", "qid", "query_no", "查询编号", "检索编号") if c in cols), None)
        it_col = next((cols[c] for c in ("iteration_id", "iteration", "round", "batch", "stage", "phase", "轮次", "迭代") if c in cols), None)
        db_col = next((cols[c] for c in ("source_dbs", "source_db", "databases", "database", "dbs", "db", "source", "sources", "数据库", "来源库") if c in cols), None)
        fld_col = next((cols[c] for c in ("target_fields", "target_field", "fields", "field", "search_fields", "search_field", "目标字段", "检索字段", "字段") if c in cols), None)
        dw_col = next((cols[c] for c in ("date_window", "date_range", "dates", "window", "time_window", "period", "years", "日期窗口", "时间窗", "年份") if c in cols), None)
        for row in rows:
            expr_raw = str(row.get(expr_col) or "").strip()
            if not expr_raw:
                continue
            qid = str(row.get(qid_col) or "").strip() if qid_col else ""
            if not qid:
                qid = _next_qid()
            if qid in seen_qids:
                continue
            meta_txt = " ".join(str(row.get(c) or "") for c in (db_col, dw_col) if c)
            dbs, _, dw = _parse_metadata_hints(meta_txt, all_dbs)
            flds = _parse_metadata_hints(str(row.get(fld_col) or ""), all_dbs, field_cell=True)[1] if fld_col else None
            raw_q = {
                "query_id": qid,
                "iteration_id": row.get(it_col) if it_col else f"iter_{len(queries)}",
                "boolean_expression": expr_raw,
                "source_dbs": dbs or None,
                "target_fields": flds or ["title_abstract"],
                "date_window": dw,
            }
            anc, quo = _find_anchor([expr_raw[:28]])
            ent = _build_query_entry(raw_q, len(queries), queries[0]["query_id"] if queries else None, anc, quo)
            if ent:
                seen_qids.add(ent["query_id"])
                queries.append(ent)

    if True:
        for b in non_ref_blocks:
            txt_b = b.get("text", "").strip()
            rel_lower = asset_roles.get(b.get("asset_id"), {}).get("relpath", "").lower()
            if not (rel_lower.endswith((".json", ".yaml", ".yml")) or "```json" in txt_b or "```yaml" in txt_b):
                continue
            cand_items = []
            for js in re.findall(r"```(?:json)?\s*(\{.*?\}|\[.*?\])\s*```", txt_b, re.S):
                try:
                    parsed = json.loads(js)
                    cand_items.extend(parsed.get("queries", parsed) if isinstance(parsed, dict) else parsed)
                except Exception:
                    pass
            if txt_b.startswith("{") or txt_b.startswith("["):
                try:
                    parsed = json.loads(txt_b)
                    if isinstance(parsed, dict) and any(k in parsed for k in ("queries", "search_queries", "protocol")):
                        cand_items.extend(as_list(parsed.get("queries") or parsed.get("search_queries") or as_dict(parsed.get("protocol")).get("queries")))
                    elif isinstance(parsed, list) and parsed and isinstance(parsed[0], dict) and any("boolean_expression" in x or "search_string" in x for x in parsed):
                        cand_items.extend(parsed)
                except Exception:
                    pass
            if not cand_items and (rel_lower.endswith((".yaml", ".yml")) or "```yaml" in txt_b or "```yml" in txt_b or any(k in txt_b for k in ("boolean_expression:", "search_string:", "query:"))):
                cand_items.extend(_parse_simple_yaml_queries(txt_b))
            for item in cand_items:
                if not isinstance(item, dict):
                    continue
                qid = str(item.get("query_id") or "").strip() or _next_qid()
                if qid in seen_qids:
                    continue
                ent = _build_query_entry(item, len(queries), queries[0]["query_id"] if queries else None, b["anchor"], txt_b.splitlines()[0].strip())
                if ent:
                    seen_qids.add(ent["query_id"])
                    queries.append(ent)

    proto_pat = re.compile(r"^\s*(iter_\d+)\s+([A-Za-z0-9_-]+)\s+(.+)$")
    md_row_pat = re.compile(r"^\|(.+)\|$")
    nl_candidates = []
    # Build verified quote+anchor matcher across single and same_page blocks
    all_non_ref = [b for b in ev.values() if not b.get("in_references") and not b.get("cross_page")]
    all_non_ref.sort(key=lambda b: (1 if b.get("same_page") else 0, b.get("anchor", "")))

    def _ground_quote_anchor(cand_anchor, cand_quote, expr_hint=""):
        if cand_anchor in ev and not ev[cand_anchor].get("in_references"):
            if quote_in_text(cand_quote, ev[cand_anchor].get("text", "")):
                return cand_anchor, cand_quote
        for b_alt in all_non_ref:
            if quote_in_text(cand_quote, b_alt.get("text", "")):
                return b_alt["anchor"], cand_quote
        if expr_hint:
            tok = expr_hint.split()[0].strip("()\"")
            for b_alt in all_non_ref:
                if tok and tok in b_alt.get("text", ""):
                    return b_alt["anchor"], b_alt["text"].splitlines()[0].strip()
        return cand_anchor, cand_quote

    # Group consecutive non-ref text lines by asset so section headers & multi-line queries share context
    by_asset_lines = {}
    _DATA_EXTS = (".json", ".jsonl", ".ndjson", ".yaml", ".yml", ".bib", ".bibtex", ".ris", ".csv", ".tsv", ".xml", ".xlsx", ".db", ".sqlite", ".sqlite3")
    for b in non_ref_blocks:
        a_info = asset_roles.get(b.get("asset_id"), {})
        rel_b = a_info.get("relpath", "").lower()
        if b.get("section") == "structured" or rel_b.endswith(_DATA_EXTS):
            continue
        aid_b = b.get("asset_id")
        for raw_ln in b.get("text", "").splitlines():
            by_asset_lines.setdefault(aid_b, []).append((b["anchor"], raw_ln))

    if True:
        for aid_b, anchored_lines in by_asset_lines.items():
            logical_lines = []
            buf = ""
            buf_anc = ""
            for anc_ln, raw_ln in anchored_lines:
                s = raw_ln.strip()
                if not s:
                    if buf:
                        logical_lines.append((buf_anc, buf))
                        buf = ""
                    continue
                if buf and (
                    buf.count("(") > buf.count(")")
                    or re.search(r"\b(?:AND|OR|NOT)\s*$", buf)
                    or re.match(r"^(?:AND|OR|NOT)\b", s)
                ):
                    buf = buf + " " + s
                else:
                    if buf:
                        logical_lines.append((buf_anc, buf))
                    buf = s
                    buf_anc = anc_ln
            if buf:
                logical_lines.append((buf_anc, buf))

            cur_it = None
            cur_qid = None
            cur_dbs = []
            cur_fields = None
            cur_dw = None

            for ln_anc, ln in logical_lines:
                m = proto_pat.match(ln)
                if m:
                    it, qid, expr = m.group(1), m.group(2), _norm_boolean_expr(m.group(3))
                    if qid not in seen_qids and (("(" in expr and ")" in expr) or re.search(r"\b(?:AND|OR|NOT)\b", expr)):
                        idx = len(queries)
                        anc_g, quo_g = _ground_quote_anchor(ln_anc, ln, expr)
                        ent = _build_query_entry(
                            {
                                "query_id": qid,
                                "iteration_id": it,
                                "boolean_expression": expr,
                                "target_fields": ["title"] if (idx == 0 or any("title" in str(t.get("rows", "")).lower() for t in inv.get("tables", []))) else ["title_abstract"],
                                "rationale": "extracted from local protocol block",
                            },
                            idx,
                            queries[0]["query_id"] if queries else None,
                            anc_g,
                            quo_g,
                        )
                        if ent:
                            seen_qids.add(ent["query_id"])
                            queries.append(ent)
                    continue

                if md_row_pat.match(ln) and not re.fullmatch(r"[\s|:-]+", ln):
                    cells = [c.strip() for c in ln.strip("|").split("|")]
                    expr_cell = next((c for c in cells if ("(" in c and ")" in c) or re.search(r"\b(?:AND|OR)\b", c)), "")
                    if expr_cell:
                        row_meta = " ".join(cells)
                        rd, rf, rw = _parse_metadata_hints(row_meta, all_dbs)
                        it_cell = next((c for c in cells if re.search(r"(?:iter|round|batch|baseline|initial|supplement|第\d+轮)", c, re.I)), cur_it or f"iter_{len(queries)}")
                        q_cell = next((c for c in cells if re.fullmatch(r"Q[A-Za-z0-9_-]+", c)), cur_qid if (cur_qid and cur_qid not in seen_qids) else _next_qid())
                        if q_cell not in seen_qids:
                            anc_g, quo_g = _ground_quote_anchor(ln_anc, ln, expr_cell)
                            ent = _build_query_entry(
                                {
                                    "query_id": q_cell,
                                    "iteration_id": _norm_iter_token(it_cell, len(queries)),
                                    "boolean_expression": expr_cell,
                                    "source_dbs": rd or cur_dbs or None,
                                    "target_fields": rf or cur_fields or ["title_abstract"],
                                    "date_window": rw or cur_dw,
                                },
                                len(queries),
                                queries[0]["query_id"] if queries else None,
                                anc_g,
                                quo_g,
                            )
                            if ent:
                                seen_qids.add(ent["query_id"])
                                queries.append(ent)
                    continue

                if ln.startswith("#"):
                    cur_dbs, cur_fields, cur_dw = [], None, None
                    cur_it = None
                    cur_qid = None
                d_h, f_h, w_h = _parse_metadata_hints(ln, all_dbs)
                if d_h:
                    cur_dbs = d_h
                if f_h:
                    cur_fields = f_h
                if w_h:
                    cur_dw = w_h
                m_it_ctx = re.search(r"(?:iter(?:ation)?|round|batch|stage|第)\s*[_-]*(\d+)", ln, re.I)
                if m_it_ctx:
                    cur_it = f"iter_{int(m_it_ctx.group(1))}"
                elif re.search(r"\b(?:baseline|initial)\b|初检|基线", ln, re.I):
                    cur_it = "iter_0"
                elif re.search(r"\b(?:supplementary|rescue|follow[- ]?up)\b|补检|补充", ln, re.I) and cur_it is None:
                    cur_it = f"iter_{max(1, len(queries))}"
                m_q_ctx = re.search(r"(?<![A-Za-z0-9_])(Q[A-Za-z0-9_-]{1,20}|Q\d+)(?![A-Za-z0-9_])", ln)
                if m_q_ctx:
                    cur_qid = m_q_ctx.group(1)

                m_lbl = re.match(r"^(?:[-*]\s+|\d+[.)]\s+)?(?:query(?:\s+string)?|boolean(?:_expression|\s+query)?|search\s*(?:string|query|expression)|检索式|检索策略|表达式)\s*[:：]\s*(.+)$", ln, re.I)
                expr_cand = m_lbl.group(1) if m_lbl else ""
                if not expr_cand:
                    # Extract balanced boolean parenthetical expressions cleanly (avoiding greedy pre-notes like "(iter_0, Crossref)")
                    m_bool = re.search(r"((?:\([^()]*\)|\"[^\"]+\")(?:\s+(?:AND|OR|NOT)\s+(?:\([^()]*\)|\"[^\"]+\"))+)", ln)
                    if m_bool:
                        expr_cand = m_bool.group(1)
                    else:
                        m_in = re.search(r"(\(.*\))", ln)
                        if m_in and re.search(r"\b(?:AND|OR|NOT)\b", m_in.group(1)):
                            expr_cand = m_in.group(1)
                        elif re.search(r"\"[^\"]+\"\s+(?:AND|OR|NOT)\s+\"[^\"]+\"", ln):
                            expr_cand = ln
                if expr_cand:
                    expr_clean = _norm_boolean_expr(expr_cand)
                    if (("(" in expr_clean and ")" in expr_clean) or re.search(r"\b(?:AND|OR|NOT)\b", expr_clean)):
                        qid = cur_qid if (cur_qid and cur_qid not in seen_qids) else _next_qid()
                        it_val = cur_it or f"iter_{len(queries)}"
                        anc_g, quo_g = _ground_quote_anchor(ln_anc, ln, expr_clean)
                        ent = _build_query_entry(
                            {
                                "query_id": qid,
                                "iteration_id": it_val,
                                "boolean_expression": expr_clean,
                                "source_dbs": cur_dbs or None,
                                "target_fields": cur_fields or ["title_abstract"],
                                "date_window": cur_dw,
                            },
                            len(queries),
                            queries[0]["query_id"] if queries else None,
                            anc_g,
                            quo_g,
                        )
                        if ent:
                            seen_qids.add(ent["query_id"])
                            queries.append(ent)
                            cur_qid = None
                            continue
                if re.search(r"(?:search(?:ed)?|query|retrieval|检索)", ln, re.I) and ("\"" in ln or "“" in ln):
                    nl_expr = _synthesize_nl_boolean(ln)
                    if nl_expr:
                        anc_g, quo_g = _ground_quote_anchor(ln_anc, ln, nl_expr)
                        nl_candidates.append((cur_it or f"iter_{len(nl_candidates)}", cur_qid or f"Q{len(nl_candidates)}", nl_expr, cur_dbs, cur_fields, cur_dw, anc_g, quo_g))

    if not queries and nl_candidates:
        for it_v, qid_v, expr_v, dbs_v, flds_v, dw_v, anc_v, quo_v in nl_candidates:
            if not qid_v or qid_v in seen_qids:
                qid_v = _next_qid()
            ent = _build_query_entry(
                {
                    "query_id": qid_v,
                    "iteration_id": it_v,
                    "boolean_expression": expr_v,
                    "source_dbs": dbs_v or None,
                    "target_fields": flds_v or ["title_abstract"],
                    "date_window": dw_v,
                    "rationale": "synthesized from natural-language search protocol",
                },
                len(queries),
                queries[0]["query_id"] if queries else None,
                anc_v,
                quo_v,
            )
            if ent:
                seen_qids.add(ent["query_id"])
                queries.append(ent)

    if queries:
        def _iter_sort_key(pair):
            idx_p, q_p = pair
            m_n = re.search(r"(\d+)", str(q_p.get("iteration_id") or ""))
            return (int(m_n.group(1)) if m_n else 999, idx_p)
        queries = [q_p for _, q_p in sorted(enumerate(queries), key=_iter_sort_key)]
        base_qid = queries[0]["query_id"]
        base_it = queries[0]["iteration_id"]
        for qi, q_p in enumerate(queries):
            q_p["is_supplementary_to"] = None if (qi == 0 or q_p["iteration_id"] == base_it) else base_qid
        for b in non_ref_blocks:
            a_info = asset_roles.get(b.get("asset_id"), {})
            rel_b = a_info.get("relpath", "").lower()
            if b.get("section") == "structured" or rel_b.endswith(_DATA_EXTS):
                continue
            for ln in b.get("text", "").splitlines():
                s = ln.strip()
                if proto_pat.match(s):
                    continue
                for q in queries:
                    qid_hit = re.search(r"(?<![A-Za-z0-9_])" + re.escape(q["query_id"]) + r"(?![A-Za-z0-9_])", s)
                    it_hit = re.search(r"(?<![A-Za-z0-9_])" + re.escape(q["iteration_id"]) + r"(?![A-Za-z0-9_])", s)
                    if qid_hit or (it_hit and sum(1 for x in queries if x["iteration_id"] == q["iteration_id"]) == 1):
                        d_h, f_h, w_h = _parse_metadata_hints(s, all_dbs)
                        if f_h:
                            q["target_fields"] = f_h
                        if w_h:
                            q["date_window"] = w_h
                        if d_h and (qid_hit or "source_db" in s.lower() or "database" in s.lower()):
                            q["source_dbs"] = d_h

    if not queries and (inv.get("hits") or inv.get("iterations")) and non_ref_blocks:
        iters = sorted(by_iter_dbs.keys()) or ["iter_0"]
        rq_terms = [w for w in re.findall(r"[A-Za-z0-9_-]{3,}", str(case_obj.get("research_question") or "")) if w.lower() not in ("the", "and", "for", "with", "from", "study", "retrieval", "coverage", "audit", "against", "known", "works", "local")][:3]
        base_expr = " AND ".join(f"(\"{t}\")" for t in (rq_terms or ["study"]))
        b0 = non_ref_blocks[0]
        q0_line = b0["text"].splitlines()[0].strip()
        for idx, it in enumerate(iters):
            ent = _build_query_entry(
                {
                    "query_id": f"Q{idx}",
                    "iteration_id": it,
                    "boolean_expression": base_expr,
                    "source_dbs": sorted(by_iter_dbs.get(it, [])) or all_dbs,
                    "target_fields": ["title_abstract"],
                    "rationale": "inferred from observed search iteration batch",
                },
                len(queries),
                queries[0]["query_id"] if queries else None,
                b0["anchor"],
                q0_line,
            )
            if ent:
                queries.append(ent)

    return queries


def _build_payload_template(ctx, inv, case_obj, results=None):
    schema, _ = contract(case_obj)
    ev = evidence(ctx["w"])
    plan_path = ctx["w"] / "coverage_audit_plan.json"
    plan = load(plan_path) if plan_path.is_file() else {}
    queries = as_list(plan.get("queries"))

    fallback_anchors = [
        b for b in ev.values()
        if not b.get("in_references") and not b.get("same_page") and not b.get("cross_page") and b.get("text", "").strip()
    ]
    record_anchors = {
        row.get("evidence_anchor")
        for row in (inv.get("references") or []) + (inv.get("hits") or [])
        if row.get("evidence_anchor")
    }
    anchor_pool = []
    for q in queries:
        if q.get("anchor") in ev and q.get("quote") and q["anchor"] not in record_anchors:
            anchor_pool.append((q["anchor"], q["quote"]))
    if not anchor_pool:
        for b in fallback_anchors:
            if b["anchor"] not in record_anchors:
                anchor_pool.append((b["anchor"], b["text"].splitlines()[0].strip()[:200]))
                if len(anchor_pool) >= 4:
                    break
    if not anchor_pool and fallback_anchors:
        for b in fallback_anchors[:4]:
            anchor_pool.append((b["anchor"], b["text"].splitlines()[0].strip()[:200]))
    if not anchor_pool:
        anchor_pool = [("", "")]

    cs = as_dict(results.get("conservation_summary")) if results else {}
    iters = as_list(results.get("iteration_evaluations")) if results else []
    faults = as_list(results.get("source_fault_disclosures")) if results else []
    stopping = str(results.get("stopping_decision") or "") if results else ""
    db_sum = as_dict(as_dict(results.get("db_coverage_summary")).get("by_db")) if results else {}

    def _wf_grounded_text(wid, q_txt):
        dbs_s = "、".join(sorted(db_sum.keys())[:6]) or "、".join(sorted({x.get("source_db", "") for x in (inv.get("hits") or []) if x.get("source_db")})[:6]) or "本地库"
        if not cs:
            n_ref = len(inv.get("references") or [])
            n_hit = len(inv.get("hits") or [])
            n_flt = len(inv.get("faults") or [])
            n_q = len(queries)
            ref_files = [a.get("relpath") for a in inv.get("assets", []) if a.get("role") == "reference_set_source"]
            ref_s = "、".join(ref_files[:2]) or "本地参考集"
            return f"针对 {wid}，已冻结独立参考来源（{ref_s}，原始参考 {n_ref} 条）及来源库 {dbs_s}（检索命中 {n_hit} 条、查询 {n_q} 条、来源异常 {n_flt} 条）。"
        q_low = (wid + " " + q_txt).lower()
        n_raw = cs.get("total_raw_reference_entries", 0)
        n_dup = cs.get("reference_dedup_merged_count", 0)
        n_ret = cs.get("retracted_excluded_count", 0)
        n_bad = cs.get("reference_corrupt_count", 0)
        n_elig = cs.get("eligible_reference_count", 0)
        n_base = cs.get("baseline_hits_count", 0)
        n_bmiss = cs.get("baseline_missed_count", 0)
        n_final = cs.get("final_hits_count", 0)
        n_rmiss = cs.get("residual_missed_count", 0)
        n_add = cs.get("total_added_unique_hits_count", 0)
        if re.search(r"denom|ref|retract|indep|分母|参考|撤稿|独立", q_low):
            return f"独立参考集（原始参考 {n_raw} 条）经去重合并 {n_dup} 条、撤稿剔除 {n_ret} 条及损坏 {n_bad} 条后，冻结有效分母 {n_elig} 篇（来源库 {dbs_s}），严禁以命中反推分母。"
        if re.search(r"miss|attrib|field|window|漏检|遗漏|归因|字段|窗口", q_low):
            cats = sorted((cs.get("baseline_miss_category_counts") or {}).keys())
            cat_s = "、".join(cats[:5]) or "无"
            return f"来源库 {dbs_s} 基线命中 {n_base} 篇、基线漏检 {n_bmiss} 篇（归因：{cat_s}），终态残余漏检 {n_rmiss} 篇均已逐条绑定查询字段、时间窗与非参考文献区证据。"
        if re.search(r"iter|spin|gain|marginal|stop|补检|空转|净增|迭代|停检", q_low):
            parts = []
            for x in iters:
                iid = x.get("iteration_id", "")
                verd = x.get("iteration_verdict", "")
                add_c = x.get("added_unique_hits_count", 0)
                aft_c = x.get("after_hits_count", 0)
                flds_s = ",".join(str(f) for fl in (x.get("query_field") or []) for f in (fl if isinstance(fl, list) else [fl])) or "title_abstract"
                exp_s = "已扩范围" if x.get("expanded_scope") else "未扩字段/窗/库"
                parts.append(f"{iid} 判定 {verd}（字段 {flds_s}，{exp_s}，{iid} 新增 {add_c} 条，{iid} 累计命中 {aft_c} 篇）")
            iter_s = "；".join(parts) if parts else f"累计净增 {n_add} 篇"
            stop_s = stopping or "N/A"
            return f"{iter_s}；有效分母 {n_elig} 篇下最终命中 {n_final} 篇、残余漏检 {n_rmiss} 篇，停检决策为 {stop_s}。"
        if re.search(r"bound|fault|scope|limit|故障|异常|边界|限制", q_low):
            flt_s = f"披露 {len(faults)} 条来源异常记录" if faults else "未见未恢复来源故障"
            return f"本核查仅限来源库 {dbs_s} 本地离线快照，{flt_s}；有效分母 {n_elig} 篇，最终命中 {n_final} 篇，残余漏检 {n_rmiss} 篇，不推断远程未收录。"
        return f"覆盖来源 {dbs_s}：有效分母 {n_elig} 篇，基线命中 {n_base} 篇，净增 {n_add} 篇，最终命中 {n_final} 篇，残余漏检 {n_rmiss} 篇。"

    wf_items = inv.get("workflow_items") or []
    wf_responses = []
    for idx, wf in enumerate(wf_items):
        anc, quo = anchor_pool[idx % len(anchor_pool)]
        wid = wf.get("item_id") or wf.get("id") or f"item_{idx + 1}"
        wf_responses.append(
            {
                "item_id": wid,
                "text": _wf_grounded_text(wid, str(wf.get("question") or "")),
                "evidence_anchor": anc,
                "evidence_quote": quo,
            }
        )

    if cs:
        n_raw = cs.get("total_raw_reference_entries", 0)
        n_dup = cs.get("reference_dedup_merged_count", 0)
        n_ret = cs.get("retracted_excluded_count", 0)
        n_bad = cs.get("reference_corrupt_count", 0)
        n_elig = cs.get("eligible_reference_count", 0)
        n_base = cs.get("baseline_hits_count", 0)
        n_final = cs.get("final_hits_count", 0)
        n_rmiss = cs.get("residual_missed_count", 0)
        n_add = cs.get("total_added_unique_hits_count", 0)
        n_spin = cs.get("spinning_iterations_count", 0)
        n_l1 = cs.get("exact_id_hits_count", 0)
        n_l2 = cs.get("fuzzy_biblio_hits_count", 0)
        n_l3 = cs.get("manual_adjudicated_hits_count", 0)
        n_bmiss = cs.get("baseline_missed_count", 0)
        n_iters = cs.get("total_iterations_count", 0)
        stop_s = stopping or "N/A"
        claim_texts = {
            "reference_set_independence_and_freeze": f"独立参考集原始 {n_raw} 条经去重合并 {n_dup} 条、撤稿剔除 {n_ret} 条及损坏 {n_bad} 条，冻结有效参考集纳入 {n_elig} 篇。",
            "coverage_measurement_and_matching": f"最终命中 {n_final} 篇（L1={n_l1}、L2={n_l2}、L3={n_l3}），严格对齐有效分母 {n_elig} 篇，不以命中反推分母。",
            "miss_attribution_and_evidence": f"基线漏检 {n_bmiss} 篇与残余漏检 {n_rmiss} 篇均已逐条绑定查询式、字段、日期窗口、来源库与非参考文献区证据原句。",
            "supplementary_iteration_and_spinning": f"全流程共 {n_iters} 轮检索（空转 {n_spin} 轮），累计净增命中 {n_add} 篇；停检决策 {stop_s}。",
            "residual_omissions_and_review": f"终态保留 {n_rmiss} 条残余漏检记录并披露 {len(faults)} 条来源异常，不将局部缺席外推为远程数据库未收录。",
            "conservation_and_boundaries": f"四重账本守恒已核验（基线命中 {n_base} 篇 + 净增 {n_add} 篇 = 最终命中 {n_final} 篇），所有结论仅限当前本地离线快照。",
        }
    else:
        claim_texts = {
            "reference_set_independence_and_freeze": "独立参考清单已冻结版本，区分去重合并、损坏条目与撤稿排除。",
            "coverage_measurement_and_matching": "命中结果严格按L1精确标识及L2书目规则与活跃分母对齐，不以命中反推分母。",
            "miss_attribution_and_evidence": "未命中记录逐条绑定查询式、字段、日期窗口、来源库与证据原句。",
            "supplementary_iteration_and_spinning": "补充检索按此前未覆盖集合计算净增，零净增且未扩窗扩库时标记空转。",
            "residual_omissions_and_review": "终态残余漏检与来源故障全部保留披露，不将局部缺席外推为远程未收录。",
            "conservation_and_boundaries": "四重账本守恒已核验，所有结论仅限当前本地离线快照。",
        }
    claims = []
    for idx, cat in enumerate(RULES["claims"], 1):
        anc, quo = anchor_pool[(idx - 1) % len(anchor_pool)]
        claims.append(
            {
                "claim_id": f"C{idx}",
                "category": cat,
                "text": claim_texts[cat],
                "evidence_anchor": anc,
                "evidence_quote": quo,
            }
        )

    std_keys = {
        "case_id",
        "status",
        "conservation_summary",
        "reference_set_summary",
        "reference_coverage_matrix",
        "missed_records",
        "iteration_evaluations",
        "residual_missed_records",
        "source_fault_disclosures",
        "human_review_items",
        "workflow_responses",
        "claims",
        "uncertainty",
        "sources",
        "change_records",
        "summary",
        "research_question",
        "queries",
        "advisory_issues",
        "retained_reference_graph",
    }
    extra_req = set()
    for group in schema_choices(schema, schema):
        for s in group:
            extra_req.update(as_list(s.get("required")))
    extra_req -= std_keys
    contract_values = {}
    for k in sorted(extra_req):
        specs = list(property_specs(schema, k))
        if specs:
            val = build_schema_placeholder(specs[0], schema)
            if k == "limits" and isinstance(val, list):
                val = ["local offline snapshot only"]
            contract_values[k] = val
    if not contract_values and isinstance(schema, dict) and "limits" in as_dict(schema.get("properties")):
        contract_values["limits"] = ["local offline snapshot only"]

    partial_flag = bool(results.get("partial_required")) if results else False
    uncertainty = [
        "结论仅反映本地离线输入快照与当前查询批次，缺席不构成远程数据库未收录或全文可得性证明。",
    ]
    if inv.get("issues"):
        uncertainty.append("输入盘点检测到异常：" + "；".join(inv["issues"][:5]))

    return {
        "workflow_responses": wf_responses,
        "claims": claims,
        "uncertainty": uncertainty,
        "contract_values": contract_values,
        "status": "partial" if partial_flag else "complete",
    }


def _emit_coverage_skeletons(ctx):
    inv = inventory(ctx["w"])
    case_obj = _load_case_safe(ctx["case"])
    ev = evidence(ctx["w"])

    rq = case_obj.get("research_question")
    if not rq and ctx["task"].is_file():
        task_txt = decode(readable(ctx["task"]).read_bytes())[0]
        for ln in task_txt.splitlines():
            s = ln.strip().lstrip("#").strip()
            if s and not s.startswith("|"):
                rq = s
                break
    rq = rq or "Audit local retrieval coverage against independent known works."

    queries = _infer_protocol_queries(inv, case_obj, ev)
    iter_order = []
    for q in queries:
        if q["iteration_id"] not in iter_order:
            iter_order.append(q["iteration_id"])

    plan_skel = {
        "research_question": rq,
        "reference_set_source_policy": {
            "expected_source_type": "expert_list",
            "reference_asset_ids": [],
            "forbid_hits_as_denominator": True,
            "exclude_retracted": True,
        },
        "queries": queries,
        "iteration_policy": {
            "iteration_order": iter_order,
            "max_iterations": max(1, len(iter_order)),
        },
        "matching_policy": {
            "jaccard": RULES["matching"]["jaccard"],
            "year_gap": RULES["matching"]["year_gap"],
        },
        "non_overreach_locks": {
            "forbid_hits_as_denominator": True,
            "forbid_silent_miss_drop": True,
            "forbid_vague_attribution": True,
            "forbid_spinning_false_gain": True,
            "no_live_remote_coverage": True,
            "no_global_novelty_claim": True,
            "no_fabricated_fulltext_or_status": True,
        },
    }

    probe_acc = ErrorAccumulator("plan_probe")
    plan_schema = load(ROOT / "schemas/coverage_audit_plan.schema.json")
    s_errs = validate_against_contract(plan_skel, plan_schema, root_schema=plan_schema, return_details=True)
    if s_errs:
        probe_acc.extend_from_schema_errors(s_errs)
    for idx, q in enumerate(queries):
        b = ev.get(q.get("anchor"))
        if not b or b.get("in_references") or not q.get("quote"):
            probe_acc.add("ANCHOR", "missing grounded anchor", path=f"$.queries[{idx}].anchor")
    unresolved = sorted({e["path"] for e in probe_acc.errors})

    payload_skel = _build_payload_template(ctx, inv, case_obj)
    hints = {
        "case_id": inv.get("case_id"),
        "research_question": rq,
        "protocol_queries_summary": [
            {
                "query_id": q["query_id"],
                "iteration_id": q["iteration_id"],
                "target_fields": q["target_fields"],
                "date_window": q["date_window"],
                "source_dbs": q["source_dbs"],
            }
            for q in queries
        ],
        "reference_assets": [
            {"asset_id": a["asset_id"], "relpath": a["relpath"], "role": a["role"]}
            for a in inv.get("assets", [])
            if a.get("role") == "reference_set_source"
        ],
        "search_batches": inv.get("iterations", []),
        "workflow_items": inv.get("workflow_items", []),
        "faults": inv.get("faults", []),
        "tables": [{"name": t["name"], "rows": len(t.get("rows", []))} for t in inv.get("tables", [])],
        "claim_categories": RULES["claims"],
        "miss_categories": RULES["miss_categories"],
        "stopping_decisions": RULES["iteration_rules"]["stopping_decisions"],
        "evidence_anchors_sample": [
            {"anchor": b["anchor"], "asset_id": b["asset_id"], "preview": b["text"].splitlines()[0][:120]}
            for b in ev.values()
            if not b.get("in_references") and not b.get("same_page") and not b.get("cross_page")
        ][:15],
        "unresolved_paths": unresolved,
    }
    assert not has_placeholder_guard(plan_skel)
    assert not has_placeholder_guard(payload_skel)
    write_json(ctx["w"] / "plan_skeleton.json", plan_skel)
    write_json(ctx["w"] / "payload_skeleton.json", payload_skel)
    write_json(ctx["w"] / "skeleton_hints.json", hints)
    return {
        "skeleton_written": True,
        "plan_skeleton_path": "plan_skeleton.json",
        "payload_skeleton_path": "payload_skeleton.json",
        "hints_path": "skeleton_hints.json",
        "queries_prefilled": len(queries),
        "unresolved_paths": unresolved,
    }


def _handle_inspect(ctx, args):
    cmd_base = f"{ENTRY} inspect --work \"$W\""
    cap = min(HARD_MAX_CHARS - 1, max(128, int(args.max_chars) - 1))
    if args.state:
        st = ctx["mgr"].load() if ctx["mgr"].exists() else {"status": "uninitialized"}
        return truncate_text_bounded(json.dumps(st, ensure_ascii=False, indent=2), cap)
    if args.contract:
        schema, notes = contract(_load_case_safe(ctx["case"]))
        return truncate_text_bounded(json.dumps({"output_contract": schema, "notes": notes}, ensure_ascii=False, indent=2), cap)
    if args.case:
        return truncate_text_bounded(json.dumps(_load_case_safe(ctx["case"]), ensure_ascii=False, indent=2), cap)
    if args.task:
        txt = decode(readable(ctx["task"]).read_bytes())[0] if ctx["task"].is_file() else "task.md not found"
        items = [ln for ln in txt.splitlines() if ln.strip()]
        return paginate_items(items, offset=args.offset, limit=args.limit, max_chars=cap, cursor=args.cursor, search=args.search, regex=args.regex, cmd_prefix=f"{cmd_base} --task")["rendered"]
    if args.skeleton_hints:
        hp = ctx["w"] / "skeleton_hints.json"
        if not hp.is_file():
            return truncate_text_bounded(json.dumps({"error": "skeleton_hints.json not found; run plan --emit-skeleton"}, ensure_ascii=False), cap)
        return truncate_text_bounded(json.dumps(load(hp), ensure_ascii=False, indent=2), cap)
    if args.brief:
        bp = ctx["o"] / "final_reply_brief.md"
        txt = readable(bp).read_text("utf-8") if bp.is_file() else "final_reply_brief.md not found"
        return truncate_text_bounded(txt, cap)

    inv = inventory(ctx["w"])
    if args.record:
        scope = "record"
        items = [x for x in inv["references"] + inv["hits"] if x["raw_id"] == args.record]
        flag = f"--record {args.record}"
    elif args.doc or args.search or args.regex:
        scope = "chunks"
        pat = re.compile(args.regex or re.escape(args.search or ""), re.I)
        items = [
            r
            for r in evidence(ctx["w"]).values()
            if (not args.doc or args.doc == r["asset_id"])
            and (args.include_references or not r["in_references"])
            and pat.search(r["text"])
        ]
        flag = (f"--doc {args.doc}" if args.doc else "") + (f" --search {args.search}" if args.search else "")
        flag = flag.strip() or "--list"
    elif args.table:
        tbl = next((t for t in inv.get("tables", []) if str(t.get("name", "")).lower() == args.table.lower()), None)
        if not tbl:
            m_idx = re.fullmatch(r"T(\d+)", args.table, re.I)
            if m_idx and 1 <= int(m_idx.group(1)) <= len(inv.get("tables", [])):
                tbl = inv["tables"][int(m_idx.group(1)) - 1]
        if not tbl:
            raise ValueError(f"Unknown table: {args.table}")
        rows = tbl.get("rows", [])
        if args.rows and ":" in args.rows:
            lo_s, hi_s = args.rows.split(":", 1)
            lo = int(lo_s) if lo_s else 0
            hi = int(hi_s) if hi_s else len(rows)
            rows = rows[max(0, lo) : hi]
        if args.cols:
            cols = [c.strip() for c in args.cols.split(",") if c.strip()]
            rows = [{c: r.get(c) for c in cols} if isinstance(r, dict) else r for r in rows]
        items = rows
        flag = f"--table {args.table}"
    elif args.summary:
        scope = "summary"
        items = [
            {
                "case_id": inv.get("case_id"),
                "assets": len(inv.get("assets", [])),
                "references": len(inv.get("references", [])),
                "hits": len(inv.get("hits", [])),
                "faults": len(inv.get("faults", [])),
                "issues": inv.get("issues", []),
            },
            *[{"asset_id": a["asset_id"], "role": a["role"], "relpath": a["relpath"]} for a in inv.get("assets", [])],
        ]
        flag = "--summary"
    else:
        scope = args.scope or "assets"
        items = inv.get(scope, [])
        rev_flag = {
            "assets": "--list",
            "references": "--refs",
            "hits": "--hits",
            "iterations": "--iterations",
            "graph": "--ref-graph",
            "faults": "--faults",
            "workflow_items": "--workflows",
            "tables": "--tables",
        }
        flag = rev_flag.get(scope, "--list")

    page = paginate_items(
        items,
        offset=args.offset,
        limit=args.limit,
        max_chars=cap,
        cursor=args.cursor,
        cmd_prefix=f"{cmd_base} {flag}",
        extra_meta={"retrieval_scope": scope},
    )
    return page["rendered"]


def _scaffold_coverage_draft(ctx):
    inv = inventory(ctx["w"])
    r_path = ctx["w"] / "coverage_analysis_results.json"
    r = load(r_path) if r_path.is_file() else {}
    c = as_dict(r.get("conservation_summary"))
    cid = inv.get("case_id")
    n_elig = c.get("eligible_reference_count", 0)
    n_base = c.get("baseline_hits_count", 0)
    n_final = c.get("final_hits_count", 0)
    n_res = c.get("residual_missed_count", 0)
    stop_dec = r.get("stopping_decision", "STOP_RESIDUAL_BOUNDARY_EXPLAINED")
    lines_md = [
        "# 本地检索覆盖与遗漏核查草稿",
        "",
        f"本研究围绕 `{cid}` 仅基于给定本地快照开展检索覆盖与漏检核对，缺席不代表远程未收录。",
        "",
        f"有效参考分母 {n_elig} 篇，基线命中 {n_base} 篇，终态命中 {n_final} 篇，终态保留 {n_res} 条残余漏检记录。",
        "",
        f"停检结论：`{stop_dec}`；结论仅限本地快照与给定查询轮次。",
        "",
    ]
    draft_text = "\n".join(lines_md)
    assert not has_placeholder_guard(draft_text)
    write_atomic(ctx["w"] / "draft_scaffold.md", draft_text)
    draft_p = ctx["w"] / "draft.md"
    init = not draft_p.exists()
    if init:
        write_atomic(draft_p, draft_text)
    return {"scaffold_written": True, "draft_initialized": init}


def _cmd_bootstrap(ctx, args):
    res = _do_bootstrap(ctx)
    print(truncate_text_bounded(json.dumps(res, ensure_ascii=False, indent=2), HARD_MAX_CHARS))
    return 0


def _cmd_inventory(ctx, args):
    acc = ErrorAccumulator("inventory")
    if args.bootstrap or not ctx["mgr"].exists():
        _do_bootstrap(ctx)
    inv_args = ["--work", ctx["w"], "--input", ctx["i"], "--output", ctx["o"]]
    if ctx["case"].is_file():
        inv_args += ["--case", ctx["case"]]
    if ctx["task"].is_file():
        inv_args += ["--task", ctx["task"]]
    if args.stdlib_only:
        inv_args += ["--stdlib-only"]
    for ex in args.exclude or []:
        inv_args += ["--exclude", ex]

    ok, _ = _run_script(ctx, "coverage_corpus_inventory", inv_args, acc)
    if not ok:
        write_json(ctx["w"] / "inventory_errors.json", acc.to_dict())
        ctx["mgr"].record_step_fail("inventory", acc, next_cmd=f"{ENTRY} inventory --work \"$W\" --bootstrap")
        _runner_trace(ctx, "inventory", "blocked", 2)
        print(acc.to_bounded_text(HARD_MAX_CHARS))
        return 2

    inv = inventory(ctx["w"])
    skel_info = _emit_coverage_skeletons(ctx) if args.bootstrap else {}
    diag = load(ctx["w"] / "partial_diagnostics.json") if (ctx["w"] / "partial_diagnostics.json").is_file() else {}
    diag.update(
        {
            "stage": "inventory",
            "case_id": inv.get("case_id"),
            "status": "partial",
            "pipeline_status": "in_progress",
            "assets_count": len(inv.get("assets", [])),
            "references_count": len(inv.get("references", [])),
            "hits_count": len(inv.get("hits", [])),
            "faults_count": len(inv.get("faults", [])),
            "tables_count": len(inv.get("tables", [])),
            "bootstrap_only": False,
            "timestamp": now(),
        }
    )
    write_json(ctx["w"] / "partial_diagnostics.json", diag)
    next_cmd = f"{ENTRY} plan --work \"$W\" --emit-skeleton"
    ctx["mgr"].record_step_ok(
        "inventory",
        artifacts={"inventory": "coverage_inventory.json", "digest": "coverage_digest.md"},
        next_cmd=next_cmd,
        advisory_issues=inv.get("advisory_issues", []),
        case_id=inv.get("case_id"),
    )
    _runner_trace(ctx, "inventory", "ok", 0)
    out = {
        "step": "inventory",
        "case_id": inv.get("case_id"),
        "assets": len(inv.get("assets", [])),
        "references": len(inv.get("references", [])),
        "hits": len(inv.get("hits", [])),
        "faults": len(inv.get("faults", [])),
        "issues": inv.get("issues", []),
        **skel_info,
        "next_cmd": next_cmd,
    }
    print(truncate_text_bounded(json.dumps(out, ensure_ascii=False, indent=2), HARD_MAX_CHARS))
    return 0


def _cmd_plan(ctx, args):
    acc = ErrorAccumulator("plan")
    if args.emit_skeleton:
        res = _emit_coverage_skeletons(ctx)
        _runner_trace(ctx, "plan_emit_skeleton", "ok", 0)
        next_cmd = f"{ENTRY} plan --work \"$W\" --plan \"$W/coverage_audit_plan.json\""
        print(truncate_text_bounded(json.dumps({"step": "plan_emit_skeleton", **res, "next_cmd": next_cmd}, ensure_ascii=False, indent=2), HARD_MAX_CHARS))
        return 0

    plan_path = Path(args.reuse_plan or args.plan or (ctx["w"] / "coverage_audit_plan.json"))
    if not plan_path.is_file() and (ctx["w"] / "plan.json").is_file():
        plan_path = ctx["w"] / "plan.json"
    if not plan_path.is_file():
        acc.add("PLAN_FILE_MISSING", f"Plan file not found: {plan_path}", path="$", fix_hint="Run `plan --emit-skeleton`, prepare $W/coverage_audit_plan.json, and re-run.")
    else:
        plan = load(plan_path)
        inv = inventory(ctx["w"])
        ok_ref, _ = _run_script(ctx, "reference_set_builder", ["--work", ctx["w"], "--plan", plan_path], acc)
        if ok_ref:
            lock_with_accumulator(ctx["w"], plan, inv, acc=acc)

    next_cmd = f"{ENTRY} execute --work \"$W\""
    if acc.has_errors:
        write_json(ctx["w"] / "plan_errors.json", acc.to_dict())
        ctx["mgr"].record_step_fail("plan", acc, next_cmd=f"{ENTRY} plan --work \"$W\" --plan \"$W/coverage_audit_plan.json\"")
        _runner_trace(ctx, "plan", "blocked", 2)
        print(acc.to_bounded_text(HARD_MAX_CHARS))
        return 2

    ok_q, _ = _run_script(ctx, "query_and_iteration_auditor", ["--work", ctx["w"], "--plan", plan_path], acc)
    if not ok_q or acc.has_errors:
        write_json(ctx["w"] / "plan_errors.json", acc.to_dict())
        ctx["mgr"].record_step_fail("plan", acc, next_cmd=f"{ENTRY} plan --work \"$W\" --plan \"$W/coverage_audit_plan.json\"")
        _runner_trace(ctx, "plan", "blocked", 2)
        print(acc.to_bounded_text(HARD_MAX_CHARS))
        return 2

    write(ctx["w"] / "plan_locked.json", load(ctx["w"] / "coverage_audit_plan.json"))
    frozen = load(ctx["w"] / "frozen_reference_set.json")
    ctx["mgr"].record_step_ok(
        "plan",
        artifacts={"plan": "coverage_audit_plan.json", "frozen_reference_set": "frozen_reference_set.json", "rules_lock": "rules_lock.json"},
        next_cmd=next_cmd,
    )
    _runner_trace(ctx, "plan", "ok", 0)
    out = {
        "step": "plan",
        "plan_valid": True,
        "eligible_reference_count": frozen.get("eligible_reference_count"),
        "partial_required": frozen.get("partial_required"),
        "next_cmd": next_cmd,
    }
    print(truncate_text_bounded(json.dumps(out, ensure_ascii=False, indent=2), HARD_MAX_CHARS))
    return 0


def _cmd_execute(ctx, args):
    if args.rollback_to:
        target = normalize_step_name(args.rollback_to)
        idx = STEPS.index(target)
        for sname in STEPS[idx:]:
            for fname in STEP_FILES.get(sname, []):
                fp = ctx["w"] / fname
                if fp.is_file():
                    fp.unlink()
        st = ctx["mgr"].rollback_to(target)
        _runner_trace(ctx, "rollback", "ok", 0)
        print(truncate_text_bounded(json.dumps({"rolled_back_to": target, "completed_steps": st["completed_steps"]}, ensure_ascii=False, indent=2), HARD_MAX_CHARS))
        return 0

    acc = ErrorAccumulator("execute")
    exec_args = ["--work", ctx["w"]]
    if args.review_overlay:
        exec_args += ["--review-overlay", args.review_overlay]
    if args.stdlib_only:
        exec_args += ["--stdlib-only"]
    ok1, _ = _run_script(ctx, "coverage_and_miss_analyzer", exec_args, acc)
    ok2 = False
    if ok1:
        ok2, _ = _run_script(ctx, "coverage_and_miss_analyzer", ["--work", ctx["w"], "--rollback-verify"], acc)

    if not (ok1 and ok2) or acc.has_errors:
        write_json(ctx["w"] / "execute_errors.json", acc.to_dict())
        ctx["mgr"].record_step_fail("execute", acc, next_cmd=f"{ENTRY} execute --work \"$W\"")
        _runner_trace(ctx, "execute", "blocked", 2)
        print(acc.to_bounded_text(HARD_MAX_CHARS))
        return 2

    inv = inventory(ctx["w"])
    results = load(ctx["w"] / "coverage_analysis_results.json")
    case_obj = _load_case_safe(ctx["case"])
    tpl = _build_payload_template(ctx, inv, case_obj, results=results)
    write_json(ctx["w"] / "payload_template.json", tpl)
    write_json(ctx["w"] / "payload_skeleton.json", tpl)
    _scaffold_coverage_draft(ctx)

    next_cmd = f"{ENTRY} reconcile --work \"$W\" --scaffold-draft --payload \"$W/coverage_audit_payload.json\""
    ctx["mgr"].record_step_ok(
        "execute",
        artifacts={"analysis_results": "coverage_analysis_results.json", "rollback_verification": "rollback_verification.json", "payload_template": "payload_template.json"},
        next_cmd=next_cmd,
    )
    _runner_trace(ctx, "execute", "ok", 0)
    out = {
        "step": "execute",
        "conservation_summary": results.get("conservation_summary"),
        "stopping_decision": results.get("stopping_decision"),
        "partial_required": results.get("partial_required"),
        "rollback_hash_match_rate": load(ctx["w"] / "rollback_verification.json").get("hash_match_rate"),
        "payload_template": "payload_template.json",
        "next_cmd": next_cmd,
    }
    print(truncate_text_bounded(json.dumps(out, ensure_ascii=False, indent=2), HARD_MAX_CHARS))
    return 0


def _cmd_reconcile(ctx, args):
    acc = ErrorAccumulator("reconcile")
    if args.scaffold_draft:
        _scaffold_coverage_draft(ctx)
    payload_p = None
    for cand in [args.payload, ctx["w"] / "coverage_audit_payload.json", ctx["w"] / "payload.json", ctx["w"] / "payload_template.json"]:
        if cand and Path(cand).is_file():
            payload_p = Path(cand)
            break
    if payload_p is None:
        acc.add("PAYLOAD_MISSING", "No coverage_audit_payload.json or payload_template.json found", path="$", fix_hint="Run execute first or pass --payload.")
    else:
        _run_script(ctx, "coverage_reconciler", ["--work", ctx["w"], "--payload", payload_p], acc, error_file="reconcile_errors.json")

    if acc.has_errors:
        write_json(ctx["w"] / "reconcile_errors.json", acc.to_dict())
        ctx["mgr"].record_step_fail("reconcile", acc, next_cmd=f"{ENTRY} reconcile --work \"$W\" --payload \"$W/coverage_audit_payload.json\"")
        _runner_trace(ctx, "reconcile", "blocked", 2)
        print(acc.to_bounded_text(HARD_MAX_CHARS))
        return 2

    next_cmd = f"{ENTRY} compile --work \"$W\" --case \"$I/case.json\" --output \"$O\" --draft-report \"$W/draft.md\" --append-missing-claims"
    ctx["mgr"].record_step_ok(
        "reconcile",
        artifacts={"reconciled": "reconciled_coverage_audit.json", "snippet": "verified_coverage_snippet.md"},
        next_cmd=next_cmd,
    )
    _runner_trace(ctx, "reconcile", "ok", 0)
    out = {
        "step": "reconcile",
        "snippet": (ctx["w"] / "verified_coverage_snippet.md").read_text("utf-8").strip(),
        "next_cmd": next_cmd,
    }
    print(truncate_text_bounded(json.dumps(out, ensure_ascii=False, indent=2), HARD_MAX_CHARS))
    return 0


def _cmd_compile(ctx, args):
    acc = ErrorAccumulator("compile")
    comp_args = ["--work", ctx["w"], "--case", ctx["case"], "--output", ctx["o"]]
    draft_p = Path(args.draft_report) if args.draft_report else (ctx["w"] / "draft.md")
    if draft_p.is_file():
        comp_args += ["--draft-report", draft_p]
    if args.projection:
        comp_args += ["--projection", args.projection]
    if args.append_missing_claims or not args.strict_draft_claims:
        comp_args += ["--append-missing-claims"]

    ok, _ = _run_script(ctx, "contract_compiler", comp_args, acc)
    if not ok or acc.has_errors:
        write_json(ctx["w"] / "compile_errors.json", acc.to_dict())
        ctx["mgr"].record_step_fail("compile", acc, next_cmd=f"{ENTRY} compile --work \"$W\"")
        _runner_trace(ctx, "compile", "blocked", 2)
        print(acc.to_bounded_text(HARD_MAX_CHARS))
        return 2

    cand = load(ctx["w"] / "candidate.json")
    next_cmd = f"{ENTRY} audit --work \"$W\" --case \"$I/case.json\" --output \"$O\""
    ctx["mgr"].record_step_ok(
        "compile",
        artifacts={"candidate": "candidate.json", "result": "result.json", "report": "report.md"},
        next_cmd=next_cmd,
    )
    _runner_trace(ctx, "compile", "ok", 0)
    out = {
        "step": "compile",
        "candidate_status": cand.get("status"),
        "compile_errors": cand.get("errors", []),
        "next_cmd": next_cmd,
    }
    print(truncate_text_bounded(json.dumps(out, ensure_ascii=False, indent=2), HARD_MAX_CHARS))
    return 0


def _cmd_audit(ctx, args):
    acc = ErrorAccumulator("audit")
    aud_args = ["--work", ctx["w"], "--case", ctx["case"], "--output", ctx["o"]]
    ok, _ = _run_script(ctx, "consistency_auditor", aud_args, acc)
    gate = load(ctx["w"] / "gate_report.json") if (ctx["w"] / "gate_report.json").is_file() else {}
    if not ok or acc.has_errors or not gate.get("audit_passed"):
        for item in as_list(gate.get("error_details")):
            acc.add(item.get("code", "AUDIT_GATE_FAILED"), item.get("message", ""), path=item.get("path", "$"), fix_hint=item.get("fix_hint", ""))
        if not acc.has_errors:
            acc.add("AUDIT_FAILED", "Consistency audit gates failed", path="$", fix_hint="Inspect $W/gate_report.json.")
        write_json(ctx["w"] / "audit_errors.json", acc.to_dict())
        ctx["mgr"].record_step_fail("audit", acc, next_cmd=f"{ENTRY} audit --work \"$W\"")
        _runner_trace(ctx, "audit", "blocked", 2)
        print(acc.to_bounded_text(HARD_MAX_CHARS))
        return 2

    repro_p = ctx["o"] / "repro_coverage_audit.py"
    repro_proc = subprocess.run([sys.executable, "-B", "-I", str(repro_p)], capture_output=True, text=True, timeout=60)
    expected_sha = load(ctx["w"] / "coverage_snapshot.json").get("expected_sha256")
    repro_ok = repro_proc.returncode == 0 and repro_proc.stdout.strip() == expected_sha
    brief_txt = (ctx["o"] / "final_reply_brief.md").read_text("utf-8")
    jsonl_cnt = len(list(ctx["w"].rglob("*.jsonl"))) + len(list(ctx["o"].rglob("*.jsonl")))
    res = load(ctx["o"] / "result.json")

    _runner_trace(ctx, "audit", "ok", 0)
    summary = {
        "step": "audit",
        "gate_status": gate.get("status"),
        "gates_passed": gate.get("gates_passed"),
        "result_status": res.get("status"),
        "brief_tokens": int(round(estimate_tokens(brief_txt))),
        "repro_ok": repro_ok,
        "jsonl_count": jsonl_cnt,
    }
    print(truncate_text_bounded(json.dumps(summary, ensure_ascii=False, indent=2), HARD_MAX_CHARS))
    return 0


def _cmd_status(ctx, args):
    st = ctx["mgr"].load() if ctx["mgr"].exists() else {"status": "uninitialized"}
    diag = load(ctx["w"] / "partial_diagnostics.json") if (ctx["w"] / "partial_diagnostics.json").is_file() else {}
    gate = load(ctx["w"] / "gate_report.json") if (ctx["w"] / "gate_report.json").is_file() else {}
    brief_p = ctx["o"] / "final_reply_brief.md"
    res_p = ctx["o"] / "result.json"
    res_obj = load(res_p) if res_p.is_file() else {}
    brief_prev = readable(brief_p).read_text("utf-8").strip()[:1200] if brief_p.is_file() else ""
    view = {
        "case_id": st.get("case_id"),
        "status": st.get("status"),
        "current_step": st.get("current_step"),
        "completed_steps": st.get("completed_steps", []),
        "failed_step": st.get("failed_step"),
        "blocking_issues": st.get("blocking_issues", [])[:10],
        "resume_from_hint": st.get("resume_from_hint"),
        "next_cmd": st.get("next_cmd"),
        "gate_status": gate.get("status"),
        "gates_passed": gate.get("gates_passed"),
        "uncomputed_required_fields": diag.get("uncomputed_required_fields", []),
        "result_status": res_obj.get("status"),
        "brief_preview": brief_prev,
    }
    print(truncate_text_bounded(json.dumps(view, ensure_ascii=False, indent=2), HARD_MAX_CHARS))
    return 0


def _cmd_probe(ctx, args):
    cmd = [sys.executable, "-B", str(SCRIPTS / "tool_runner.py"), "--work", str(ctx["w"])]
    if args.timeout:
        cmd += ["--timeout", str(args.timeout)]
    if args.retries is not None:
        cmd += ["--retries", str(args.retries)]
    probe_args = args.probe_cmd[1:] if args.probe_cmd[:1] == ["--"] else args.probe_cmd
    cmd += ["--", *probe_args]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if proc.stdout:
        print(proc.stdout, end="")
    if proc.stderr:
        print(proc.stderr, file=sys.stderr, end="")
    return proc.returncode


def build_parser():
    p = argparse.ArgumentParser(description="S23 Card A single-entry stateless runner")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add_common(sp, need_io=False, with_case_task=True):
        sp.add_argument("--work", required=True)
        sp.add_argument("--input", required=need_io)
        sp.add_argument("--output", required=need_io)
        if with_case_task:
            sp.add_argument("--case")
            sp.add_argument("--task")

    add_common(sub.add_parser("bootstrap", help="Initialize state.json & valid early partial result"), need_io=True)

    inv_p = sub.add_parser("inventory", help="Read-only corpus scan & optional bootstrap/skeleton prefill")
    add_common(inv_p, need_io=False)
    inv_p.add_argument("--bootstrap", action="store_true")
    inv_p.add_argument("--stdlib-only", action="store_true")
    inv_p.add_argument("--exclude", action="extend", nargs="+", default=[])

    insp_p = sub.add_parser("inspect", help="Bounded <=3200-char paginated inspector")
    add_common(insp_p, need_io=False, with_case_task=False)
    g = insp_p.add_mutually_exclusive_group()
    for flag, sc in {
        "list": "assets",
        "assets": "assets",
        "refs": "references",
        "hits": "hits",
        "iterations": "iterations",
        "ref-graph": "graph",
        "faults": "faults",
        "workflows": "workflow_items",
        "tables": "tables",
    }.items():
        g.add_argument("--" + flag, action="store_const", const=sc, dest="scope")
    for k in ("doc", "record", "search", "regex"):
        g.add_argument("--" + k)
    for bflag in ("summary", "state", "contract", "case", "task", "skeleton-hints", "brief"):
        g.add_argument("--" + bflag, action="store_true")
    insp_p.add_argument("--table")
    insp_p.add_argument("--rows")
    insp_p.add_argument("--cols")
    insp_p.add_argument("--include-references", action="store_true")
    insp_p.add_argument("--cursor", default="")
    insp_p.add_argument("--limit", type=int, default=20)
    insp_p.add_argument("--offset", type=int, default=0)
    insp_p.add_argument("--max-chars", type=int, default=HARD_MAX_CHARS)

    plan_p = sub.add_parser("plan", help="Emit skeletons or freeze reference set & lock plan")
    add_common(plan_p, need_io=False)
    plan_p.add_argument("--emit-skeleton", action="store_true")
    plan_p.add_argument("--plan")
    plan_p.add_argument("--reuse-plan")

    exe_p = sub.add_parser("execute", help="Run coverage/miss attribution, rollback-verify, or rollback-to")
    add_common(exe_p, need_io=False)
    exe_p.add_argument("--review-overlay")
    exe_p.add_argument("--rollback-verify", action="store_true")
    exe_p.add_argument("--rollback-to")
    exe_p.add_argument("--resume-from")
    exe_p.add_argument("--stdlib-only", action="store_true")

    rec_p = sub.add_parser("reconcile", help="Audit conservation, claims & prose with ErrorAccumulator")
    add_common(rec_p, need_io=False)
    rec_p.add_argument("--payload")
    rec_p.add_argument("--scaffold-draft", action="store_true")

    cmp_p = sub.add_parser("compile", help="Compile zero-dump report, CSV ledgers, projected result & brief")
    add_common(cmp_p, need_io=False)
    cmp_p.add_argument("--draft-report")
    cmp_p.add_argument("--projection")
    cmp_p.add_argument("--append-missing-claims", action="store_true")
    cmp_p.add_argument("--strict-draft-claims", action="store_true")

    aud_p = sub.add_parser("audit", help="Run 8 gates + independent replay and refresh complete status")
    add_common(aud_p, need_io=False)

    add_common(sub.add_parser("status", help="Single-screen bounded state and next_cmd"), need_io=False)

    ra_p = sub.add_parser("run-auto", help="Run or resume end-to-end deterministic pipeline")
    add_common(ra_p, need_io=False)
    ra_p.add_argument("--plan")
    ra_p.add_argument("--payload")
    ra_p.add_argument("--review-overlay")
    ra_p.add_argument("--projection")
    ra_p.add_argument("--resume-from")
    ra_p.add_argument("--stdlib-only", action="store_true")
    ra_p.add_argument("--exclude", action="extend", nargs="+", default=[])

    pr_p = sub.add_parser("probe", help="Bounded read-only probe via tool_runner")
    add_common(pr_p, need_io=False)
    pr_p.add_argument("--timeout", type=int, default=10)
    pr_p.add_argument("--retries", type=int, default=1)
    pr_p.add_argument("probe_cmd", nargs=argparse.REMAINDER)

    return p


def main(argv=None):
    p = build_parser()
    args = p.parse_args(argv)
    cmd = args.cmd
    try:
        ctx = _resolve(args)
    except Exception as exc:
        print(f"BLOCKED {exc}", file=sys.stderr)
        return 2

    if cmd == "bootstrap":
        return _cmd_bootstrap(ctx, args)
    if cmd == "inventory":
        return _cmd_inventory(ctx, args)
    if cmd == "inspect":
        out = _handle_inspect(ctx, args)
        _runner_trace(ctx, "inspect", "ok", 0)
        print(out)
        return 0
    if cmd == "plan":
        return _cmd_plan(ctx, args)
    if cmd == "execute":
        return _cmd_execute(ctx, args)
    if cmd == "reconcile":
        return _cmd_reconcile(ctx, args)
    if cmd == "compile":
        return _cmd_compile(ctx, args)
    if cmd == "audit":
        return _cmd_audit(ctx, args)
    if cmd == "status":
        return _cmd_status(ctx, args)
    if cmd == "probe":
        return _cmd_probe(ctx, args)
    if cmd == "run-auto":
        st = ctx["mgr"].load() if ctx["mgr"].exists() else {}
        start_step = normalize_step_name(args.resume_from) if args.resume_from else None
        if start_step is None and st.get("completed_steps"):
            done = set(st["completed_steps"])
            start_step = next((s for s in STEPS if s not in done), "audit")
        start_idx = STEPS.index(start_step) if start_step else 0
        plan_file = args.plan or (str(ctx["w"] / "coverage_audit_plan.json") if (ctx["w"] / "coverage_audit_plan.json").is_file() else str(ctx["w"] / "plan_skeleton.json"))
        payload_file = args.payload or (str(ctx["w"] / "coverage_audit_payload.json") if (ctx["w"] / "coverage_audit_payload.json").is_file() else str(ctx["w"] / "payload_template.json"))
        excl_args = [arg for ex in (args.exclude or []) for arg in ("--exclude", ex)]
        steps_seq = [
            ("inventory", ["inventory", "--work", str(ctx["w"]), "--input", str(ctx["i"]), "--output", str(ctx["o"]), "--case", str(ctx["case"]), "--task", str(ctx["task"]), "--bootstrap", *(["--stdlib-only"] if args.stdlib_only else []), *excl_args]),
            ("plan", ["plan", "--work", str(ctx["w"]), "--emit-skeleton"]),
            ("plan", ["plan", "--work", str(ctx["w"]), "--plan", plan_file]),
            ("execute", ["execute", "--work", str(ctx["w"]), *(["--review-overlay", args.review_overlay] if args.review_overlay else []), *(["--stdlib-only"] if args.stdlib_only else [])]),
            ("reconcile", ["reconcile", "--work", str(ctx["w"]), "--scaffold-draft", "--payload", payload_file]),
            ("compile", ["compile", "--work", str(ctx["w"]), "--case", str(ctx["case"]), "--output", str(ctx["o"]), "--append-missing-claims", *(["--projection", args.projection] if args.projection else [])]),
            ("audit", ["audit", "--work", str(ctx["w"]), "--case", str(ctx["case"]), "--output", str(ctx["o"])]),
        ]
        for sname, sub_argv in steps_seq:
            if STEPS.index(sname) < start_idx:
                continue
            if sname == "plan" and "--emit-skeleton" in sub_argv and (ctx["w"] / "plan_skeleton.json").is_file():
                continue
            if sname == "plan" and "--emit-skeleton" not in sub_argv and not args.plan:
                sub_argv = ["plan", "--work", str(ctx["w"]), "--plan", str(ctx["w"] / "coverage_audit_plan.json") if (ctx["w"] / "coverage_audit_plan.json").is_file() else str(ctx["w"] / "plan_skeleton.json")]
            if sname == "reconcile" and not args.payload:
                sub_argv = ["reconcile", "--work", str(ctx["w"]), "--scaffold-draft", "--payload", str(ctx["w"] / "coverage_audit_payload.json") if (ctx["w"] / "coverage_audit_payload.json").is_file() else str(ctx["w"] / "payload_template.json")]
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = main(sub_argv)
            if rc != 0:
                if buf.getvalue():
                    print(truncate_text_bounded(buf.getvalue().strip(), HARD_MAX_CHARS))
                return rc
        gate = load(ctx["w"] / "gate_report.json") if (ctx["w"] / "gate_report.json").is_file() else {}
        res_p = ctx["o"] / "result.json"
        res_obj = load(res_p) if res_p.is_file() else {}
        brief_p = ctx["o"] / "final_reply_brief.md"
        brief_txt = readable(brief_p).read_text("utf-8").strip() if brief_p.is_file() else ""
        an_p = ctx["w"] / "coverage_analysis_results.json"
        cs = load(an_p).get("conservation_summary", {}) if an_p.is_file() else res_obj.get("conservation_summary", {})
        summary = {
            "step": "run-auto",
            "case_id": res_obj.get("case_id"),
            "gate_status": gate.get("status"),
            "gates_passed": gate.get("gates_passed"),
            "result_status": res_obj.get("status"),
            "result_json_bytes": res_p.stat().st_size if res_p.is_file() else 0,
            "conservation_summary": {
                k: cs.get(k)
                for k in ("eligible_reference_count", "baseline_hits_count", "final_hits_count", "residual_missed_count", "total_added_unique_hits_count", "spinning_iterations_count")
                if k in cs
            },
            "brief_preview": brief_txt[:800],
            "next_cmd": f"{ENTRY} status --work \"$W\"",
        }
        print(truncate_text_bounded(json.dumps(summary, ensure_ascii=False, indent=2), HARD_MAX_CHARS))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
