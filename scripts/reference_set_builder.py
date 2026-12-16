"""Independent denominator and collision-safe work alignment."""

from common import *


# BEGIN PORTABLE
def norm(x):
    return " ".join(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", txt(x)).casefold()))


def normalize_record(r):
    r = strip_private_raw_fields(r)
    m = RULES["matching"]
    errors = []

    def clean(k, prefix, pattern):
        s = txt(r.get(k)).strip().lower()
        v = re.sub(prefix, "", s).rstrip(".,;")
        if re.fullmatch(pattern, v):
            return v
        if s:
            errors.append(k + ":" + s)
        return ""

    doi = clean("doi", r"^(?:doi:\s*|https?://(?:dx\.)?doi.org/)", m["doi"])
    pmid = clean(
        "pmid",
        r"^(?:pmid:?\s*|https?://pubmed.ncbi.nlm.nih.gov/)",
        r"[1-9]\d*/?",
    ).rstrip("/")
    pmc = clean("pmcid", r"^(?:pmcid:?\s*|.*articles/)", r"pmc\d+/?").rstrip("/").upper()
    arx = clean("arxiv_id", r"^(?:arxiv:\s*|https?://arxiv.org/abs/)", m["arxiv"])
    oa = clean("openalex_id", r"^https?://openalex.org/", r"w\d+").upper()
    names = set()
    for x in r["authors"]:
        parts = norm(x.split(",")[0]).split()
        if parts:
            names.add(parts[0] if "," in x or re.search(r" [A-Z]{1,3}\.?$", x) else parts[-1])
    return dict(
        r,
        doi_norm=doi,
        pmid_norm=pmid,
        pmcid_norm=pmc,
        arxiv_base_id=re.sub(r"v\d+$", "", arx),
        openalex_id_norm=oa,
        title_norm=norm(r["title"]),
        surnames=sorted(names),
        identifier_errors=errors,
    )


def similarities(a, b):
    x, y = (set(r["title_norm"].split()) for r in (a, b))
    return len(x & y) / max(1, len(x | y))


def shared_keys(a, b):
    return [k for k in RULES["matching"]["keys"] if a[k] and b[k]]


def conflict(a, b):
    return [k for k in shared_keys(a, b) if a[k] != b[k]]


def match(a, b):
    m = RULES["matching"]
    if conflict(a, b):
        return
    if shared_keys(a, b):
        return m["tiers"][0]
    if a["identifier_errors"] or b["identifier_errors"]:
        return
    if (
        a["published_year"]
        and b["published_year"]
        and abs(a["published_year"] - b["published_year"]) <= m["year_gap"]
        and set(a["surnames"]) & set(b["surnames"])
        and similarities(a, b) >= m["jaccard"]
    ):
        return m["tiers"][1]


def cluster(rows, reference):
    groups = []
    bad = []
    for raw in rows:
        r = normalize_record(raw)
        if r["corrupt"]:
            bad.append(r)
            continue
        options = [g for g in groups if match(g, r)]
        exact = [g for g in options if shared_keys(g, r)]
        if exact:
            options = exact
        if len(options) != 1:
            g = dict(
                r,
                members=[],
                identifier_conflict=bool(options),
                canonical_id=("REF" if reference else "CW") + f"{int(r['raw_id'][2:]):03}",
            )
            groups.append(g)
        else:
            g = options[0]
        g["members"].append(r)
        for k, v in r.items():
            if not g.get(k) and v:
                g[k] = v
        if r["availability_status"] == "unavailable_fulltext":
            g.update(availability_status="unavailable_fulltext", fulltext_verifiable=False)
        if reference:
            g.update(
                canonical_ref_id=g["canonical_id"],
                raw_ref_ids=[z["raw_id"] for z in g["members"]],
            )
    for j, g in enumerate(groups):
        for h in groups[:j]:
            if conflict(g, h) and (
                set(shared_keys(g, h)) - set(conflict(g, h))
                or similarities(g, h) >= 0.9
                and set(g["surnames"]) & set(h["surnames"])
            ):
                g["identifier_conflict"] = h["identifier_conflict"] = True
    return groups, bad


def freeze(rows, policy):
    allowed = policy.get("reference_asset_ids") or []
    source = [
        r
        for r in rows
        if r["source_role"] == "reference_set_source"
        and (not allowed or r["asset_id"] in allowed)
    ]
    refs, bad = cluster(source, True)
    n = len(refs)
    eligible = sum(not r["retracted_flag"] for r in refs)
    unavailable = sum(
        r["availability_status"] == "unavailable_fulltext" and not r["retracted_flag"]
        for r in refs
    )
    reasons = []
    if not n:
        reasons.append("no_independent_reference_set")
    if not eligible:
        reasons.append("empty_eligible_reference_set")
    if unavailable:
        reasons.append("unavailable_fulltext")
    if bad:
        reasons.append("reference_corrupt")
    if any(r["identifier_conflict"] for r in refs):
        reasons.append("identifier_conflict")
    h = digest(dict(source=source, policy=policy))
    return dict(
        reference_set_sha256=h,
        reference_version=h[:16],
        reference_set_version=h[:16],
        reference_set_independent=bool(n),
        coverage_computable=bool(eligible),
        partial_required=bool(reasons),
        issues=reasons,
        canonical_refs=refs,
        corrupt_references=bad,
        total_raw_reference_entries=len(source),
        canonical_reference_works=n,
        reference_dedup_merged_count=len(source) - n - len(bad),
        reference_corrupt_count=len(bad),
        eligible_reference_count=eligible,
        retracted_excluded_count=n - eligible,
        unavailable_fulltext_count=unavailable,
        gross_coverage_denominator=n,
        eligible_coverage_denominator=eligible,
    )


# END PORTABLE


def main():
    a = parser("plan").parse_args()
    w = a.work
    inv = inventory(w)
    path = a.plan or w / "coverage_audit_plan.json"
    policy = load(path)["reference_set_source_policy"] if path.exists() else {}
    result = freeze(inv["references"], policy)
    write(w / "frozen_reference_set.json", result)
    trace(w, "reference_set_build", inv["references"], result)
    print(result["reference_set_sha256"], result["eligible_reference_count"], result["issues"])


if __name__ == "__main__":
    run(main)
