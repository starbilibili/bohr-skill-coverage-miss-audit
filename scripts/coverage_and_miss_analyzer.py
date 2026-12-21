from common import *

if __name__ != "__main__" or "--rollback-verify" not in sys.argv:
    from query_and_iteration_auditor import *


# BEGIN PORTABLE
def rate(n, d):
    return float(Decimal(n) / Decimal(d)) if d else None


CJK_RX = re.compile("[一-鿿]")


def present(term, s):
    key = norm(term)
    return bool(
        key and (key in s if CJK_RX.search(key) else " " + key + " " in " " + s + " ")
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


def _date_outside(d_raw, start, end):
    d = txt(d_raw)[:10]
    if not d:
        return False
    lo = hi = d
    if len(d) == 4:
        lo, hi = d + "-01-01", d + "-12-31"
    elif len(d) == 7:
        lo = d + "-01"
        try:
            first = datetime.date.fromisoformat(lo)
        except ValueError:
            return True
        if first.month == 12:
            hi = d + "-31"
        else:
            hi = (first.replace(month=first.month + 1) - datetime.timedelta(days=1)).isoformat()
    return lo < start or hi > end


def variant_present(term, s):
    key = norm(term)
    if not key:
        return False
    forms = {key, key.replace(" ", "")}
    for t in tuple(forms):
        if t.endswith("ies"):
            forms.add(t[:-3] + "y")
        if t.endswith("s"):
            forms.add(t[:-1])
            if t.endswith(("ches", "shes", "xes", "zes", "sses")):
                forms.add(t[:-2])
        else:
            forms.add(t + "s")
            if t.endswith("y"):
                forms.add(t[:-1] + "ies")
            if t.endswith(("ch", "sh", "x", "z")):
                forms.add(t + "es")
    if any(present(t, s) for t in forms):
        return True
    # Hyphenated compounds normalize to adjacent tokens ("off target").
    words = s.split()
    return any(left + right in forms for left, right in zip(words, words[1:]))


def query_batches(queries):
    batches = defaultdict(list)
    for q in queries:
        for db in set(map(str.lower, q["source_dbs"])):
            batches[q["iteration_id"], db].append(q["query_id"])
    return batches


def bound_queries(x, batches):
    ids = batches.get((x["iteration_id"], x["source_db"]), [])
    key = x.get("query_id")
    return ids if not key else [key] if key in ids else []


class HitIndex:
    def __init__(self, hits, batches):
        self.hits = hits
        self.counts = defaultdict(Counter)
        self.index = defaultdict(list)
        self.frequency = title_frequency(hits)
        for i, x in enumerate(hits):
            for qid in bound_queries(x, batches):
                self.counts[qid][x["source_db"]] += 1
                for key in self.keys(x):
                    self.index[qid, key].append(i)

    def keys(self, r):
        yield from identity_keys(r)
        for t in title_prefix(r, self.frequency, 15):
            yield "title", t

    def lookup(self, qid, r):
        ids = {i for k in self.keys(r) for i in self.index.get((qid, k), ())}
        return self.counts[qid], [self.hits[i] for i in sorted(ids)]


def check_query(r, q, tree, hits, faults, all_queries=None):
    fields = fieldset(q)
    i = q["iteration_id"]
    scope = {
        k: norm(r.get(k)) for k in sorted(fields | {"title", "abstract", "keywords", "fulltext"})
    }
    narrow = " ".join(scope[k] for k in sorted(fields))
    broad = " ".join(scope.values())
    positive = evaluate(tree, broad, True)
    broad_match = evaluate(tree, broad)
    narrow_match = evaluate(tree, narrow)
    missing = [g for g in q["concept_groups"] if not any(present(t, broad) for t in g)]

    def excluded(node, negated=False):
        if node[0] == "TERM":
            return [node[1]] if negated and present(node[1], broad) else []
        if node[0] == "NOT":
            return excluded(node[1], not negated) if evaluate(node[1], broad) != negated else []
        if negated and not evaluate(node, broad):
            return []
        return excluded(node[1], negated) + excluded(node[2], negated)

    negative = [t for t in q["exclusion_terms"] if present(t, broad)]
    if not broad_match:
        negative = sorted(set(negative + excluded(tree)))
    start, end = bounds(q)
    d = r["published_date"][:10]
    indexed = (r.get("indexed_date") or "")[:10]
    outside = any(_date_outside(date, start, end) for date in (d, indexed))
    dbs = [x.lower() for x in q["source_dbs"]]
    if not isinstance(hits, HitIndex):
        hits = HitIndex(hits, query_batches([q]))
    counts, batch = hits.lookup(q["query_id"], r)
    near = [
        x for x in batch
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
        indexed_date=indexed,
        actual_title=r["title"],
        missing_groups=missing,
        excluded_terms=negative,
        narrow_match=narrow_match,
        broad_match=broad_match,
        term_locations={
            t: [k for k, s in scope.items() if present(t, s)]
            for g in q["concept_groups"]
            for t in g
        },
        offline_record_counts=dict(counts),
        faults=broken,
    )
    if outside and positive:
        k = 2
    elif positive and (negative or not broad_match):
        k = 5
    elif positive and not narrow_match:
        k = 1
    elif missing and not outside and (
        len(missing) < len(q["concept_groups"])
        or any(variant_present(t, broad) for group in missing for t in group)
        or any(present(t, broad) for other in all_queries or ()
               if other["query_id"] != q["query_id"] for group in other["concept_groups"] for t in group)
    ):
        k = 0
    elif near or r["identifier_errors"] or not anomaly["reference"]:
        k = 4
    elif broken:
        k = 6
    elif positive and counts and (d or not any(q["date_window"].values())):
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


def diagnose_miss(r, queries, trees, hits, faults, all_queries=None):
    rows = [check_query(r, q, trees[q["query_id"]], hits, faults, all_queries) for q in queries]
    priority = [RULES["miss_categories"][i] for i in [4, 6, 2, 5, 1, 3, 0, 7]]
    best = min(rows, key=lambda x: priority.index(x["miss_category"]))
    return dict(best, query_checks=rows)


def bit_ids(mask, ids):
    result = []
    while mask:
        bit = mask & -mask
        result.append(ids[bit.bit_length() - 1])
        mask ^= bit
    return result


def contributions(masks, ids):
    seen = shared = 0
    for mask in masks.values():
        shared |= seen & mask
        seen |= mask
    rows = {}
    for key, mask in masks.items():
        unique = mask & ~shared
        supersets = sorted(k for k, other in masks.items()
                           if k != key and mask & other == mask)
        rows[key] = dict(
            covered_ref_ids=bit_ids(mask, ids), covered_count=mask.bit_count(),
            unique_only_ref_ids=bit_ids(unique, ids), unique_only_count=unique.bit_count(),
            subsumed_by=supersets, redundant=not unique,
        )
    return rows


def coverage_masks(order, qs, by, ids):
    bits = {rid: 1 << pos for pos, rid in enumerate(ids)}
    dbs = {db.lower(): 0 for q in qs for db in q["source_dbs"]}
    queries = {q["query_id"]: 0 for q in qs}
    rounds = dict.fromkeys(order, 0)
    for it, records in by.items():
        for rid, links in records.items():
            bit = bits[rid]
            rounds[it] |= bit
            for link in links:
                dbs[link["source_db"]] |= bit
                for qid in link["query_ids"]:
                    queries[qid] |= bit
    per_db = contributions(dbs, ids)
    per_query = contributions(queries, ids)
    summary = dict(
        by_db=per_db, by_query=per_query,
        redundant_dbs=sorted(k for k, row in per_db.items() if row["redundant"]),
        redundant_queries=sorted(k for k, row in per_query.items() if row["redundant"]),
    )
    extra = {q["query_id"]: queries[q["query_id"]] for q in qs if q["iteration_id"] != order[0]}
    target = 0
    for mask in extra.values():
        target |= mask & ~rounds[order[0]]
    selected = []
    remaining = target
    while remaining:
        # Plan order is the deterministic tie breaker for equal marginal gains.
        best = max(extra, key=lambda key: (extra[key] & remaining).bit_count())
        selected.append(best)
        remaining &= ~extra.pop(best)
    cover = dict(
        method="greedy_set_cover", np_hard_approximation=True,
        target_ref_ids=bit_ids(target, ids), selected_queries=selected,
        redundant_queries=sorted(extra),
    )
    return rounds, summary, cover


def evaluate_iterations(order, queries, by_round, ids):
    seen = 0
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
        h = by_round[it]
        added = h & ~seen
        n = added.bit_count()
        before = len(ids) - seen.bit_count()
        rows.append(
            dict(
                iteration_id=it,
                query_id=[q["query_id"] for q in qs],
                query_field=[q["target_fields"] for q in qs],
                date_window=[q["date_window"] for q in qs],
                source_db=[q["source_dbs"] for q in qs],
                before_hits_count=seen.bit_count(),
                after_hits_count=(seen | h).bit_count(),
                hit_ref_ids=bit_ids(h, ids),
                added_unique_ref_ids=bit_ids(added, ids),
                added_unique_hits_count=n,
                duplicate_only_hits_count=(h & seen).bit_count(),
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


def compute(s, verified_frozen=None):
    s = strip_private_raw_fields(s)
    plan = s["plan"]
    qs = plan["queries"]
    policy = plan["iteration_policy"]
    order = s["order"]
    frozen = verified_frozen or freeze(s["references"], plan["reference_set_source_policy"], sanitized=True)
    require(frozen["reference_set_sha256"] == s["reference_set_sha256"], "reference mismatch")
    refs = frozen.pop("canonical_refs")
    badrefs = frozen.pop("corrupt_references")
    active = {r["canonical_ref_id"]: r for r in refs if not r["retracted_flag"]}
    groups, bad = cluster(s["hits"], False, sanitized=True)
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

    batches = query_batches(qs)
    ref_index = defaultdict(set)
    frequency = title_frequency(active.values())
    for rid, r in active.items():
        for key in candidate_keys(r, frequency):
            ref_index[key].add(rid)
    by_raw = {x["raw_id"]: x for x in hits}
    assigned = {}

    def link(x, tier):
        return dict(
            search_raw_id=x["raw_id"],
            iteration_id=x["iteration_id"],
            query_ids=bound_queries(x, batches),
            source_db=x["source_db"],
            tier=tier,
            evidence_anchor=x["evidence_anchor"],
            evidence_quote=x["evidence_quote"],
        )

    for x in hits:
        i = x["iteration_id"]
        if i not in by or not bound_queries(x, batches):
            issues.append("unbound_search_record:" + x["raw_id"])
            continue
        options = [(tier, k) for k in candidates(ref_index, x, frequency) if (tier := match(active[k], x))]
        exact = [z for z in options if z[0] == tiers[0]]
        options = exact or options
        if len(options) == 1:
            tier, k = options[0]
            by[i][k].append(link(x, tier))
            assigned[x["raw_id"]] = k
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
            x = by_raw.get(rid)
            require(
                x and link(x, "")["query_ids"] and (match(r, x) or similarities(r, x) >= 0.8),
                "unsupported manual hit",
            )
            require(assigned.get(rid, k) == k, "duplicate assignment")
            for old_link in by[x["iteration_id"]][k]:
                assigned.pop(old_link["search_raw_id"], None)
            assigned[rid] = k
            by[x["iteration_id"]][k] = [link(x, tiers[2])]
            agreements.append(old)
        elif choice in ("miss", "confirm_miss", "missed"):
            for i in order:
                for old_link in by[i].pop(k, []):
                    assigned.pop(old_link["search_raw_id"], None)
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
    ids = sorted(active)
    masks, db_summary, cover = coverage_masks(order, qs, by, ids)
    iterations = evaluate_iterations(order, qs, masks, ids)
    hit_index = HitIndex(hits, batches)
    matrix = []
    missed = []
    residual = []
    counts = Counter()

    def diagnose(r, i):
        m = diagnose_miss(
            r, [q for q in qs if q["iteration_id"] == i], s["trees"], hit_index, s["faults"], qs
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
        excluded = k not in active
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
        g["matched_refs"] = sorted({assigned[x["raw_id"]] for x in g["members"]
                                    if x["raw_id"] in assigned})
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
        db_coverage_summary=db_summary,
        set_cover_analysis=cover,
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


def snapshot(w, overlay, inv=None, *, serialize=False):
    inv = inv or inventory(w)
    plan = load(w / "coverage_audit_plan.json")
    frozen = {}
    rules = lock_with_accumulator(w, plan, inv, verified=frozen)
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
    result = compute(s, frozen)
    encoded = dump(result).encode()
    snapshot_data = dict(s, expected_sha256=digest(encoded))
    if serialize:
        return dump(snapshot_data).encode(), encoded, snapshot_data["expected_sha256"], result["stopping_decision"]
    return snapshot_data, result


def repro():
    sources = {}

    def section(file, start, end):
        if file not in sources:
            sources[file] = package_bytes(ROOT / "scripts" / file).decode("utf8")
        return sources[file].split(start, 1)[1].split(end, 1)[0]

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
        digest(manifest) == inv["manifest_sha256"] and manifest == scan(i, inv["exclude"], scope=inv.get("scan_scope")),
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
        trace(w, "coverage_rollback_verify", inv["manifest_sha256"], r, roots=inv, **r)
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
    data, result, expected, decision = snapshot(w, overlay, inv, serialize=True)
    write(w / "coverage_snapshot.json", data + b"\n")
    write(w / "coverage_analysis_results.json", result + b"\n")
    write(w / "repro_coverage_audit.py", repro())
    trace(w, "coverage_miss_analysis", data, result, roots=inv)
    print(expected, decision)


if __name__ == "__main__":
    run(main)
