from coverage_and_miss_analyzer import *
from common import _Pattern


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


_VALID_DATE_RX = _Pattern(r"(?<!\d)(\d{4})[-年/](\d{1,2})(?:[-月/](\d{1,2})日?|月)?(?!\d)")
_YEAR_RANGE_RX = _Pattern(r"(?i)(?<!\d)(?:19|20)\d{2}\s*(?:[-–—至]|vs\.?)\s*(?:19|20)\d{2}(?!\d)")
_SCI_MODEL_RX = _Pattern(
    r"(?<![A-Za-z0-9_])[A-Za-z]{2,}(?:(?:-[A-Za-z0-9]+)*-\d+[A-Za-z0-9_-]*|\d+[A-Za-z0-9_-]*)(?![A-Za-z0-9_])"
)
_RATIO_RX = _Pattern(r"(?<![A-Za-z0-9_])(?:OR|RR|HR|AUC)[ \t]+(?:\d+(?:\.\d+)?|\.\d+)(?![\d.])")
_LIST_RX = _Pattern(r"(?m)(?:^|(?<=[;；\s]))\d{1,3}[.)][ \t]+")
_DURATION_RX = _Pattern(r"(?i)\d+(?:\.\d+)?\s*(?:days?|mg/L|mmol/L|weeks?|hours?|mins?|minutes?|secs?|seconds?|kg|°C|K|天|小时|分钟)\b")


def _strip_safe_prose_tokens(part):
    cleaned = _WHITELIST.sub(" ", part)
    def _clean_date(m):
        y, mo = int(m.group(1)), int(m.group(2))
        d = int(m.group(3)) if m.group(3) else 1
        try:
            datetime.date(y, mo, d)
            return " "
        except ValueError:
            return m.group(0)
    cleaned = _VALID_DATE_RX.sub(_clean_date, cleaned)
    cleaned = _YEAR_RANGE_RX.sub(" ", cleaned)
    cleaned = _LIST_RX.sub(" ", cleaned)
    cleaned = _RATIO_RX.sub(" ", cleaned)
    cleaned = _DURATION_RX.sub(" ", cleaned)
    cleaned = _SCI_MODEL_RX.sub(" ", cleaned)
    return cleaned


_WHITELIST = _Pattern(TAX["whitelist"])
_LOCAL = re.compile(TAX["LOCAL_SUBJECT"], re.I)
_PARTS = re.compile(
    r"[，,;；。！？\n]|(?<![a-z0-9_])(?=iter_?\d+|总体|全局|整体|累计|\boverall\b|\bglobal\b)",
    re.I,
)
_ITER = re.compile(r"(?<![a-z0-9_])iter_?(\d+)(?![a-z0-9_])", re.I)
_GLOBAL = re.compile(r"总体|全局|整体|\b(?:overall|global|total)\b", re.I)
_FULL = re.compile(r"(?<![\d.])(?:100\s*[%％]|1\.0)\s*的?(?:覆盖|coverage)", re.I)
_COVERAGE = re.compile(
    r"(baseline_coverage_rate|final_coverage_rate|coverage_rate|(?:最终|基线)?覆盖率|"
    r"\b(?:(?:final|baseline|initial)\s+)?coverage(?:\s+rate)?)\s*"
    r"(?:已达|达到|为|=|:|：|reached|is|was|of|at|to|stands\s+at)?\s*"
    r"(\d+(?:\.\d+)?|\.\d+)\s*(?:/\s*(\d+(?:\.\d+)?)|([%％]?))", re.I,
)
_LATIN = re.compile(r"[a-zA-Z]{3}")
_EN_COUNT = _Pattern(
    r"\b(?:"
    r"(?:recovered|added|rescued|gained)\s+(?P<added>\d+)\s+(?:(?:additional|new|more|unique)\s+)?"
    r"(?:studies|papers|records|articles|references|hits)\b|"
    r"(?P<missed>\d+)\s+(?:residual\s+)?(?:missed|unmatched|uncovered)\s+"
    r"(?:studies|papers|records|articles|references)\b|"
    r"(?:(?P<baseline>baseline|initial)\s+(?:hits|matched|covered)|"
    r"(?P<final>final|total)\s+(?:hits|matched|covered)|"
    r"(?P<eligible>eligible|active|independent)\s+(?:reference\s+set|references?|denominator|studies))"
    r"\s*(?:(?:count|size|is|was|were|are|of|at|reached|stands\s+at|totaled)\s*)*"
    r"[:=]?\s*(?P<count>\d+)(?!\d|\s*[%％]))", re.I,
)
_BASE = _Pattern(r"\b(?:baseline|initial)\b", re.I)
_GAIN = re.compile(
    r"(?:遗漏|漏检)(?:率|数)?(?:已经|已|明显|显著|有所)?(?:减少|下降|降低)|覆盖率?(?:已经|已|显著|有所)?(?:提升|上升|提高|改善)|coverage (?:increased|improved)|fewer misses|effective_gain",
    re.I,
)


@lru_cache(maxsize=256)
def _label_rx(label):
    return re.compile(r"(?<![a-z0-9_])" + re.escape(label) + r"(?![a-z0-9_])", re.I)


local_keys = {
    "baseline_hits_count": "before_hits_count",
    "baseline_missed_count": "missed_before_count",
    "final_hits_count": "after_hits_count",
    "residual_missed_count": "missed_after_count",
    "total_added_unique_hits_count": "added_unique_hits_count",
}

@lru_cache(maxsize=32)
def count_pattern(scoped, int_keys):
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
    # Machine labels are looked up directly. Only prose labels need
    # their own named capture groups.
    machine = {k.lower(): k for k in (*metrics, *int_keys)}
    labels = metrics.copy()
    if scoped:
        labels["final_hits_count"] += r"|累计命中|命中"
        labels["residual_missed_count"] += r"|残余|遗漏|漏检"
        labels["total_added_unique_hits_count"] += r"|新增"
        machine.update({v: k for k, v in local_keys.items()})
    alternatives = "|".join(
        f"(?P<{key}>{pattern})"
        for key, pattern in labels.items()
    )
    alternatives += r"|(?<![a-z0-9_])(?P<field>[a-z][a-z0-9_]*[a-z_])"
    return machine, re.compile(
        "(?:" + alternatives + r")\s*(?:文献|记录)?\s*(?:总数|总计|共计?|合计|数)?"
        r"\s*(?:为|是|=|:|：)?\s*(?P<count>\d+)(?!\d|\s*[%％年月日天/])",
        re.I,
    )


def verify_coverage_numbers(value, r, tables=None):
    c = r.get("conservation_summary", r)
    rounds = r.get("iteration_evaluations", [])
    if tables is None:
        tables = r.get("tables_index", [])
    errors = []
    int_keys = tuple(key for key, v in c.items() if type(v) is int)
    queries = sum(len(many(x.get("query_id"))) for x in rounds[1:])
    for s in prose(value):
        for part in (_PARTS.split(s) if any(map(str.isdigit, s)) else ()):
            if not any(map(str.isdigit, part)):
                continue
            local = _LOCAL.search(part)
            subject = _ITER.search(part)
            scoped = subject and next(
                (
                    x
                    for x in rounds
                    if x["iteration_id"].lower().replace("_", "") == "iter" + subject[1]
                ),
                None,
            )
            if (subject or local) and _GLOBAL.search(part):
                subject = scoped = None
                local = None
            for m in _FULL.finditer(part):
                if negated(part[:m.start()]):
                    continue
                denominator = c.get("eligible_reference_count")
                hits = scoped["after_hits_count"] if scoped else c.get("final_hits_count")
                if not denominator:
                    errors.append("no denominator")
                elif hits != denominator:
                    errors.append(m[0])
            for m in _COVERAGE.finditer(part):
                if negated(part[:m.start()]) or (local and not subject and m[1].lower().startswith("coverage")):
                    continue
                is_base = m[1].lower().startswith(("基线", "baseline", "initial"))
                expected = c.get("baseline_coverage_rate" if is_base else "final_coverage_rate")
                if expected is None and c.get("eligible_reference_count"):
                    hits = c.get("baseline_hits_count" if is_base else "final_hits_count")
                    if hits is not None:
                        expected = rate(hits, c["eligible_reference_count"])
                if subject:
                    field = "before_hits_count" if is_base else "after_hits_count"
                    expected = (
                        rate(scoped[field], c.get("eligible_reference_count", 0))
                        if scoped
                        else None
                    )
                if m[3]:
                    den = float(m[3])
                    actual = (float(m[2]) / den) if den else None
                else:
                    actual = float(m[2]) / (100 if m[4] else 1)
                tol = 0.011 if (m[4] and "." not in m[2]) else 0.006
                if expected is None or actual is None or abs(actual - expected) > tol:
                    errors.append(m[0])
            for m in (_EN_COUNT.finditer(part) if not part.isdigit() and _LATIN.search(part) else ()):
                if negated(part[:m.start()]):
                    continue
                if m["added"] or m["missed"]:
                    if local and not subject:
                        continue
                    key = ("total_added_unique_hits_count" if m["added"] else
                           "baseline_missed_count" if _BASE.search(part) else "residual_missed_count")
                else:
                    key = ("eligible_reference_count" if m["eligible"] else
                           "baseline_hits_count" if m["baseline"] else "final_hits_count")
                expected = c.get(key)
                if subject and key in local_keys:
                    expected = scoped[local_keys[key]] if scoped else None
                if expected != int(m["added"] or m["missed"] or m["count"]):
                    errors.append(m[0])
            clean = _strip_safe_prose_tokens(part)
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
            machine, counts = count_pattern(bool(subject), int_keys)
            for m in counts.finditer(clean):
                if m["field"]:
                    key = machine.get(m["field"].lower())
                    if key is None:
                        continue
                else:
                    key = next(k for k, v in m.groupdict().items() if v is not None)
                expected = c.get(key)
                if subject and key in local_keys:
                    expected = scoped[local_keys[key]] if scoped else None
                if expected != int(m["count"]):
                    errors.append(m[0])
            allowed_n = {v for v in c.values() if type(v) == int}
            if scoped:
                allowed_n |= {v for v in scoped.values() if type(v) == int}
            for m in re.finditer(r"(?<!\w)n\s*=\s*(\d+)", clean):
                pre = clean[: m.start()]
                post = clean[m.end() :]
                metric_pre = re.search(
                    r"(?:分母|命中|漏检|遗漏|参考|规范|有效|eligible|denominator|hits?|missed|residual)\s*[（(]?\s*$",
                    pre,
                    re.I,
                )
                sample_ctx = (
                    (not metric_pre and re.search(r"\w+\s*[（(]\s*$", pre))
                    or re.search(
                        r"(?:cohort|sample(?:\s+size)?|patients?|subjects?|trials?|participants?|studies|subgroup|group\s+[a-z0-9]+|样本量?|队列|病例|受试者|亚组)\s*[:：]?\s*$",
                        pre,
                        re.I,
                    )
                    or re.match(r"\s*(?:patients?|subjects?|trials?|participants?|cases?|samples?|例|名|人)\b", post, re.I)
                )
                if not local and not sample_ctx and int(m[1]) not in allowed_n:
                    errors.append(m[0])
        for big_clause in clauses(s):
            raw_parts = re.split(r"[，,]|(?<![a-z0-9_])(?=iter_?\d+)", big_clause, flags=re.I)
            merged_parts = []
            for rp in raw_parts:
                if merged_parts and re.match(r"^iter_?\d+", rp.strip(), re.I) and re.search(r"(?:相比|对比|不同于|而非|较|比|与|unlike|versus|vs\.?|compared\s+(?:to|with))\s*$", merged_parts[-1], re.I):
                    merged_parts[-1] = merged_parts[-1] + rp
                else:
                    merged_parts.append(rp)
            for clause in merged_parts:
                if not clause.strip() or not _GAIN.search(clause):
                    continue
                targets = [
                    x
                    for x in rounds
                    if any(
                        _label_rx(label).search(clause)
                        for label in [x["iteration_id"], *many(x.get("query_id"))]
                    )
                ]
                primary_targets = list(targets)
                if len(targets) > 1 and any(x["iteration_verdict"] != "no_marginal_gain" for x in targets):
                    non_contrasted = []
                    for x in targets:
                        labels = [x["iteration_id"], *many(x.get("query_id"))]
                        contrasted = False
                        for lb in labels:
                            lm = _label_rx(lb).search(clause)
                            if lm and (
                                re.search(r"(?:相比|对比|不同于|而非|较|比|与|unlike|versus|vs\.?|compared\s+(?:to|with)|whereas|than)\s*$", clause[:lm.start()], re.I)
                                or re.match(r"[\s（(【:]*(?:判定为?|为|是|处于)?[\s:：]*(?:空转|零净增|无净增|无增量|无效|no_marginal_gain|spin\w*)", clause[lm.end():], re.I)
                            ):
                                contrasted = True
                        if not contrasted:
                            non_contrasted.append(x)
                    if non_contrasted:
                        primary_targets = non_contrasted
                overall = re.search(r"总体|整体|全局|累计|总计|最终|终态|\b(?:overall|cumulative|final)\b", clause, re.I)
                bad = any(x["iteration_verdict"] == "no_marginal_gain" for x in (primary_targets or rounds))
                for m in _GAIN.finditer(clause):
                    if negated(clause[: m.start()]):
                        continue
                    if not c.get("total_added_unique_hits_count") or (bad and (primary_targets or not overall)):
                        errors.append("unsupported gain " + m[0])
    return errors


verify_prose = verify_coverage_numbers


_DOI = re.compile(r"""\b10\.\d{4,9}/[^\s，。;；,)\]>"']+""", re.I)
_ENTITY = re.compile(r"[a-z0-9_]+(?:[-.:/][a-z0-9_]+)*", re.I | re.ASCII)
_REF = _Pattern(r"(?<![a-z0-9_])ref\d{3,}(?![a-z0-9_])", re.I)
_IDENT = _Pattern(r"\b(?:pmid|arxiv)\s*:?\s*([0-9.]+(?:v[0-9]+)?)", re.I)
_LEDGER_FIELDS = (
    "reference_coverage_matrix", "missed_records", "residual_missed_records",
    "iteration_evaluations", "source_fault_disclosures", "human_review_items",
)


def _dois(text):
    if not isinstance(text, str) or "10." not in text:
        return set()
    return {m[0].lower().rstrip(".,;:!?，。；：！？）】”’}") for m in _DOI.finditer(text)}


def _all_dois(value):
    # Even metadata and quotes exempt from numeric checks must be local.
    if isinstance(value, str):
        yield from _dois(value)
    elif isinstance(value, dict):
        for key, child in value.items():
            yield from _dois(key)
            yield from _all_dois(child)
    elif isinstance(value, list):
        for child in value:
            yield from _all_dois(child)


class EvidenceIndex:
    def __init__(self, inv, r, ev):
        self._local_dois = set()
        self.aliases = defaultdict(set)
        self.anchor_owners = defaultdict(set)
        self.doi_owners = defaultdict(set)
        self._blocks = ev
        self._anchors = {a for records in (inv["references"], inv["hits"],
                                         r["reference_coverage_matrix"])
                         for row in records if (a := row.get("evidence_anchor"))}
        self._records = inv
        self._matrix = r["reference_coverage_matrix"]
        self._built = False

    def _build(self):
        if self._built:
            return
        inv, ev = self._records, self._blocks
        members = {}
        for row in self._matrix:
            cid = row["canonical_ref_id"]
            for rid in row["raw_ref_ids"]:
                members[rid] = cid
            for link in row["matches"]:
                members[link["search_raw_id"]] = cid
            self.register(row, cid)
            for rid in row["raw_ref_ids"]:
                self.aliases[rid.lower()].add(cid)
        for group in ("references", "hits"):
            for row in inv[group]:
                rid = row["raw_id"]
                self.register(row, members.get(rid, rid))

        # Protocol and summary chunks supply local identifiers, never exclusive ownership.
        for block in ev.values():
            if not block.get("in_references"):
                self._local_dois.update(_dois(block["text"]))
        self._built = True

    @property
    def local_dois(self):
        self._build()
        return self._local_dois

    def unknown(self, value):
        found = set(_all_dois(value))
        if found:
            self._build()
        return found - self._local_dois

    def register(self, row, owner):
        self.aliases[owner.lower()].add(owner)
        for alias in (row.get("raw_id"), as_dict(row.get("raw")).get("id"),
                      row.get("pmid_norm") or row.get("pmid"),
                      row.get("arxiv_base_id") or row.get("arxiv_id")):
            if alias:
                token = txt(alias).strip().lower()
                self.aliases[token].add(owner)
                if token == row.get("arxiv_id"):
                    self.aliases[re.sub(r"v\d+$", "", token)].add(owner)
        for key in ("doi", "doi_norm", "related_dois"):
            for value in many(row.get(key)):
                for doi in _dois(txt(value)):
                    self._local_dois.add(doi)
                    self.doi_owners[doi].add(owner)
        if row.get("evidence_anchor"):
            self.anchor_owners[row["evidence_anchor"]].add(owner)

    def mismatches(self, item, text):
        anchors = [a if a in self._anchors else f"[{a}]" for a, _ in citation_pairs(item)]
        if self._anchors.isdisjoint(anchors):
            return
        self._build()
        mentions = []
        for clause in clauses(text):
            plain = _DOI.sub(" ", clause)
            ids = {m[0].upper() for m in _REF.finditer(plain)}
            dois = _dois(clause)
            for m in _IDENT.finditer(plain):
                ids.update(self.aliases.get(m[1].lower().rstrip("."), ()))
            for match in _ENTITY.finditer(plain):
                token = match[0].lower()
                if not token.isdecimal():
                    ids.update(self.aliases.get(token, ()))
            if ids or dois:
                mentions.append((ids, dois))
        if not mentions:
            return
        for anchor in anchors:
            owners = self.anchor_owners.get(anchor)
            if not owners:
                continue
            # One matching clause suffices for a multi-study assertion. Keep
            # the ID and DOI together so a different clause cannot supply half.
            for ids, dois in mentions:
                if ids and owners.isdisjoint(ids):
                    continue
                if dois and all(owners.isdisjoint(self.doi_owners.get(d, ())) for d in dois):
                    continue
                break
            else:
                yield anchor


def audit_prose(value, r, tables=None, *, local_dois=None):
    if local_dois is not None:
        unknown = set(_all_dois(value)) - local_dois
        if unknown:
            raise ValueError("FABRICATED_DOI " + ", ".join(sorted(unknown)[:3]))
    errors = overclaim_scan(value) + verify_coverage_numbers(value, r, tables)
    require(not errors, "unsafe prose " + str(errors[:4]))


_recompute_cache = {}


def analysis_key(w):
    paths = [
        w / name for name in (
            "coverage_inventory.json", "coverage_audit_plan.json", "frozen_reference_set.json",
            "rules_lock.json", "coverage_snapshot.json", "coverage_analysis_results.json",
        )
    ] + [
        chunks_path(w), trace_path(w),
        ROOT / "schemas/coverage_audit_plan.schema.json",
        ROOT / "config/coverage_and_miss_rules.yaml",
        ROOT / "config/evidence_and_audit_taxonomy.yaml",
    ]
    return tuple((str(path), digest(package_bytes(path)) if path.is_relative_to(ROOT) else sha(path))
                 for path in paths)


def recompute(w):
    # The auditor revisits this ledger at Gate 4. Never trust mtime for integrity.
    key = analysis_key(w)
    if key in _recompute_cache:
        return json.loads(_recompute_cache[key])
    s = load(w / "coverage_snapshot.json")
    rebuilt, r = snapshot(w, s["overlay"])
    require(s == rebuilt, "snapshot drift")
    encoded = readable(w / "coverage_analysis_results.json").read_bytes()
    require(encoded.endswith(b"\n") and digest(encoded[:-1]) == rebuilt["expected_sha256"],
            "analysis drift")
    conservation(r)
    require(key == analysis_key(w), "analysis inputs changed during verification")
    # Keep immutable bytes so a caller cannot change a later gate's cached result.
    _recompute_cache.clear()
    _recompute_cache[key] = encoded
    return r


def reconcile_with_accumulator(w, payload, acc=None, draft_path=None, *, inv=None, draft_text=None, projection=None):
    local_acc = acc if acc is not None else ErrorAccumulator("reconcile")
    inv = inv or inventory(w)
    r = recompute(w)
    ev = evidence(w)

    index = EvidenceIndex(inv, r, ev)
    authored = {k: v for k, v in payload.items() if k not in _LEDGER_FIELDS or v != r[k]}
    for k, v in authored.items():
        unknown = index.unknown(v)
        if unknown:
            local_acc.add("FABRICATED_DOI", f"DOI absent from local evidence: {sorted(unknown)[:3]}", path=f"$.{k}")
    hits = stage_placeholders(authored)
    if hits:
        local_acc.add(
            "PLACEHOLDER_IN_PAYLOAD",
            f"Payload contains disallowed placeholder token(s): {hits[:5]}",
            path="$.payload",
            fix_hint="Replace all TODO/TBD/FIXME/PLACEHOLDER strings.",
        )

    verified = set()
    for k in _LEDGER_FIELDS:
        if k not in payload or payload[k] is None:
            payload[k] = r[k]
        elif k in authored:
            local_acc.add(
                "LEDGER_MISMATCH",
                f"ledger mismatch {k}",
                path=f"$.{k}",
                fix_hint=f"Omit '{k}' or keep exact computed array from coverage_analysis_results.json.",
            )
        for row in r[k]:
            for ce in cite_errors(row, ev, verified=verified):
                local_acc.add("LEDGER_CITATION", ce, path=f"$.{k}", fix_hint="Verify evidence_anchor/quote in non-References corpus_chunks.")

    for k in ("claims", "workflow_responses", "uncertainty"):
        if payload.get(k) is None:
            payload[k] = []
    if payload.get("contract_values") is None:
        payload["contract_values"] = {}

    payload_schema = load(ROOT / "schemas/coverage_audit_payload.schema.json")
    schema_errs = stage_schema_errors(payload, payload_schema)
    if schema_errs:
        local_acc.extend_from_schema_errors(schema_errs)

    for k, v in payload.items():
        if k in r:
            if v != r[k]:
                local_acc.add("COMPUTED_FIELD_CHANGED", f"computed field changed {k}", path=f"$.{k}")
        elif k in r["conservation_summary"]:
            if v != r["conservation_summary"][k]:
                local_acc.add("METRIC_OVERRIDE", f"metric override {k}", path=f"$.{k}")
        elif k == "coverage_rate":
            if v != r["conservation_summary"]["final_coverage_rate"]:
                local_acc.add("RATE_OVERRIDE", "rate override", path="$.coverage_rate")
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
            pe = overclaim_scan(v) + verify_coverage_numbers(v, r, inv["tables"])
            if pe:
                local_acc.add("UNSAFE_PROSE", f"unsafe prose {pe[:4]}", path=f"$.{k}", fix_hint="Align counts/rates with conservation_summary and remove overclaims.")

    claims = as_list(payload.get("claims"))
    responses = as_list(payload.get("workflow_responses"))
    missing_cats = sorted(set(RULES["claims"]) - {x.get("category") for x in claims if isinstance(x, dict)})
    if missing_cats:
        local_acc.add(
            "MISSING_CLAIM_CATEGORY",
            f"missing claim category: {missing_cats}",
            path="$.claims",
            fix_hint=f"Include one claim per category: {RULES['claims']}.",
        )

    expected_wf = {x["item_id"] for x in inv["workflow_items"]}
    got_wf = {
        str(x.get("item_id") or x.get("workflow_id") or x.get("id"))
        for x in responses
        if isinstance(x, dict)
    }
    missing_wf = sorted(expected_wf - got_wf)
    if missing_wf:
        local_acc.add(
            "MISSING_WORKFLOW_RESPONSE",
            f"missing workflow response: {missing_wf}",
            path="$.workflow_responses",
            fix_hint=f"Provide responses for all workflow item_ids: {sorted(expected_wf)}.",
        )

    for grp_name, items in (("claims", claims), ("workflow_responses", responses)):
        for idx, x in enumerate(items):
            if not isinstance(x, dict):
                local_acc.add("INVALID_ASSERTION_ITEM", f"{grp_name}[{idx}] must be object", path=f"$.{grp_name}[{idx}]")
                continue
            for ce in cite_errors(x, ev):
                local_acc.add(
                    "CITATION_ERROR",
                    ce,
                    path=f"$.{grp_name}[{idx}]",
                    fix_hint="Bind each anchor to a verbatim quote in non-References corpus_chunks.",
                )
            t = x.get("text") or x.get("answer") or x.get("response")
            if not (isinstance(t, str) and t.strip() and len(t.splitlines()) == 1):
                local_acc.add(
                    "ONE_LINE_ASSERTION",
                    "one line per assertion",
                    path=f"$.{grp_name}[{idx}].text",
                    fix_hint="Make assertion text a single non-empty line.",
                )
            for statement in (x.get("text"), x.get("answer"), x.get("response")):
                if not isinstance(statement, str):
                    continue
                for anchor in index.mismatches(x, statement):
                    local_acc.add("CROSS_RECORD_ANCHOR_MISMATCH",
                                  f"{anchor} belongs to another record", path=f"$.{grp_name}[{idx}]")
            pe = overclaim_scan(x) + verify_coverage_numbers(x, r, inv["tables"])
            if pe:
                spin_iters = [x["iteration_id"] for x in r.get("iteration_evaluations", []) if x.get("iteration_verdict") == "no_marginal_gain"]
                gain_iters = [x["iteration_id"] for x in r.get("iteration_evaluations", []) if x.get("iteration_verdict") == "effective_gain"]
                cs_h = r.get("conservation_summary", {})
                local_acc.add(
                    "ASSERTION_UNSAFE_PROSE",
                    f"unsafe prose {pe[:4]}",
                    path=f"$.{grp_name}[{idx}]",
                    fix_hint=(
                        "Align counts (eligible=" + str(cs_h.get("eligible_reference_count"))
                        + ", baseline=" + str(cs_h.get("baseline_hits_count"))
                        + ", final=" + str(cs_h.get("final_hits_count"))
                        + ", residual=" + str(cs_h.get("residual_missed_count"))
                        + ", added=" + str(cs_h.get("total_added_unique_hits_count"))
                        + "); separate spinning rounds " + str(spin_iters)
                        + " from effective_gain rounds " + str(gain_iters) + " with semicolons."
                    ),
                )

    claim_ids = [x.get("claim_id") for x in claims if isinstance(x, dict)]
    if len(set(claim_ids)) != len(claim_ids):
        local_acc.add("DUPLICATE_CLAIM_ID", "claim IDs must be unique", path="$.claims", fix_hint="Use unique claim_id values.")

    extra = as_dict(payload.get("contract_values"))
    for k, v in extra.items():
        if k in r and v != r[k]:
            local_acc.add("CONTRACT_OVERRIDE", f"contract override {k}", path=f"$.contract_values.{k}")
        if k in r["conservation_summary"] and v != r["conservation_summary"][k]:
            local_acc.add("METRIC_OVERRIDE", f"metric override {k}", path=f"$.contract_values.{k}")
        if k == "coverage_rate" and v != r["conservation_summary"]["final_coverage_rate"]:
            local_acc.add("RATE_OVERRIDE", "rate override", path="$.contract_values.coverage_rate")
    pe_extra = overclaim_scan(extra) + verify_coverage_numbers(extra, r, inv["tables"])
    if pe_extra:
        local_acc.add("CONTRACT_UNSAFE_PROSE", f"unsafe prose {pe_extra[:4]}", path="$.contract_values")

    if r["partial_required"] and payload.get("status") == "complete":
        local_acc.add(
            "DISHONEST_STATUS",
            "dishonest status: partial_required is true",
            path="$.status",
            fix_hint="Set status to 'partial' (or resolve unavailable fulltext/reference issues).",
        )

    if draft_path is not None and Path(draft_path).is_file():
        draft_text = readable(draft_path).read_text("utf-8")
    if projection:
        audit_prose(projection, r, inv["tables"], local_dois=index.local_dois)
    if draft_text is not None:
        draft_txt = draft_text
        unknown = index.unknown(draft_txt)
        if unknown:
            local_acc.add("FABRICATED_DOI", f"DOI absent from local evidence: {sorted(unknown)[:3]}", path="$.draft")
        dhits = stage_placeholders(draft_txt)
        if dhits:
            local_acc.add("PLACEHOLDER_IN_DRAFT", f"draft contains placeholder {dhits[:3]}", path="$.draft")
        pe_draft = overclaim_scan(draft_txt) + verify_coverage_numbers(draft_txt, r, inv["tables"])
        if pe_draft:
            local_acc.add("DRAFT_UNSAFE_PROSE", f"unsafe prose {pe_draft[:4]}", path="$.draft")

    if acc is None and local_acc.has_errors:
        require(False, "; ".join(local_acc.blocking_issues(limit=5)))

    return {**payload, **r}


def reconcile(w, payload, *, inv=None):
    return reconcile_with_accumulator(w, payload, acc=None, inv=inv)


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
    inv = inventory(w)
    acc = ErrorAccumulator("reconcile")
    draft_p = w / "draft.md"
    try:
        r = reconcile_with_accumulator(w, payload, acc=acc, inv=inv, draft_path=draft_p if draft_p.is_file() else None)
    except Exception as exc:
        acc.add("RECONCILE_EXCEPTION", str(exc)[:300], path="$")
        r = None
    if acc.has_errors:
        write_json(w / "reconcile_errors.json", acc.to_dict())
        write(
            w / "blocking_issues.json",
            dict(
                blocking_issues=acc.blocking_issues(),
                error_details=acc.errors,
                fix_hints=acc.fix_hints(),
                stage="coverage_reconciler",
            ),
        )
        print("BLOCKED", acc.to_bounded_text(HARD_MAX_CHARS), file=sys.stderr)
        sys.exit(2)
    audit_prose(snippet(r), r)
    payload_data = write_canonical(w / "coverage_audit_payload.json", payload)
    reconciled = write_canonical(w / "reconciled_coverage_audit.json", r)
    write(w / "verified_coverage_snippet.md", snippet(r))
    trace(w, "coverage_reconcile", payload_data, reconciled, roots=inv)
    print(snippet(r))


if __name__ == "__main__":
    run(main)
