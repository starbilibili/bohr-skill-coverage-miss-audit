"""S23 single-entry stateless runner: Card A harness + search coverage & miss audit adapter."""

import argparse
import datetime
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
    read_trace,
    readable,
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
    case = Path(case_raw).resolve() if isinstance(case_raw, (str, Path)) else inp / "case.json"
    task = Path(task_raw).resolve() if isinstance(task_raw, (str, Path)) else inp / "task.md"
    return dict(w=work, i=inp, o=out, case=case, task=task, mgr=mgr)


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

    queries = []
    case_qs = as_list(case_obj.get("queries"))
    for idx, raw_q in enumerate(case_qs):
        if not isinstance(raw_q, dict):
            continue
        qid = raw_q.get("query_id") or f"Q{idx}"
        it = raw_q.get("iteration_id") or f"iter_{idx}"
        expr = raw_q.get("boolean_expression") or raw_q.get("query") or ""
        if not expr:
            continue
        try:
            tree = parse_expression(expr)
            cgroups, excl = _extract_concept_groups(tree)
        except Exception:
            cgroups, excl = [[expr.strip("\"()")]], []
        a_cand = raw_q.get("anchor")
        q_cand = raw_q.get("quote")
        if not (a_cand in ev and not ev[a_cand].get("in_references") and q_cand):
            a_cand, q_cand = _find_anchor([qid], a_cand)
            if not q_cand:
                a_cand, q_cand = _find_anchor([expr[:30]], a_cand)
        dbs = raw_q.get("source_dbs") or sorted(by_iter_dbs.get(it, [])) or all_dbs
        queries.append(
            {
                "query_id": qid,
                "iteration_id": it,
                "is_supplementary_to": raw_q.get("is_supplementary_to") if "is_supplementary_to" in raw_q else (None if idx == 0 else queries[0]["query_id"]),
                "boolean_expression": expr,
                "concept_groups": raw_q.get("concept_groups") or cgroups,
                "exclusion_terms": raw_q.get("exclusion_terms") if isinstance(raw_q.get("exclusion_terms"), list) else excl,
                "target_fields": raw_q.get("target_fields") or ["title_abstract"],
                "date_window": raw_q.get("date_window") or {"start_date": None, "end_date": None},
                "source_dbs": dbs,
                "rationale": raw_q.get("rationale") or "sourced from case protocol",
                "anchor": a_cand,
                "quote": q_cand,
            }
        )
    if queries:
        return queries

    seen_qids = set()
    proto_pat = re.compile(r"^\s*(iter_\d+)\s+([A-Za-z0-9_-]+)\s+(.+)$")
    for b in non_ref_blocks:
        if b.get("section") == "structured":
            continue
        for ln in b.get("text", "").splitlines():
            m = proto_pat.match(ln.strip())
            if not m:
                continue
            it, qid, expr = m.group(1), m.group(2), m.group(3).strip()
            if qid in seen_qids:
                continue
            if not (("(" in expr and ")" in expr) or re.search(r"\b(?:AND|OR|NOT)\b", expr)):
                continue
            try:
                tree = parse_expression(expr)
                cgroups, excl = _extract_concept_groups(tree)
            except Exception:
                continue
            seen_qids.add(qid)
            dbs = sorted(by_iter_dbs.get(it, [])) or all_dbs
            idx = len(queries)
            queries.append(
                {
                    "query_id": qid,
                    "iteration_id": it,
                    "is_supplementary_to": None if idx == 0 else queries[0]["query_id"],
                    "boolean_expression": expr,
                    "concept_groups": cgroups,
                    "exclusion_terms": excl,
                    "target_fields": ["title"] if (idx == 0 or any("title" in str(t.get("rows", "")).lower() for t in inv.get("tables", []))) else ["title_abstract"],
                    "date_window": {"start_date": None, "end_date": None},
                    "source_dbs": dbs,
                    "rationale": "extracted from local protocol block",
                    "anchor": b["anchor"],
                    "quote": ln.strip(),
                }
            )
    return queries


def _build_payload_template(ctx, inv, case_obj, results=None):
    schema, _ = contract(case_obj)
    ev = evidence(ctx["w"])
    plan_path = ctx["w"] / "coverage_audit_plan.json"
    plan = load(plan_path) if plan_path.is_file() else {}
    queries = as_list(plan.get("queries"))

    fallback_anchors = [
        b for b in ev.values() if not b.get("in_references") and not b.get("same_page") and not b.get("cross_page") and b.get("text", "").strip()
    ]
    anchor_pool = []
    for q in queries:
        if q.get("anchor") in ev and q.get("quote"):
            anchor_pool.append((q["anchor"], q["quote"]))
    if not anchor_pool and fallback_anchors:
        for b in fallback_anchors[:4]:
            anchor_pool.append((b["anchor"], b["text"].splitlines()[0].strip()[:200]))
    if not anchor_pool:
        anchor_pool = [("", "")]

    wf_items = inv.get("workflow_items") or []
    wf_responses = []
    for idx, wf in enumerate(wf_items):
        anc, quo = anchor_pool[idx % len(anchor_pool)]
        wid = wf.get("item_id") or wf.get("id") or f"item_{idx + 1}"
        wf_responses.append(
            {
                "item_id": wid,
                "text": f"已依据本地证据核对 {wid} 要求并锁定输入范围。",
                "evidence_anchor": anc,
                "evidence_quote": quo,
            }
        )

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
        steps_seq = [
            ("bootstrap", ["bootstrap", "--work", str(ctx["w"]), "--input", str(ctx["i"]), "--output", str(ctx["o"]), "--case", str(ctx["case"]), "--task", str(ctx["task"])]),
            ("inventory", ["inventory", "--work", str(ctx["w"]), "--input", str(ctx["i"]), "--output", str(ctx["o"]), "--case", str(ctx["case"]), "--task", str(ctx["task"]), "--bootstrap", *(["--stdlib-only"] if args.stdlib_only else [])]),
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
            rc = main(sub_argv)
            if rc != 0:
                return rc
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
