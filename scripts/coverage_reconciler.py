from coverage_and_miss_analyzer import *


def conservation(r):
    c = r["conservation_summary"]
    rows = r["reference_coverage_matrix"]
    require(
        c["total_raw_reference_entries"]
        == len(rows) + c["reference_dedup_merged_count"] + c["reference_corrupt_count"]
        and len(rows)
        == c["canonical_reference_works"]
        == c["eligible_reference_count"] + c["retracted_excluded_count"],
        "reference balance",
    )
    require(
        c["total_raw_search_records"]
        == c["canonical_search_works"]
        + c["search_dedup_merged_count"]
        + c["search_corrupt_count"],
        "candidate balance",
    )
    ids = {x["canonical_ref_id"] for x in rows if not x["excluded_from_active_denominator"]}
    require(len(ids) == c["eligible_reference_count"], "unique denominator")
    seen = set()
    for j, x in enumerate(r["iteration_evaluations"]):
        h = {
            z["canonical_ref_id"]
            for z in rows
            if any(m["iteration_id"] == x["iteration_id"] for m in z["matches"])
        }
        gain = h - seen
        require(
            sorted(gain) == x["added_unique_ref_ids"]
            and len(gain) == x["added_unique_hits_count"]
            and x["before_hits_count"] == len(seen)
            and x["missed_before_count"] == len(ids - seen),
            "net additions",
        )
        if j and not gain:
            require(
                x["iteration_verdict"] == "no_marginal_gain"
                and (x["expanded_scope"] or x["spinning_detected"]),
                "spin",
            )
        seen.update(h)
        require(
            x["after_hits_count"] == len(seen) and x["missed_after_count"] == len(ids - seen),
            "iteration balance",
        )
        if not j:
            base = seen.copy()
    for key, hits, hn, mn, cn in [
        (
            "missed_records",
            base,
            "baseline_hits_count",
            "baseline_missed_count",
            "baseline_miss_category_counts",
        ),
        (
            "residual_missed_records",
            seen,
            "final_hits_count",
            "residual_missed_count",
            "residual_miss_category_counts",
        ),
    ]:
        misses = r[key]
        require(
            len(hits) == c[hn]
            and len(ids) == len(hits) + len(misses)
            and len(misses) == c[mn] == sum(c[cn].values())
            and {x["canonical_ref_id"] for x in misses} == ids - hits,
            "miss balance",
        )
        for m in misses:
            require(
                all(
                    m.get(k)
                    for k in "query_id query_field date_window source_db identifier_anomaly attribution_evidence evidence_anchor evidence_quote".split()
                )
                and m["miss_category"] in RULES["miss_categories"],
                "attribution",
            )
    require(
        len(seen)
        == sum(c[k + "_hits_count"] for k in ["exact_id", "fuzzy_biblio", "manual_adjudicated"])
        == len(base) + sum(x["added_unique_hits_count"] for x in r["iteration_evaluations"][1:]),
        "final balance",
    )


def table_count(subject, tables):
    label = re.sub(r"\s+", "", subject).upper()
    named = [t for t in tables if label == str(t.get("name", "")).upper()]
    if len(named) == 1:
        return len(named[0]["rows"])
    # Unnamed tables can be cited by position. Figures require an explicit name.
    index = int(label[1:]) - 1
    if not named and label[0] != "F" and 0 <= index < len(tables):
        table = tables[index]
        if not re.fullmatch(r"[TF表]\s*\d+", table["name"], re.I):
            return len(table["rows"])
    return None


def verify_coverage_numbers(value, r, tables=None):
    c = r.get("conservation_summary", r)
    rounds = r.get("iteration_evaluations", [])
    if tables is None:
        tables = r.get("tables_index", [])
    errors = []
    metrics = {
        "eligible_reference_count": r"有效参考(?:集)?(?:纳入|计)?|活跃分母|参考集(?:纳入|总数|共计?|合计|总计|规模)|分母",
        "total_raw_reference_entries": r"原始参考(?:条目|记录)",
        "canonical_reference_works": r"规范参考(?:条目|文献|实体)|矩阵\s*保留",
        "baseline_hits_count": r"基线命中|初检命中",
        "baseline_missed_count": r"基线(?:漏检|遗漏)",
        "residual_missed_count": r"(?:残余|最终)(?:漏检|遗漏)(?:记录)?(?:保留)?",
        "final_hits_count": r"最终命中|总命中|命中总数",
        "total_added_unique_hits_count": r"(?:总|累计)?净增(?:命中)?|新增命中",
        "retracted_excluded_count": r"撤稿剔除",
    }
    for key, v in c.items():
        if type(v) is int:
            metrics.setdefault(key, re.escape(key))
    local_keys = {
        "baseline_hits_count": "before_hits_count",
        "baseline_missed_count": "missed_before_count",
        "final_hits_count": "after_hits_count",
        "residual_missed_count": "missed_after_count",
        "total_added_unique_hits_count": "added_unique_hits_count",
    }

    def count_pattern(scoped):
        labels = metrics.copy()
        if scoped:
            labels["final_hits_count"] += r"|累计命中|命中"
            labels["residual_missed_count"] += r"|残余|遗漏|漏检"
            labels["total_added_unique_hits_count"] += r"|新增"
            for key, field in local_keys.items():
                labels[key] += "|" + field
        # Consume a complete label once, so 基线命中总数 cannot also match 命中总数.
        alternatives = "|".join(
            f"(?P<{key}>(?<![a-z0-9_]){key}|{pattern})" for key, pattern in labels.items()
        )
        return re.compile(
            "(?:" + alternatives + r")\s*(?:文献|记录)?\s*(?:总数|总计|共计?|合计|数)?"
            r"\s*(?:为|是|=|:|：)?\s*(?P<count>\d+)(?!\d|\s*[%％年月日天])",
            re.I,
        )

    counts = count_pattern(False), count_pattern(True)
    queries = sum(len(many(x.get("query_id"))) for x in rounds[1:])
    for s in prose(value):
        for part in re.split(r"[，,;；。！？\n]|(?<![a-z0-9_])(?=iter_?\d+)", s, flags=re.I):
            local = re.search(TAX["LOCAL_SUBJECT"], part, re.I)
            subject = re.search(r"(?<![a-z0-9_])iter_?(\d+)(?![a-z0-9_])", part, re.I)
            scoped = next(
                (
                    x
                    for x in rounds
                    if subject and x["iteration_id"].lower().replace("_", "") == "iter" + subject[1]
                ),
                None,
            )
            if re.search(r"总体|全局|\b(?:overall|global|total)\b", part, re.I):
                subject = scoped = None
            for m in re.finditer(
                r"(?<![\d.])(?:100\s*[%％]|1\.0)\s*的?(?:覆盖|coverage)", part, re.I
            ):
                denominator = c.get("eligible_reference_count")
                hits = scoped["after_hits_count"] if scoped else c.get("final_hits_count")
                if not denominator:
                    errors.append("no denominator")
                elif hits != denominator and not negated(part[: m.start()]):
                    errors.append(m[0])
            for m in re.finditer(
                r"(baseline_coverage_rate|final_coverage_rate|coverage_rate|coverage rate|(?:最终|基线)?覆盖率)\s*(?:已达|达到|为|=|:|：)?\s*(\d+(?:\.\d+)?)\s*([%％]?)",
                part,
                re.I,
            ):
                expected = c.get(
                    "baseline_coverage_rate"
                    if m[1].startswith(("基线", "baseline"))
                    else "final_coverage_rate"
                )
                if subject:
                    field = (
                        "before_hits_count"
                        if m[1].lower().startswith(("基线", "baseline"))
                        else "after_hits_count"
                    )
                    expected = (
                        rate(scoped[field], c.get("eligible_reference_count", 0))
                        if scoped
                        else None
                    )
                if expected is None or abs(float(m[2]) / (100 if m[3] else 1) - expected) > 0.005:
                    errors.append(m[0])
            clean = re.sub(TAX["whitelist"], " ", part)
            # Identify the counted object before interpreting a verb like 新增.
            for m in re.finditer(
                r"(新增|净增|纳入|保留)\s*(\d+)\s*(?:条|项|篇|个)?\s*"
                r"(查询式?|残余(?:漏检|遗漏)|规范文献|文献符合标准)",
                clean,
            ):
                if m[3].startswith("查询"):
                    expected = len(many(scoped["query_id"])) if scoped else queries
                elif m[3].startswith("残余"):
                    expected = (
                        scoped["missed_after_count"] if scoped else c.get("residual_missed_count")
                    )
                elif m[3] == "规范文献":
                    expected = c.get("canonical_reference_works")
                else:
                    expected = c.get("eligible_reference_count")
                if expected != int(m[2]):
                    errors.append(m[0])
            clean = re.sub(r"(?:新增|净增)\s*\d+\s*(?:条|项|个)?\s*查询式?", " ", clean)
            for m in re.finditer(
                r"(?<![a-z0-9_])([TF]\d+|表\s*\d+)\s*(?:保留|纳入|共计?|行数|记录数|[（(]?\s*n\s*=)"
                r"\s*(?:为|是|=|:|：)?\s*(\d+)",
                clean,
                re.I,
            ):
                if table_count(m[1], tables) != int(m[2]):
                    errors.append(m[0])
            for m in counts[bool(subject)].finditer(clean):
                key = next(k for k in metrics if m[k] is not None)
                expected = c.get(key)
                if subject and key in local_keys:
                    expected = scoped[local_keys[key]] if scoped else None
                if expected != int(m["count"]):
                    errors.append(m[0])
            for m in re.finditer(r"(?<!\w)n\s*=\s*(\d+)", clean):
                if (
                    not local
                    and not re.search(r"\w+\s*\(\s*n\s*=", clean)
                    and int(m[1]) not in [v for v in c.values() if type(v) == int]
                ):
                    errors.append(m[0])
        for clause in clauses(s):
            targets = [
                x
                for x in rounds
                if any(
                    re.search(r"(?<![a-z0-9_])" + re.escape(label) + r"(?![a-z0-9_])", clause, re.I)
                    for label in [x["iteration_id"], *many(x.get("query_id"))]
                )
            ]
            overall = re.search(r"总体|整体|全局|累计|总计|\boverall\b", clause, re.I)
            bad = any(x["iteration_verdict"] == "no_marginal_gain" for x in (targets or rounds))
            for m in re.finditer(
                r"(?:遗漏|漏检)(?:率|数)?(?:已经|已|明显|显著|有所)?(?:减少|下降|降低)|覆盖率?(?:已经|已|显著|有所)?(?:提升|上升|提高|改善)|coverage (?:increased|improved)|fewer misses|effective_gain",
                clause,
                re.I,
            ):
                if negated(clause[: m.start()]):
                    continue
                if not c.get("total_added_unique_hits_count") or (bad and (targets or not overall)):
                    errors.append("unsupported gain " + m[0])
    return errors


def audit_prose(value, r, tables=None):
    errors = overclaim_scan(value) + verify_coverage_numbers(value, r, tables)
    require(not errors, "unsafe prose " + str(errors[:4]))


def recompute(w):
    s = load(w / "coverage_snapshot.json")
    rebuilt, r = snapshot(w, s["overlay"])
    require(s == rebuilt and r == load(w / "coverage_analysis_results.json"), "analysis drift")
    conservation(r)
    return r


def reconcile(w, payload):
    inv = inventory(w)
    r = recompute(w)
    ev = evidence(w)
    for k in [
        "reference_coverage_matrix",
        "missed_records",
        "residual_missed_records",
        "iteration_evaluations",
        "source_fault_disclosures",
        "human_review_items",
    ]:
        if k not in payload or payload[k] is None:
            payload[k] = r[k]
        require(payload[k] == r[k], "ledger mismatch " + k)
        for row in r[k]:
            prove(row, ev)
    for k in ("claims", "workflow_responses", "uncertainty"):
        if payload.get(k) is None:
            payload[k] = []
    if payload.get("contract_values") is None:
        payload["contract_values"] = {}
    check_schema(payload, "coverage_audit_payload")
    for k, v in payload.items():
        if k in r:
            require(v == r[k], "computed field changed " + k)
        elif k in r["conservation_summary"]:
            require(v == r["conservation_summary"][k], "metric override")
        elif k == "coverage_rate":
            require(v == r["conservation_summary"]["final_coverage_rate"], "rate override")
        elif k not in {
            "claims",
            "workflow_responses",
            "contract_values",
            "uncertainty",
            "status",
            "advisory_issues",
            "text_spec",
            "title",
            "year",
            "version",
        }:
            audit_prose(v, r, inv["tables"])
    claims = payload["claims"]
    responses = payload["workflow_responses"]
    require(set(RULES["claims"]) <= {x["category"] for x in claims}, "missing claim category")
    require(
        {x["item_id"] for x in inv["workflow_items"]}
        <= {str(x.get("item_id") or x.get("workflow_id") or x.get("id")) for x in responses},
        "missing workflow response",
    )
    for x in claims + responses:
        prove(x, ev)
        t = x.get("text") or x.get("answer") or x.get("response")
        require(
            isinstance(t, str) and t.strip() and len(t.splitlines()) == 1,
            "one line per assertion",
        )
        audit_prose(x, r, inv["tables"])
    require(len({x["claim_id"] for x in claims}) == len(claims), "claim IDs")
    extra = payload["contract_values"]
    for k, v in extra.items():
        if k in r:
            require(v == r[k], "contract override")
        if k in r["conservation_summary"]:
            require(v == r["conservation_summary"][k], "metric override")
        if k == "coverage_rate":
            require(v == r["conservation_summary"]["final_coverage_rate"], "rate override")
    audit_prose(extra, r, inv["tables"])
    require(not r["partial_required"] or payload.get("status") != "complete", "dishonest status")
    return {**payload, **r}


def snippet(r):
    c = r["conservation_summary"]
    return "；".join(
        f"{k}={c[k]}"
        for k in [
            "eligible_reference_count",
            "baseline_hits_count",
            "final_hits_count",
            "residual_missed_count",
        ]
    )


def main():
    a = parser("payload").parse_args()
    w = a.work
    payload = load(a.payload or w / "coverage_audit_payload.json")
    r = reconcile(w, payload)
    if (w / "draft.md").is_file():
        audit_prose(readable(w / "draft.md").read_text(), r, inventory(w)["tables"])
    audit_prose(snippet(r), r)
    write(w / "coverage_audit_payload.json", payload)
    write(w / "reconciled_coverage_audit.json", r)
    write(w / "verified_coverage_snippet.md", snippet(r))
    trace(w, "coverage_reconcile", payload, r)
    print(snippet(r))


if __name__ == "__main__":
    run(main)
