from query_and_iteration_auditor import *
from coverage_corpus_inventory import scan


# BEGIN PORTABLE
def rate(n, d):
    return float(Decimal(n) / Decimal(d)) if d else None


def present(term, s):
    key = norm(term)
    return bool(
        key and (key in s if re.search("[一-鿿]", key) else " " + key + " " in " " + s + " ")
    )


def evaluate(node, s, positive=False):
    op = node[0]
    if op == "TERM":
        return present(node[1], s)
    if op == "NOT":
        return positive or not evaluate(node[1], s)
    a = evaluate(node[1], s, positive)
    b = evaluate(node[2], s, positive)
    return (a and b) if op == "AND" else (a or b)


def bounds(q):
    d = q["date_window"]
    return d["start_date"] or "0001-01-01", d["end_date"] or "9999-12-31"


def fieldset(q):
    return {
        z
        for x in q["target_fields"]
        for z in (
            ["title", "abstract"]
            if x.lower() in ("title_abstract", "title/abstract", "tiab")
            else [x.lower()]
        )
    }


def check_query(r, q, tree, hits, faults):
    fields = fieldset(q)
    i = q["iteration_id"]
    scope = {
        k: norm(r.get(k)) for k in sorted(fields | {"title", "abstract", "keywords", "fulltext"})
    }
    narrow = " ".join(scope[k] for k in sorted(fields))
    broad = " ".join(scope.values())
    positive = evaluate(tree, broad, True)
    missing = [g for g in q["concept_groups"] if not any(present(t, broad) for t in g)]

    def excluded(node):
        if node[0] == "TERM":
            return []
        if node[0] == "NOT":
            return (
                [node[1][1] if node[1][0] == "TERM" else dump(node[1])]
                if evaluate(node[1], broad)
                else []
            )
        return excluded(node[1]) + excluded(node[2])

    negative = [t for t in q["exclusion_terms"] if present(t, broad)]
    if not evaluate(tree, broad):
        negative = sorted(set(negative + excluded(tree)))
    start, end = bounds(q)
    d = r["published_date"][:10]
    outside = bool(d and (d < start[: len(d)] or d > end[: len(d)]))
    dbs = [x.lower() for x in q["source_dbs"]]
    batch = [
        x
        for x in hits
        if x["iteration_id"] == i
        and x["source_db"] in dbs
        and x.get("query_id", q["query_id"]) == q["query_id"]
    ]
    near = [
        x
        for x in batch
        if similarities(x, r) >= 0.85 or any(x[k] == r[k] for k in shared_keys(x, r))
    ]
    broken = [
        x
        for x in faults
        if x["iteration_id"] == i
        and x["source_db"] in dbs
        and x.get("query_id", q["query_id"]) == q["query_id"]
        and not x["resolved"]
    ]
    anomaly = dict(
        reference={k: r[k] for k in RULES["matching"]["keys"] if r[k]},
        errors=r["identifier_errors"],
        suspects=[
            dict(
                raw_id=x["raw_id"],
                conflicts=conflict(r, x),
                identifiers={k: x[k] for k in RULES["matching"]["keys"] if x[k]},
                errors=x["identifier_errors"],
                title_similarity=similarities(x, r),
            )
            for x in near
        ],
    )
    detail = dict(
        query=q["boolean_expression"],
        query_anchor=q["anchor"],
        query_quote=q["quote"],
        published_date=d,
        actual_title=r["title"],
        missing_groups=missing,
        excluded_terms=negative,
        narrow_match=evaluate(tree, narrow),
        broad_match=evaluate(tree, broad),
        term_locations={
            t: [k for k, s in scope.items() if present(t, s)]
            for g in q["concept_groups"]
            for t in g
        },
        offline_record_counts=dict(Counter(x["source_db"] for x in batch)),
        faults=broken,
    )
    if outside and positive:
        k = 2
    elif positive and (negative or not evaluate(tree, broad)):
        k = 5
    elif positive and not evaluate(tree, narrow):
        k = 1
    elif missing and len(missing) < len(q["concept_groups"]) and not outside:
        k = 0
    elif near or r["identifier_errors"] or not anomaly["reference"]:
        k = 4
    elif broken:
        k = 6
    elif positive and batch and (d or not any(q["date_window"].values())):
        k = 3
    else:
        k = 7
    action = [
        "扩充缺失概念的同义表达",
        "放宽到摘要或关键词",
        "复查发表日期并扩窗",
        "仅限本地响应缺席，核对其他库",
        "核对双方原始标识与作者",
        "复查排除词语境",
        "恢复受阻批次后重新导入",
        "材料不足，人工核查原记录",
    ][k]
    return dict(
        canonical_ref_id=r["canonical_ref_id"],
        iteration_id=i,
        miss_category=RULES["miss_categories"][k],
        query_id=q["query_id"],
        query_field=",".join(q["target_fields"]),
        date_window=q["date_window"],
        source_db=broken[0]["source_db"] if k == 6 else ",".join(dbs),
        identifier_anomaly=anomaly,
        attribution_evidence=detail,
        evidence_anchor=r["evidence_anchor"],
        evidence_quote=r["evidence_quote"],
        residual_explanation=action,
    )


def diagnose_miss(r, queries, trees, hits, faults):
    rows = [check_query(r, q, trees[q["query_id"]], hits, faults) for q in queries]
    priority = [RULES["miss_categories"][i] for i in [4, 6, 3, 1, 2, 5, 0, 7]]
    best = min(rows, key=lambda x: priority.index(x["miss_category"]))
    return dict(best, query_checks=rows)


def evaluate_iterations(order, queries, by_round, ids):
    seen = set()
    rows = []
    prior = []
    for j, it in enumerate(order):
        qs = [q for q in queries if q["iteration_id"] == it]
        expanded = any(
            not any(
                fieldset(q) <= fieldset(p)
                and set(map(str.lower, q["source_dbs"])) <= set(map(str.lower, p["source_dbs"]))
                and bounds(q)[0] >= bounds(p)[0]
                and bounds(q)[1] <= bounds(p)[1]
                for p in prior
            )
            for q in qs
        )
        h = set(by_round[it])
        added = h - seen
        n = len(added)
        before = len(ids - seen)
        rows.append(
            dict(
                iteration_id=it,
                query_id=[q["query_id"] for q in qs],
                query_field=[q["target_fields"] for q in qs],
                date_window=[q["date_window"] for q in qs],
                source_db=[q["source_dbs"] for q in qs],
                before_hits_count=len(seen),
                after_hits_count=len(seen | h),
                hit_ref_ids=sorted(h),
                added_unique_ref_ids=sorted(added),
                added_unique_hits_count=n,
                duplicate_only_hits_count=len(h & seen),
                missed_before_count=before,
                missed_after_count=before - n,
                marginal_gain_rate=rate(n, before) or 0.0,
                iteration_verdict="baseline_initial"
                if not j
                else "effective_gain"
                if n
                else "no_marginal_gain",
                spinning_detected=bool(j and not n and not expanded),
                expanded_scope=expanded,
                evidence_anchor=qs[0]["anchor"],
                evidence_quote=qs[0]["quote"],
            )
        )
        seen |= h
        prior.extend(qs)
    return rows


def compute(s):
    s = strip_private_raw_fields(s)
    plan = s["plan"]
    qs = plan["queries"]
    policy = plan["iteration_policy"]
    order = s["order"]
    frozen = freeze(s["references"], plan["reference_set_source_policy"])
    require(frozen["reference_set_sha256"] == s["reference_set_sha256"], "reference mismatch")
    refs = frozen.pop("canonical_refs")
    badrefs = frozen.pop("corrupt_references")
    active = {r["canonical_ref_id"]: r for r in refs if not r["retracted_flag"]}
    groups, bad = cluster(s["hits"], False)
    hits = [x for g in groups for x in g["members"]]
    by = {it: defaultdict(list) for it in order}
    issues = list(dict.fromkeys(frozen["issues"] + s["issues"]))
    faults = list(s["faults"])
    if any(not x["resolved"] for x in faults):
        issues.append("unresolved_source_fault")
    if not hits:
        issues.append("empty_search_results")
    for r in active.values():
        if r["availability_status"] == "unavailable_fulltext":
            faults.append(
                dict(
                    status="unavailable_fulltext",
                    canonical_ref_id=r["canonical_ref_id"],
                    asset_id=r["asset_id"],
                    resolved=False,
                    evidence_anchor=r["evidence_anchor"],
                    evidence_quote=r["evidence_quote"],
                )
            )
    tiers = RULES["matching"]["tiers"]

    def link(x, tier):
        return dict(
            search_raw_id=x["raw_id"],
            iteration_id=x["iteration_id"],
            query_ids=[
                q["query_id"]
                for q in qs
                if q["iteration_id"] == x["iteration_id"]
                and x["source_db"] in map(str.lower, q["source_dbs"])
                and (not x.get("query_id") or q["query_id"] == x["query_id"])
            ],
            source_db=x["source_db"],
            tier=tier,
            evidence_anchor=x["evidence_anchor"],
            evidence_quote=x["evidence_quote"],
        )

    for x in hits:
        i = x["iteration_id"]
        if i not in by or not link(x, "")["query_ids"]:
            issues.append("unbound_search_record:" + x["raw_id"])
            continue
        options = [(tier, k) for k, r in active.items() if (tier := match(r, x))]
        exact = [z for z in options if z[0] == tiers[0]]
        options = exact or options
        if len(options) == 1:
            tier, k = options[0]
            by[i][k].append(link(x, tier))
        elif options:
            issues.append("ambiguous:" + x["raw_id"])
    review = {}
    agreements = []
    for item in s["overlay"]:
        k = item["canonical_ref_id"]
        r = active[k]
        require(k not in review, "duplicate review")
        review[k] = item
        rid = item.get("search_raw_id") or item.get("matched_search_raw_id")
        old = any(k in by[i] for i in order)
        choice = item.get("decision", "confirm_hit" if rid else "review")
        if choice in ("hit", "confirm_hit", "L3_MANUAL_ADJUDICATED", "matched"):
            x = next((x for x in hits if x["raw_id"] == rid), None)
            require(
                x and link(x, "")["query_ids"] and (match(r, x) or similarities(r, x) >= 0.8),
                "unsupported manual hit",
            )
            require(
                not any(
                    other != k and any(z["search_raw_id"] == rid for z in zs)
                    for other, zs in by[x["iteration_id"]].items()
                ),
                "duplicate assignment",
            )
            by[x["iteration_id"]][k] = [link(x, tiers[2])]
            agreements.append(old)
        elif choice in ("miss", "confirm_miss", "missed"):
            for i in order:
                by[i].pop(k, None)
            agreements.append(not old)
        else:
            require(
                choice in ("review", "change_anchor", "confirm", "revise_category"),
                "review decision",
            )
        if item.get("miss_category"):
            require(
                item.get("rationale")
                and item.get("iteration_id", order[-1]) in (order[0], order[-1]),
                "category review needs scope and rationale",
            )
            require(item["miss_category"] in RULES["miss_categories"], "unknown category")
        r.update(evidence_anchor=item["evidence_anchor"], evidence_quote=item["evidence_quote"])
    ids = set(active)
    iterations = evaluate_iterations(order, qs, by, ids)
    matrix = []
    missed = []
    residual = []
    counts = Counter()

    def diagnose(r, i):
        m = diagnose_miss(
            r, [q for q in qs if q["iteration_id"] == i], s["trees"], hits, s["faults"]
        )
        item = review.get(r["canonical_ref_id"], {})
        if item.get("miss_category") and i == item.get("iteration_id", order[-1]):
            agreements.append(m["miss_category"] == item["miss_category"])
            m.update(
                original_category=m["miss_category"],
                miss_category=item["miss_category"],
                residual_explanation=item["rationale"],
            )
        return m

    for r in refs:
        k = r["canonical_ref_id"]
        excluded = k not in ids
        first = by[order[0]].get(k, [])
        links = [z for i in order for z in by[i].get(k, [])]
        tier = min(
            (x["tier"] for x in links),
            key=lambda t: 0 if t == tiers[2] else tiers.index(t) + 1,
            default=None,
        )
        if tier:
            counts[tier] += 1
        m = None
        if not excluded and not first:
            m = diagnose(r, order[0])
            missed.append(m)
            if not links:
                residual.append(diagnose(r, order[-1]) if len(order) > 1 else m)
        row = {
            f: r[f]
            for f in "canonical_ref_id raw_ref_ids title authors doi pmid pmcid arxiv_id openalex_id published_year availability_status fulltext_verifiable retracted_flag identifier_conflict evidence_anchor evidence_quote".split()
        }
        matrix.append(
            dict(
                row,
                inclusion_reason=r["inclusion_reason"] or "independent list " + r["asset_id"],
                excluded_from_active_denominator=excluded,
                baseline_hit_status="excluded" if excluded else "hit" if first else "missed",
                baseline_matched_query_ids=sorted({q for x in first for q in x["query_ids"]}),
                baseline_matched_source_dbs=sorted({x["source_db"] for x in first}),
                final_hit_status="excluded" if excluded else "hit" if links else "missed",
                final_match_tier=tier,
                matched_iteration_id=links[0]["iteration_id"] if links else None,
                matched_search_raw_ids=[x["search_raw_id"] for x in links],
                matches=links,
                miss_category=m and m["miss_category"],
                miss_attribution_details=m,
                residual_status="excluded" if excluded else "covered" if links else "residual",
                adjudicated_by_review=k in review,
            )
        )
    total = len(ids)
    base = total - len(missed)
    final = total - len(residual)
    summary = {k: v for k, v in frozen.items() if type(v) == int}
    summary.update(
        total_raw_search_records=len(s["hits"]),
        search_dedup_merged_count=len(hits) - len(groups),
        canonical_search_works=len(groups),
        search_corrupt_count=len(bad),
        baseline_hits_count=base,
        baseline_missed_count=len(missed),
        final_hits_count=final,
        residual_missed_count=len(residual),
        total_added_unique_hits_count=final - base,
        exact_id_hits_count=counts[tiers[0]],
        fuzzy_biblio_hits_count=counts[tiers[1]],
        manual_adjudicated_hits_count=counts[tiers[2]],
        total_iterations_count=len(order),
        spinning_iterations_count=sum(x["spinning_detected"] for x in iterations),
        baseline_coverage_rate=rate(base, total),
        final_coverage_rate=rate(final, total),
        residual_miss_rate=rate(len(residual), total),
        adjudication_agreement_rate=rate(sum(agreements), len(agreements)),
        baseline_miss_category_counts=dict(Counter(x["miss_category"] for x in missed)),
        residual_miss_category_counts=dict(Counter(x["miss_category"] for x in residual)),
    )
    stop = (
        0
        if total and not residual
        else 3
        if len(order) >= policy.get("max_iterations", len(order))
        else 1
        if iterations[-1]["iteration_verdict"] == "no_marginal_gain"
        else 2
        if residual and all(x["miss_category"] != "UNRESOLVED_RESIDUAL" for x in residual)
        else 4
    )
    for g in groups:
        raws = {x["raw_id"] for x in g["members"]}
        g["matched_refs"] = [
            x["canonical_ref_id"]
            for x in matrix
            if raws.intersection(x["matched_search_raw_ids"])
        ]
        g["screening_reason"] = (
            "matched independent work"
            if g["matched_refs"]
            else "outside known hits; relevance undetermined"
        )
        g["search_iteration_ids"] = sorted({x["iteration_id"] for x in g["members"]})
    groups.sort(key=lambda g: (not g["matched_refs"], g["canonical_id"]))
    for rank, g in enumerate(groups, 1):
        g["rank"] = rank
    return dict(
        reference_set_summary=frozen,
        reference_set_sha256=s["reference_set_sha256"],
        reference_set_independent=bool(refs),
        coverage_computable=bool(total),
        partial_required=bool(issues),
        blocking_issues=sorted(set(issues)),
        conservation_summary=summary,
        reference_coverage_matrix=matrix,
        missed_records=missed,
        residual_missed_records=residual,
        iteration_evaluations=iterations,
        source_fault_disclosures=faults,
        human_review_items=s["overlay"],
        stopping_decision=RULES["iteration_rules"]["stopping_decisions"][stop],
        search_candidates=groups,
        corrupt_records=badrefs + bad,
    )


# END PORTABLE


def snapshot(w, overlay):
    inv = inventory(w)
    plan = load(w / "coverage_audit_plan.json")
    frozen = load(w / "frozen_reference_set.json")
    rules = lock(w, plan, inv)
    require(rules == load(w / "rules_lock.json"), "rules_lock drift")
    ev = evidence(w)
    for item in overlay:
        r = next(
            r
            for r in frozen["canonical_refs"]
            if r["canonical_ref_id"] == item["canonical_ref_id"]
        )
        members = r["members"] + [
            x
            for x in inv["hits"]
            if x["raw_id"] == (item.get("search_raw_id") or item.get("matched_search_raw_id"))
        ]
        prove(item, ev, {x["asset_id"] for x in members})
        block = ev[item["evidence_anchor"]]
        if block["section"] != "structured" and any(
            x["asset_id"] == block["asset_id"] and x not in members
            for x in inv["references"] + inv["hits"]
        ):
            require(
                any(
                    norm(x.get(k)) and norm(x[k]) in norm(item["evidence_quote"])
                    for x in members
                    for k in ("title", "doi", "pmid", "arxiv_id", "openalex_id")
                ),
                "ambiguous entity anchor",
            )
        if block["section"] == "structured":
            require(
                item["evidence_anchor"] in {x["evidence_anchor"] for x in members},
                "different record",
            )
        require(not overclaim_scan(item.get("rationale", "")), "unsafe review")
    s = dict(
        plan=plan,
        references=inv["references"],
        hits=inv["hits"],
        issues=inv["issues"],
        faults=inv["faults"],
        trees=rules["query_asts"],
        order=rules["iteration_order"],
        reference_set_sha256=frozen["reference_set_sha256"],
        overlay=overlay,
    )
    result = compute(s)
    return dict(s, expected_sha256=digest(result)), result


def repro():
    def section(file, start, end):
        return (ROOT / "scripts" / file).read_text().split(start, 1)[1].split(end, 1)[0]

    return (
        '"""Recompute the local coverage ledger. Run with python3 -B -I."""\n'
        + section("common.py", 'readers."""', "def now()")
        + "\nRULES="
        + repr(RULES)
        + "\n"
        + section("common.py", "# BEGIN PORTABLE", "# END PORTABLE")
        + section("reference_set_builder.py", "# BEGIN PORTABLE", "# END PORTABLE")
        + section("coverage_and_miss_analyzer.py", "# BEGIN PORTABLE", "# END PORTABLE")
        + """
def verify():
 s=json.loads(Path(__file__).with_name('coverage_snapshot.json').read_text('utf8'))
 h=digest(compute(s))
 require(h==s['expected_sha256'],'replay mismatch')
 print(h)
if __name__=='__main__':verify()
"""
    )


def rollback(w, inv):
    manifest = load(w / "snapshot_manifest.json")
    i = Path(inv["input"])
    require(
        digest(manifest) == inv["manifest_sha256"] and manifest == scan(i, inv["exclude"]),
        "input drift",
    )
    count = 0
    with tempfile.TemporaryDirectory() as tmp:
        for rel, m in manifest.items():
            if "sha256" not in m:
                continue
            p = Path(tmp).resolve() / safe(rel)
            with atomic(p) as t:
                shutil.copyfile(readable(w / "snapshots/raw" / rel), t)
            require(sha(p) == m["sha256"], "restore mismatch")
            count += 1
    return dict(verified=True, hash_match_rate=1.0, files=count, manifest_sha256=digest(manifest))


def main():
    p = parser("review-overlay")
    p.add_argument("--rollback-verify", action="store_true")
    a = p.parse_args()
    w = a.work
    inv = inventory(w)
    if a.rollback_verify:
        r = rollback(w, inv)
        write(w / "rollback_verification.json", r)
        trace(w, "coverage_rollback_verify", inv["manifest_sha256"], r, **r)
        print(dump(r))
        return
    overlay = load(a.review_overlay) if a.review_overlay else []
    if isinstance(overlay, dict):
        overlay = next(
            (
                overlay[k] or []
                for k in ("reviews", "items", "human_review_items", "adjudications", "overrides")
                if k in overlay
            ),
            [overlay] if overlay else [],
        )
    s, r = snapshot(w, overlay)
    for file, x in [
        ("coverage_snapshot.json", s),
        ("coverage_analysis_results.json", r),
        ("repro_coverage_audit.py", repro()),
    ]:
        write(w / file, x)
    trace(w, "coverage_miss_analysis", s, r)
    print(s["expected_sha256"], r["stopping_decision"])


if __name__ == "__main__":
    run(main)
