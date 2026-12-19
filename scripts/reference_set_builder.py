"""Independent denominator and collision-safe work alignment."""

from common import *


# BEGIN PORTABLE
_WORDS = re.compile(r"[^\W_]+")
_PREPRINT = re.compile(r"^\s*preprint\s*:\s*|:\s*a preprint\s*$", re.I)
_INITIALS = re.compile(r" [A-Z]{1,3}\.?$")
_VERSION = re.compile(r"v\d+$")
_IDENTIFIERS = {
    "doi": (DOI_PREFIX, DOI_VALID),
    "pmid": (re.compile(r"^(?:pmid:?\s*|https?://pubmed.ncbi.nlm.nih.gov/)"), re.compile(r"[1-9]\d*/?")),
    "pmcid": (re.compile(r"^(?:pmcid:?\s*|.*articles/)"), re.compile(r"pmc\d+/?")),
    "arxiv_id": (re.compile(r"^(?:arxiv:\s*|https?://arxiv.org/abs/)"), re.compile(RULES["matching"]["arxiv"])),
    "openalex_id": (re.compile(r"^https?://openalex.org/"), re.compile(r"w\d+")),
}


def norm(x):
    return _NORM_CACHE(x if isinstance(x, str) else txt(x))


@lru_cache(maxsize=4096)
def _NORM_CACHE(text):
    if not text.isascii():
        text = "".join(c for c in unicodedata.normalize("NFKD", text)
                       if unicodedata.category(c) != "Mn")
    return " ".join(_WORDS.findall(unicodedata.normalize("NFKC", text).casefold()))


def normalize_record(r, *, sanitized=False):
    if not sanitized:
        r = strip_private_raw_fields(r)
    errors = []

    def clean(k):
        s = txt(r.get(k)).strip().lower()
        if not s:
            return ""
        prefix, pattern = _IDENTIFIERS[k]
        v = prefix.sub("", s).rstrip(".,;")
        if pattern.fullmatch(v):
            return v
        errors.append(k + ":" + s)
        return ""

    doi = clean("doi")
    pmid = clean("pmid").rstrip("/")
    pmc = clean("pmcid").rstrip("/").upper()
    arx = clean("arxiv_id")
    oa = clean("openalex_id").upper()
    title = latex(r["title"])
    core = _PREPRINT.sub("", CORRECTION_RX.sub("", title))
    raw = as_dict(r.get("raw"))
    related = related_dois(r.get("relation") or raw.get("relation") or r.get("related_dois"))
    pairs = set()
    names = set()
    for x in r["authors"]:
        tokens = norm(x).split()
        if len(tokens) >= 2:
            pairs.add(tuple(sorted(tokens)))
        parts = norm(x.split(",")[0]).split() if "," in x else tokens
        if parts:
            names.add(parts[0] if "," in x or _INITIALS.search(x) else parts[-1])
    return dict(
        r,
        doi_norm=doi,
        pmid_norm=pmid,
        pmcid_norm=pmc,
        arxiv_base_id=_VERSION.sub("", arx),
        openalex_id_norm=oa,
        title_norm=norm(title),
        title_core_norm=norm(core),
        related_dois=[d for d in related if d != doi],
        is_erratum=bool(r.get("is_erratum")) or is_correction(r.get("type") or raw.get("type"), title),
        author_pairs=[list(pair) for pair in sorted(pairs)],
        surnames=sorted(names),
        identifier_errors=errors,
    )


@lru_cache(maxsize=4096)
def _title_tokens(title):
    return frozenset(title.split())


def similarities(a, b):
    x, y = (_title_tokens(r.get("title_core_norm", r["title_norm"])) for r in (a, b))
    return len(x & y) / max(1, len(x | y))


def shared_keys(a, b):
    return [k for k in RULES["matching"]["keys"] if a[k] and b[k]]


def linked(a, b):
    return bool(
        a["arxiv_base_id"] and a["arxiv_base_id"] == b["arxiv_base_id"]
        or a["doi_norm"] in b.get("related_dois", ())
        or b["doi_norm"] in a.get("related_dois", ())
    )


def same_author(a, b):
    return bool(set(a["surnames"]).intersection(b["surnames"]) or any(
        pair in b.get("author_pairs", ()) for pair in a.get("author_pairs", ())
    ))


def conflict(a, b):
    if linked(a, b):
        return []
    return [k for k in shared_keys(a, b) if a[k] != b[k]]


def match(a, b):
    m = RULES["matching"]
    if linked(a, b):
        return m["tiers"][0]
    keys = shared_keys(a, b)
    if any(a[k] != b[k] for k in keys):
        return
    if keys:
        return m["tiers"][0]
    if a["identifier_errors"] or b["identifier_errors"]:
        return
    if (
        a["published_year"]
        and b["published_year"]
        and abs(a["published_year"] - b["published_year"]) <= m["year_gap"]
        and same_author(a, b)
        and similarities(a, b) >= m["jaccard"]
    ):
        return m["tiers"][1]


def identity_keys(r):
    for k in RULES["matching"]["keys"]:
        if r[k]:
            yield k, r[k]
    for doi in r["related_dois"]:
        yield "doi_norm", doi


def title_prefix(r, frequency, percent):
    # At Jaccard >= 1 - percent/100 the two prefixes must overlap.
    words = sorted(_title_tokens(r["title_core_norm"]), key=lambda t: (frequency[t], t))
    return words[:len(words) * percent // 100 + 1]


def title_frequency(rows):
    return Counter(t for r in rows for t in _title_tokens(r["title_core_norm"]))


def candidate_keys(r, frequency):
    yield from identity_keys(r)
    # A frequent surname alone should never require a scan of all its records.
    for token in title_prefix(r, frequency, 10):
        for name in r["surnames"]:
            yield "surname", name, token
        for pair in r["author_pairs"]:
            yield "author", tuple(pair), token


def candidates(index, r, frequency):
    return {i for key in candidate_keys(r, frequency) for i in index.get(key, ())}


def cluster(rows, reference, *, sanitized=False):
    groups, bad, works, corrections = [], [], [], []
    index = defaultdict(set)
    # Index originals first so an earlier erratum cannot supply the canonical identity.
    for raw in rows:
        r = normalize_record(raw, sanitized=sanitized)
        if r["corrupt"]:
            bad.append(r)
        elif r["is_erratum"]:
            corrections.append(r)
        else:
            works.append(r)
    works.extend(corrections)
    frequency = title_frequency(works)
    for r in works:
        options = [(i, tier) for i in candidates(index, r, frequency) if (tier := match(groups[i], r))]
        exact = [i for i, tier in options if tier == RULES["matching"]["tiers"][0]]
        choices = exact or [i for i, _ in options]
        if len(choices) != 1:
            i = len(groups)
            g = dict(
                r,
                members=[],
                identifier_conflict=bool(choices),
                canonical_id=("REF" if reference else "CW") + f"{int(r['raw_id'][2:]):03}",
            )
            groups.append(g)
        else:
            i = choices[0]
            g = groups[i]
            related = set(g["related_dois"]) | set(r["related_dois"])
            if r["doi_norm"] and r["doi_norm"] != g["doi_norm"]:
                related.add(r["doi_norm"])
            for k, v in r.items():
                if r["is_erratum"] and not g["is_erratum"] and k in (
                    "is_erratum", "title", "title_norm", "title_core_norm", "doi", "doi_norm", "type"
                ):
                    continue
                if not g.get(k) and v:
                    g[k] = v
            g["related_dois"] = sorted(related - {g["doi_norm"]})
        g["members"].append(r)
        if r["availability_status"] == "unavailable_fulltext":
            g.update(availability_status="unavailable_fulltext", fulltext_verifiable=False)
        for key in candidate_keys(g, frequency):
            index[key].add(i)

    # Recheck only overlapping buckets after enrichment by all group members.
    for i, g in enumerate(groups):
        if reference:
            g.update(canonical_ref_id=g["canonical_id"],
                     raw_ref_ids=[z["raw_id"] for z in g["members"]])
        for j in candidates(index, g, frequency):
            if j >= i:
                continue
            h = groups[j]
            conflicts = conflict(g, h)
            if conflicts and (set(shared_keys(g, h)) - set(conflicts)
                              or same_author(g, h) and similarities(g, h) >= 0.9):
                g["identifier_conflict"] = h["identifier_conflict"] = True
    return groups, bad


def freeze(rows, policy, *, sanitized=False):
    allowed = policy.get("reference_asset_ids") or []
    source = [
        r
        for r in rows
        if r["source_role"] == "reference_set_source"
        and (not allowed or r["asset_id"] in allowed)
    ]
    refs, bad = cluster(source, True, sanitized=sanitized)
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
    encoded = write_canonical(w / "frozen_reference_set.json", result)
    trace(w, "reference_set_build", inv["references"], encoded, roots=inv)
    print(result["reference_set_sha256"], result["eligible_reference_count"], result["issues"])


if __name__ == "__main__":
    run(main)
