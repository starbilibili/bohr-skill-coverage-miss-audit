"""Read local evidence without converting hits or document bibliographies into a known set."""

from common import *

REF = r"reference_set|gold_refs?|known_relevant|benchmark_refs?|expert_list|review_refs?|known_set|gold_standard|参考集"
REFROLE = "reference_set_source"
HIT = "search_result_batch"
DOC = "retained_reference_graph_or_doc"
STATE = "incremental_import_state"


def scan(i, exclude):
    def visit(p):
        for f in sorted(p.iterdir()):
            rel = f.relative_to(i).as_posix()
            if rel in exclude:
                continue
            if f.is_symlink():
                try:
                    escapes = not f.resolve().is_relative_to(i)
                except (OSError, RuntimeError):
                    escapes = True
                yield (
                    rel,
                    dict(
                        issue="skipped_symlink",
                        symlink_escapes_root=escapes,
                    ),
                )
            elif f.is_dir():
                if f.stat().st_mode & 0o444 and os.access(f, os.R_OK | os.X_OK):
                    yield from visit(f)
                else:
                    yield rel, dict(issue="directory_unreadable")
            else:
                try:
                    result = dict(sha256=sha(f))
                except (OSError, ValueError):
                    result = dict(issue="file_unreadable")
                yield rel, result

    return dict(visit(i))


def iteration(v):
    m = re.search(r"(?:iter(?:ation)?|round|batch)[ _-]*(\d+)", str(v), re.I)
    if m:
        return "iter_" + str(int(m[1]))
    return "iter_" + str(v) if str(v).isdigit() else str(v)


def fields(raw):
    raw = strip_private_raw_fields(raw)
    r = record(raw)
    d = {k.lower().replace("-", "_"): v for k, v in raw.items()}
    if not r["title"]:
        r["title"] = txt(d.get("article_title") or d.get("paper_title"))
    rev = as_dict(d.get("abstract_inverted_index"))
    if rev:
        r["abstract"] = " ".join(
            word
            for _, word in sorted((idx, w) for w, positions in rev.items() for idx in positions)
        )
    year = re.search(
        r"(?:18|19|20)\d{2}", r["published_date"] or r["year"] or txt(d.get("published_year"))
    )
    r["published_year"] = int(year[0]) if year else None
    r["published_date"] = r["published_date"] or (year[0] if year else "")
    body = txt(d.get("fulltext") or d.get("body"))
    r["fulltext"] = "\n".join(
        b["text"]
        for b in line_chunks("doc", [(1, body.splitlines())], ".txt")
        if not b["in_references"]
    )
    r["openalex_id"] = txt(
        d.get("openalex_id")
        or as_dict(d.get("ids")).get("openalex")
        or (d.get("id") if re.search(r"W\d+$", txt(d.get("id"))) else "")
    )
    status = txt(d.get("availability_status") or d.get("status")).lower()
    r["retracted_flag"] = any(
        truth(d.get(k))
        for k in (
            "iswithdrawn",
            "is_withdrawn",
            "isretracted",
            "is_retracted",
            "retracted_flag",
            "retracted",
            "withdrawn",
        )
    ) or status in ("retracted", "withdrawn", "撤稿", "撤回")
    missing = status in (
        "unavailable_fulltext",
        "abstract_only",
        "fulltext_unavailable",
        "unavailable",
    ) or any(
        k in d and str(d[k]).lower() in ("0", "false", "no")
        for k in [
            "fulltext_available",
            "fulltext_verifiable",
            "hasfulltext",
            "full_text_available",
        ]
    )
    r["availability_status"] = (
        "unavailable_fulltext" if missing else d.get("availability_status") or "metadata_only"
    )
    r["fulltext_verifiable"] = not missing and bool(
        r["fulltext"] or truth(d.get("fulltext_verifiable")) or status == "fulltext"
    )
    r["inclusion_reason"] = d.get("inclusion_reason") or d.get("reason") or ""
    return r


def workflows(case):
    rows = case.get("workflow_items") or case.get("workflows") or []
    if isinstance(rows, dict):
        rows = [dict(id=k, question=v) for k, v in rows.items()]
    return [
        dict(
            item_id=str(
                as_dict(x).get("item_id")
                or as_dict(x).get("workflow_id")
                or as_dict(x).get("id")
                or n
            ),
            item=x,
        )
        for n, x in enumerate(many(rows), 1)
    ]


def build(a):
    i, w, o = a.input, a.work, a.output
    separate(i, w, o)
    c = a.case or i / "case.json"
    task = a.task or i / "task.md"
    require(c.is_relative_to(i) and task.is_relative_to(i), "controls outside input")
    case = json.loads(decode(readable(c).read_bytes())[0])
    require("case_id" in case, "missing case_id")
    mkdir(w)
    mkdir(o)
    manifest = scan(i, a.exclude)
    inv = dict(
        input=str(i),
        work=str(w),
        output=str(o),
        case_id=case["case_id"],
        case_path=c.relative_to(i).as_posix(),
        exclude=a.exclude,
        assets=[],
        references=[],
        hits=[],
        faults=[],
        iterations=[],
        graph=[],
        tables=[],
        workflow_items=workflows(case),
        issues=[],
        advisory_issues=[],
    )
    write(
        o / "result.json",
        dict(
            case_id=case["case_id"],
            status="partial",
            sources=[],
            uncertainty=["inventory pending"],
            change_records=["started"],
        ),
    )
    blocks = []
    declared = {}
    for key in (
        "assets",
        "resources",
        "files",
        "documents",
        "reference_set_files",
        "search_result_files",
    ):
        for x in many(case.get(key)):
            v = as_dict(x)
            name = (
                v.get("path")
                or v.get("file")
                or v.get("filename")
                or (x if isinstance(x, str) else "")
            )
            if name:
                declared[str(name).removeprefix("/input/")] = dict(
                    v,
                    role=v.get("source_role")
                    or v.get("role")
                    or {"reference_set_files": REFROLE, "search_result_files": HIT}.get(key),
                )
    for n, (rel, m) in enumerate(manifest.items(), 1):
        p = i / rel
        ext = p.suffix.lower()
        name = p.stem.lower()
        aid = f"S{n:03}"
        spec = declared.get(rel, {})
        role = (
            "control_meta"
            if p in (c, task)
            else REFROLE
            if re.search(REF, name)
            else DOC
            if ext in DOCS
            else STATE
            if re.search("incremental|import_state", name)
            or ("fault" in name and ext not in (".csv", ".tsv", ".xlsx"))
            else DOC
            if "graph" in name
            else HIT
        )
        if spec.get("role") and role != "control_meta":
            v = spec["role"]
            role = (
                REFROLE
                if re.search(REF + "|^reference$", v, re.I)
                else HIT
                if re.search("result|hits?|batch|response", v, re.I)
                else STATE
                if "increment" in v
                else DOC
            )
        asset = dict(asset_id=aid, relpath=rel, role=role, source_role=role, issues=[], **m)
        inv["assets"].append(asset)

        def problem(msg):
            asset["issues"].append(msg)
            inv["issues"].append(aid + ":" + msg)

        if m.get("issue"):
            problem(m["issue"])
            continue
        snap = w / "snapshots/raw" / safe(rel)
        with atomic(snap) as t:
            shutil.copyfile(p, t)
        require(sha(snap) == m["sha256"], "input changed")
        if p.name in (".DS_Store", "Thumbs.db"):
            continue
        it = iteration(name)
        db = next(
            (x for x in RULES["source_priority_order"] if x in name),
            {
                ".bib": "scopus_bib",
                ".ris": "ris",
                ".html": "publisher_html",
                ".xml": "publisher_xml",
                ".pdf": "local_doc",
            }.get(ext, "local"),
        )
        base = dict(
            iteration_id=spec.get("iteration_id") or (it if it.startswith("iter_") else "iter_0"),
            source_db=spec.get("source_db") or db,
        )

        def anchor(value):
            tag = f"[{aid}:entry:{len(blocks) + 1}]"
            blocks.append(
                dict(
                    asset_id=aid,
                    anchor=tag,
                    text=dump(value)
                    + "\n"
                    + (value.get("label", "") if isinstance(value, dict) else txt(value)),
                    in_references=False,
                    section="structured",
                )
            )
            return tag

        def emit(v, kind, ctx, bad=False):
            if isinstance(v, str):
                v = {"doi": v} if re.match(r"10\.", v) else {"title": v}
            v = as_dict(v)
            dest = inv["references" if kind == REFROLE else "hits"]
            rid = ("RR" if kind == REFROLE else "SR") + f"{len(dest) + 1:02}"
            try:
                r = fields(v)
            except (ValueError, TypeError, AttributeError):
                r = fields({})
                bad = True
            bad = bad or not any(
                r[k] for k in ["title", "doi", "pmid", "pmcid", "arxiv_id", "openalex_id"]
            )
            if bad:
                problem("corrupt_or_unparseable")
            quote = next(
                (
                    txt(r[k])
                    for k in ("title", "doi", "pmid", "pmcid", "arxiv_id", "openalex_id")
                    if r[k]
                ),
                rid,
            )
            tag = anchor(dict(raw_id=rid, metadata=r["raw"], label=quote))
            dest.append(
                dict(
                    r,
                    raw_id=rid,
                    asset_id=aid,
                    source_role=kind,
                    corrupt=bad,
                    evidence_anchor=tag,
                    evidence_quote=quote,
                    **ctx,
                )
            )

        def table(label, rows, kind, ctx):
            if not rows:
                return
            if isinstance(rows[0], dict):
                data = rows
            else:
                data = [dict(zip(rows[0], row)) for row in rows[1:] if any(row)]
            inv["tables"].append(dict(asset_id=aid, name=label, rows=data))
            if (
                kind != DOC
                and data
                and set(k.lower() for k in data[0])
                & set(
                    "title article_title paper_title doi pmid pmcid arxiv_id eprint openalex_id display_name ti 标题 题名".split()
                )
            ):
                walk(data, kind, ctx)

        def walk(v, kind, ctx):
            if isinstance(v, list):
                for x in v:
                    walk(x, kind, ctx)
                return
            if not isinstance(v, dict):
                if kind in (REFROLE, HIT):
                    emit(v, kind, ctx)
                return
            ctx = dict(ctx)
            ctx["iteration_id"] = iteration(
                (str(v["iteration_id"]) if v.get("iteration_id") is not None else "")
                or v.get("search_iteration_id")
                or v.get("batch_id")
                or ctx["iteration_id"]
            )
            ctx["source_db"] = txt(
                v.get("source_db")
                or v.get("database")
                or v.get("db")
                or (v.get("source") if kind == STATE else None)
                or ctx["source_db"]
            ).lower()
            if v.get("query_id"):
                ctx["query_id"] = str(v["query_id"])
            if "message" in v and isinstance(v["message"], dict):
                ctx["source_db"] = "crossref"
            if "resultList" in v:
                ctx["source_db"] = "europepmc"
            if "meta" in v and "results" in v:
                ctx["source_db"] = "openalex"
            status = " ".join(
                txt(v.get(k))
                for k in [
                    "http_status",
                    "status_code",
                    "status",
                    "error",
                    "fault",
                    "code",
                    "http_code",
                    "state",
                    "reason",
                ]
            ).strip()
            fault = FAULTS.search(status)
            if fault:
                resolved = truth(v.get("resolved")) or bool(
                    re.search(r"\b(recovered|resolved|success)\b", status, re.I)
                )
                inv["faults"].append(
                    dict(
                        ctx,
                        status=status,
                        resolved=resolved,
                        asset_id=aid,
                        evidence_anchor=anchor(status),
                        evidence_quote=status,
                    )
                )
            if kind == STATE:
                inv["iterations"].append(dict(ctx, status=status, asset_id=aid))
            if (
                not any(
                    k in v
                    for k in (
                        "tables",
                        "reference_set",
                        "retained_reference_graph",
                        "hits",
                        "records",
                        "results",
                        "items",
                        "incremental_import_states",
                        "message",
                        "resultList",
                        "workflows",
                        "queries",
                        "reference_set_files",
                    )
                )
            ) and (
                v.get("title")
                or any(
                    k in v
                    for k in (
                        "DOI",
                        "doi",
                        "pmid",
                        "article_title",
                        "paper_title",
                        "openalex_id",
                        "arxiv",
                        "display_name",
                        "arxiv_id",
                        "pmcid",
                        "TI",
                        "标题",
                        "题名",
                        "TY",
                        "eprint",
                    )
                )
            ):
                if kind != DOC:
                    emit(v, HIT if kind == STATE else kind, ctx)
                return
            found = False
            for k, x in v.items():
                if k in ("retained_reference_graph", "edges", "graph"):
                    g = as_dict(x)
                    edges = many(g.get("edges", x))
                    inv["graph"].extend(edges)
                    for edge in edges:
                        if (
                            truth(as_dict(edge).get("is_seed"))
                            or as_dict(edge).get("role") == "seed"
                        ):
                            walk(edge, REFROLE, ctx)
                    for key in ("seeds", "seed_records", "known_relevant", "reference_set"):
                        if g.get(key):
                            walk(g[key], REFROLE, ctx)
                    for node in many(g.get("nodes")):
                        if (
                            truth(as_dict(node).get("is_seed"))
                            or as_dict(node).get("role") == "seed"
                        ):
                            walk(node, REFROLE, ctx)
                    found = True
                elif k == "tables":
                    for t in many(x):
                        t = as_dict(t)
                        rows = t.get("rows") or t.get("data") or []
                        if t.get("columns") and rows and isinstance(rows[0], list):
                            rows = [t["columns"]] + rows
                        table(t.get("name", "json"), rows, kind, ctx)
                    found = True
                elif re.fullmatch(
                    REF
                    + "|references|entries|records|works|items|results|resultList|result|response|message|hits|search_results|data|batches|iterations|incremental_import_states|states|faults|new_records|added_records|documents|papers|iter_?\\d+",
                    k,
                    re.I,
                ) and isinstance(x, (list, dict)):
                    child = (
                        REFROLE
                        if re.fullmatch(REF, k, re.I)
                        else HIT
                        if k in ("hits", "search_results", "results", "message", "resultList")
                        and not (
                            kind == REFROLE
                            and spec.get("role") == REFROLE
                            and k not in ("hits", "search_results")
                        )
                        else kind
                    )
                    walk(
                        x,
                        child,
                        dict(ctx, iteration_id=iteration(k)) if k.startswith("iter_") else ctx,
                    )
                    found = True
            if (
                not found
                and not fault
                and kind in (REFROLE, HIT)
                and not status
                and not set(v).intersection(
                    {
                        "queries",
                        "workflow_items",
                        "protocol",
                        "query",
                        "resources",
                        "output_contract",
                    }
                )
            ):
                emit(v, kind, ctx)

        pages = []
        text = ""
        try:
            if ext == ".pdf":
                pdf = extract_pdf(p, a.stdlib_only)
                pages = pdf["pages"]
                asset.update(
                    extractor=pdf["extractor"], pdf_issues=pdf["issues"], status=pdf["status"]
                )
                if pdf["status"] != "ok":
                    problem(pdf["status"])
                if role in (HIT, REFROLE):
                    meta = {k.lower().lstrip("/"): v for k, v in pdf["metadata"].items() if v}
                    lines_in_body = [
                        b["text"] for b in line_chunks(aid, pages, ext) if not b["in_references"]
                    ]
                    if lines_in_body:
                        meta["body"] = "\n".join(lines_in_body)
                    if not meta.get("doi"):
                        identifier = re.search(
                            r"10\.\d{4,9}/[^\s<>]+", "\n".join(lines_in_body[:12]), re.I
                        )
                        if identifier:
                            meta["doi"] = identifier[0].rstrip(".,;")
                    emit(meta, role, base)
            elif ext in (".xlsx", ".db", ".sqlite", ".sqlite3"):
                for label, rows in xlsx(p) if ext == ".xlsx" else sqltables(p):
                    table(label, rows, role, base)
            elif ext == ".docx":
                with office(p) as z:
                    text = "\n".join(
                        content(e)
                        for e in parse_xml(z.read("word/document.xml").decode()).iter("p")
                    )
            else:
                text, asset["encoding"] = decode(p.read_bytes())
                if p == c:
                    for k in (
                        "reference_set",
                        "retained_reference_graph",
                        "search_results",
                        "incremental_import_states",
                    ):
                        if k in case:
                            walk({k: case[k]}, STATE, base)
                    text = dump(
                        {
                            k: case[k]
                            for k in ("case_id", "research_question", "workflow_items", "queries")
                            if k in case
                        }
                    )
                elif p == task:
                    for s in re.findall(r"~~~json(.*?)~~~|\x60{3}json(.*?)\x60{3}", text, re.S):
                        try:
                            json.loads("".join(s))
                        except ValueError:
                            inv["advisory_issues"].append("task_json_invalid")
                elif ext == ".json":
                    v = json.loads(text)
                    if isinstance(v, dict) and any(re.fullmatch(REF, k) for k in v):
                        asset.update(role=REFROLE, source_role=REFROLE)
                    if (
                        role == DOC
                        and "graph" in name
                        and "retained_reference_graph" not in as_dict(v)
                    ):
                        walk({"retained_reference_graph": v}, DOC, base)
                    else:
                        walk(v, role, base)
                    text = dump(strip_private_raw_fields(v))
                elif ext in (".jsonl", ".ndjson"):
                    for line in text.splitlines():
                        if line.strip():
                            try:
                                walk(json.loads(line), role, base)
                            except ValueError:
                                emit({}, role, base, True)
                elif ext in (".csv", ".tsv"):
                    table(
                        name,
                        list(
                            csv.reader(
                                io.StringIO(text), delimiter="," if ext == ".csv" else "\t"
                            )
                        ),
                        role,
                        base,
                    )
                elif ext in (".bib", ".bibtex", ".ris"):
                    rows = list(ris_entries(text) if ext == ".ris" else bib_entries(text, []))
                    if not rows:
                        emit({}, role, base, True)
                    for v in rows:
                        if "_corrupt" in v or ext == ".ris" and "TY" not in v:
                            emit(v, role, base, True)
                        else:
                            walk(v, role, base)
                    text = dump(strip_private_raw_fields(rows))
                elif ext == ".xml":
                    root = parse_xml(text)
                    if root.find(".//resultList") is not None or root.tag == "resultList":
                        asset.update(
                            role=HIT if role == DOC else role,
                            source_role=HIT if role == DOC else role,
                        )
                        for v in parse_europepmc_xml(root):
                            walk(v, asset["role"], dict(base, source_db="europepmc"))
                        text = ""
                    else:
                        articles = list(root.iter("PubmedArticle"))
                        bodies = []
                        for article in articles or [root]:
                            meta, body = parse_publisher_xml(article)
                            bodies.append(body)
                            if meta["title"] and (role != DOC or not spec.get("role")):
                                emit(meta, HIT if role == DOC else role, base)
                        text = "\f".join(bodies)
                elif ext in (".html", ".htm"):
                    meta, text = parse_html_doc(text)
                    if meta.get("title") and (role != DOC or not spec.get("role")):
                        emit(meta, HIT if role == DOC else role, base)
            if not pages:
                pages = [(j, z.splitlines()) for j, z in enumerate(text.split("\f"), 1)]
            rows = list(chunks(aid, pages, ext))
            if role != "control_meta":
                if ext in DOCS:
                    body = "\n".join(
                        b["text"]
                        for b in rows
                        if not b["in_references"] and not b.get("same_page")
                    )
                    asset["author_year_mentions"] = [
                        m[0]
                        for m in re.finditer(TAX["author_year"], body)
                        if m[1] not in TAX["AUTHOR_YEAR_STOPWORDS"]
                    ]
                    asset["qualified_findings"] = [
                        b["anchor"]
                        for b in rows
                        if not b["in_references"]
                        and not b.get("same_page")
                        and re.search(
                            r"non[- ]?significant|not (?:statistically )?significant|no significant|insignificant|无显著|未达显著",
                            b["text"],
                            re.I,
                        )
                    ]
                for data in md_tables(rows):
                    table("markdown", data, role, base)
            blocks.extend(rows)
            blocks.extend(cross_page_chunks(rows))
        except Exception as e:
            problem("corrupt_or_unparseable:" + type(e).__name__)
            if role in (HIT, REFROLE):
                emit({}, role, base, True)
    write(w / "snapshot_manifest.json", manifest)
    write_lines(w / "corpus_chunks.jsonl", blocks)
    write(w / "tables_index.json", inv["tables"])
    inv["chunks_sha256"] = sha(w / "corpus_chunks.jsonl")
    inv["manifest_sha256"] = digest(manifest)
    write(w / "coverage_inventory.json", inv)
    summary = {k: len(v) for k, v in inv.items() if isinstance(v, list)}
    write(
        w / "coverage_digest.md",
        (
            dump(summary)
            + "\n"
            + "\n".join(f"{r['asset_id']} {r['role']} {r['relpath']}" for r in inv["assets"])
        )[:1450],
    )
    trace(w, "coverage_inventory", manifest, inv)
    write(
        o / "result.json",
        dict(
            case_id=case["case_id"],
            status="partial",
            sources=inv["assets"],
            uncertainty=inv["issues"] + ["coverage pending"],
            change_records=["inventory complete"],
        ),
    )
    print(dump(summary))


def main():
    p = parser("input", "case", "output", "task")
    p.add_argument("--exclude", action="extend", nargs="+", default=[])
    build(p.parse_args())


if __name__ == "__main__":
    run(main)
