from coverage_reconciler import *

MATRIX = "canonical_ref_id raw_ref_ids title doi pmid pmcid arxiv_id published_year availability_status retracted_flag excluded_from_active_denominator baseline_hit_status baseline_matched_query_ids baseline_matched_source_dbs final_hit_status final_match_tier matched_iteration_id matched_search_raw_ids miss_category miss_attribution_details residual_status adjudicated_by_review evidence_anchor evidence_quote linked_claims".split()
AUDIT = "record_type item_id iteration_id query_id query_field date_window source_db identifier_anomaly before_hits_count after_hits_count added_unique_hits_count added_unique_ref_ids marginal_gain_rate iteration_verdict spinning_detected miss_category stopping_decision attribution_evidence evidence_anchor evidence_quote uncertainty_flags".split()


def csv_text(keys, rows):
    def cell(x):
        v = dump(x) if isinstance(x, (dict, list)) else "" if x is None else str(x)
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


def compile_batch(w, opts):
    inv = inventory(w)
    case = json.loads(decode(readable(Path(inv["input"]) / inv["case_path"]).read_bytes())[0])
    schema, notes = contract(case)
    r = reconcile(w, load(w / "coverage_audit_payload.json"))
    require(r == load(w / "reconciled_coverage_audit.json"), "reconcile drift")
    plan = load(w / "coverage_audit_plan.json")
    lockdata = load(w / "rules_lock.json")
    draft = readable(w / safe(opts["draft"])).read_text("utf8") if opts["draft"] else ""
    audit_prose(draft, r, inv["tables"])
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
    audit_prose(proj, r, inv["tables"])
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
    short = snippet(r)
    optional_issues = opts.get("optional_issues", [])
    partial = r["partial_required"] or r.get("status") == "partial" or bool(optional_issues)
    errors = []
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
    errors += invalid
    if "case_id" not in result:
        errors.append("case_id prohibited")
    state = "partial" if partial or errors else "complete"
    report = [
        "# 本地检索覆盖与遗漏审计",
        "## 1 参考集与版本",
        plan["research_question"],
        draft,
        "冻结 SHA-256 " + r["reference_set_sha256"],
        dump(r["reference_set_summary"]),
        "## 2 查询与来源",
    ]
    for q in plan["queries"]:
        report.append(dump(dict(q, ast=lockdata["query_asts"][q["query_id"]])))
    report += [
        "## 3 命中矩阵",
        short,
        "|文献|标题|基线|终态|级别|来源|",
        "|---|---|---|---|---|---|",
    ]
    for x in r["reference_coverage_matrix"]:
        report.append(
            "|"
            + "|".join(
                str(x[k] or "—").replace("|", "/").replace("\n", " ")
                for k in "canonical_ref_id title baseline_hit_status final_hit_status final_match_tier evidence_anchor".split()
            )
            + "|"
        )
    report += ["## 4 基线遗漏与净增"]
    audit = []
    for k, kind in [
        ("missed_records", "baseline_miss"),
        ("iteration_evaluations", "iteration"),
        ("residual_missed_records", "residual"),
    ]:
        if kind == "residual":
            report += ["## 5 停检与残余", r["stopping_decision"]]
        for x in r[k]:
            row = dict(
                x,
                item_id=x.get("canonical_ref_id", x["iteration_id"]),
                record_type=kind,
                stopping_decision=r["stopping_decision"],
                uncertainty_flags=r["blocking_issues"],
            )
            audit.append(row)
            report.append(
                dump(
                    {
                        key: v
                        for key, v in row.items()
                        if key not in ("query_checks", "identifier_anomaly")
                    }
                )
            )
    report += [
        "来源异常 " + dump(r["source_fault_disclosures"]),
        "## 6 守恒与复核",
        dump(c),
        dump(r["human_review_items"]),
        "仅反映提供的离线响应，缺席不能证明未收录。",
        dump(base["uncertainty"]),
        "## 7 复算与结论",
        "~~~mermaid",
        "flowchart LR",
        "Known --> Match --> Diagnose --> Rescue --> Review",
        "Review --> Match",
        "~~~",
        "--rollback-verify " + dump(rollback_info),
    ]
    for x in r["claims"]:
        line = (
            f"[{x['claim_id']}] {x['text'] if 'text' in x else x['answer']} {x['evidence_anchor']} "
            + x["evidence_quote"]
        )
        if not opts["append"] and x["claim_id"] not in draft:
            errors.append("missing draft claim " + x["claim_id"])
        report.append(line)
    for x in r["workflow_responses"]:
        report.append(dump(x))
    brief = (
        f"{state} · {short}\n"
        + ("仅限本地响应。" if r["coverage_computable"] else "无有效独立分母，覆盖率不可计算。")
        + " ".join(r["blocking_issues"] + optional_issues)[:100]
        + "\nresult.json · report.md · reference_coverage_matrix.csv · iteration_and_miss_audit.csv · tool_trace.json · final_reply_brief.md\n"
    )
    return dict(
        options=opts,
        result=result,
        report="\n\n".join(report).replace("|\n\n|", "|\n|") + "\n",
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
    c = compile_batch(w, opts)
    write(w / "candidate.json", c)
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
    trace(w, "contract_compile", opts, c)
    write(o / "tool_trace.json", lines(w / "tool_trace.jsonl"))
    print(c["status"], digest(c))


if __name__ == "__main__":
    run(main)
