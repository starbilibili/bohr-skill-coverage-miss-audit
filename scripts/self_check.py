"""Offline smoke tests and packaging checks. All probes live in isolated temp dirs."""

from contract_compiler import *
import py_compile, sqlite3, zipfile

sys.path.insert(0, str(ROOT / "examples"))
from run_minimal_demo import demo


def package(ROOT, strict_github=False):
    root = ROOT
    paths = list(root.rglob("*"))
    require(
        not any(p.is_symlink() or p.name in (".git", ".DS_Store", "__pycache__") for p in paths),
        "package link/cache",
    )
    files = [p for p in paths if p.is_file()]
    for hf in ("__init__.py", "bootstrap_skeleton.py", "bounded_io.py", "common_schema.py", "error_accumulator.py", "skill_runner.py"):
        require((ROOT / "scripts" / "harness_core" / hf).is_file(), "missing harness_core " + hf)
    require((ROOT / "scripts" / "skill_runner.py").is_file(), "missing skill_runner.py")
    require(len(files) == 42 + int((ROOT / "GITHUB_URL.txt").is_file()) and len(files) <= 50, "file count")
    require(sum(p.stat().st_size for p in files) <= 2000000, "package size")
    for p in files:
        require(
            p.name in ("LICENSE", "GITHUB_URL.txt")
            or p.suffix in ".json .yaml .py .md .csv .bib".split(),
            "extension",
        )
        b = p.read_bytes()
        require(len(b) <= 500000 and b"\0" not in b, "binary or size")
        s = b.decode("utf8")
        require(
            not re.search(
                r"/(?:Users|home|private/local)/|[C]:\\(?![snrtdwb])|(?:sk-|ghp_)[\w-]{25,}|[\w.-]+@[\w.-]+\.[a-z]{2,}|-----BEGIN [A-Z ]*PRIVATE KEY-----",
                s,
            ),
            "sensitive " + p.name,
        )
    u = root / "GITHUB_URL.txt"

    for p in paths + [root]:
        require(
            stat.S_IMODE(p.stat().st_mode) == (0o755 if p.is_dir() else 0o644), "mode " + p.name
        )
    if strict_github:
        require(u.is_file(), "missing GITHUB_URL.txt")
    if u.is_file():
        parts = u.read_text().splitlines()
        require(
            parts
            and re.fullmatch(
                r"https://github\.com/[\w.-]+/[\w.-]+(?:/tree/[\w./-]+)?/?", parts[0]
            )
            and not re.search(r"placeholder|example|your[-_]", parts[0], re.I),
            "github url",
        )
    skill = (root / "SKILL.md").read_text()
    require(
        skill.startswith("---\nname: search-coverage-and-miss-analysis\ndescription: ")
        and len(skill.encode("utf-8")) <= 6800
        and 60 <= len(skill.splitlines()) <= 200
        and estimate_tokens(skill) < 3000
        and "skill_runner.py" in skill
        and "set -euo pipefail" not in skill
        and "16384" not in skill,
        "skill budget",
    )
    require(
        50 <= len((root / "SUBMISSION.md").read_text().splitlines()) <= 70, "submission length"
    )
    require(
        load(root / "examples/sample_outputs/expected_result_example.json")["_example_notice"]
        == "ILLUSTRATIVE_SYNTHETIC_EXAMPLE_ONLY",
        "notice",
    )
    return len(files)


def make_pdf(
    filters="",
    rev=0,
    bits=40,
    inline=False,
    scan=False,
    content="Evidence from readable archived literature",
):
    raw = b"BT /F1 12 Tf 40 400 Td (" + content.encode() + b") Tj ET"
    if "Flate" in filters:
        raw = zlib.compress(raw)
    if "ASCII85" in filters:
        raw = base64.a85encode(raw, adobe=True)[2:]
    extra = b""
    if rev:
        owner = b"Z" * 32
        fid = b"ABCD"
        n = bits // 8
        key = md5(PAD + owner + (-4).to_bytes(4, "little", signed=True) + fid)[:n]
        check = rc4(key, PAD)
        if rev == 3:
            for _ in range(50):
                key = md5(key)[:n]
            check = md5(PAD + fid)
            for i in range(20):
                check = rc4(bytes(x ^ i for x in key), check)
            check += bytes(16)
        raw = decrypt_stream(key, 4, 0, raw, len(raw))
        enc = f"<< /Filter /Standard /R {rev} /V {rev - 1} /O <{owner.hex()}> /P -4 /U <{check.hex()}> >>"
        extra = (
            ("" if inline else "5 0 obj " + enc + " endobj\n")
            + "trailer << /Encrypt "
            + (enc if inline else "5 0 R")
            + f" /ID [<{fid.hex()}> <{fid.hex()}>] >>"
        ).encode()
    return (
        b"""%PDF-1.4
1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj
2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj
3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R >> endobj
4 0 obj << """
        + (b"/Subtype /Image " if scan else b"")
        + (("/Filter " + filters + " ") if filters else "").encode()
        + b"/Length 12 0 R >>\nstream\n"
        + raw
        + b"\nendstream\nendobj\n12 0 obj "
        + str(len(raw)).encode()
        + b" endobj\n"
        + extra
        + b"\n%%EOF"
    )


def probes(tmp, stdlib=True):
    checks = []

    def test(name, ok):
        require(ok, name)
        checks.append(name)

    p = tmp / "probe.xlsx"
    with zipfile.ZipFile(p, "w") as z:
        z.writestr(
            "xl/styles.xml",
            '<styleSheet><numFmts><numFmt numFmtId="170" formatCode="[Red]0.00"/></numFmts><cellXfs><xf numFmtId="170"/><xf numFmtId="14"/></cellXfs></styleSheet>',
        )
        z.writestr(
            "xl/worksheets/sheet1.xml",
            '<worksheet><row><c><v>42</v></c><c s="1" t="str"><v>43</v></c><c s="1" t="e"><v>44</v></c><c t="s"><v/></c><c s="1"><v>45000</v></c></row></worksheet>',
        )
    test("xlsx", list(xlsx(p))[0][1][0] == ["42", "43", "44", "", "2023-03-15"])
    db = tmp / "probe.sqlite"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE data(id INTEGER PRIMARY KEY AUTOINCREMENT, ion TEXT)")
    con.execute("INSERT INTO data(ion) VALUES ('Na')")
    con.commit()
    con.close()
    h = sha(db)
    test(
        "sqlite", list(sqltables(db)) == [("data", [["id", "ion"], ["1", "Na"]])] and h == sha(db)
    )
    test("sodium", "Na" not in MISSING and "NA" in MISSING)
    p = tmp / "probe.pdf"
    for rev, bits in ((2, 40), (3, 40), (3, 128)):
        for inline in (True, False):
            write(p, make_pdf(rev=rev, bits=bits, inline=inline))
            x = extract_pdf(p, stdlib)
            test(
                f"encrypted {rev}/{bits}/{inline}",
                x["encrypted"] and "readable" in txt(x["pages"]),
            )
    for filters in ("/ASCII85Decode", "[/ASCII85Decode /FlateDecode]"):
        write(p, make_pdf(filters))
        test(filters, "readable" in txt(extract_pdf(p, stdlib)["pages"]))
    write(p, make_pdf(content="Literal in text trailer << /Encrypt 9 0 R >>"))
    test("trailer", not extract_pdf(p, stdlib)["encrypted"])
    write(p, make_pdf(content="Visible evidence with enough readable symbols (cid:12)"))
    test("glyph", "partial_glyph_loss" in extract_pdf(p, stdlib)["issues"])
    write(p, make_pdf(scan=True))
    test("scan", extract_pdf(p, stdlib)["status"] == "unextractable_scan_layer")

    from unittest.mock import patch

    write(
        p,
        make_pdf().replace(
            b"/Contents", b"/Resources << /Font << /F1 << /Subtype /Type0 >> >> >> /Contents"
        ),
    )
    with patch(
        "common.subprocess.run",
        return_value=subprocess.CompletedProcess(
            [], 0, b"Recoverable literature text from external reader"
        ),
    ) as reader:
        pdf = extract_pdf(p, False)
        test(
            "missing cmap recovery",
            reader.called
            and "Recoverable" in txt(pdf["pages"])
            and "missing_cmap" in pdf["issues"],
        )
        test("stdlib rejects unmapped", not extract_pdf(p, True)["pages"])
    test(
        "bib",
        list(bib_entries('@string{name="Lee"}\n@article{X, author=name, date-added={2020}}', []))[
            0
        ]["date-added"]
        == "2020",
    )
    test("ris", not list(ris_entries("bad ris")))
    test(
        "faults",
        not FAULTS.search("4019283 success available published complete")
        and FAULTS.search("HTTP 429"),
    )
    test(
        "epmc",
        list(parse_europepmc_xml(parse_xml("<root><result><title>ok</title></result></root>")))[
            0
        ]["title"]
        == "ok",
    )
    meta, body = parse_publisher_xml(
        parse_xml(
            "<article><article-title>T</article-title><back><ref-list>bait</ref-list></back></article>"
        )
    )
    test("jats", meta["title"] == "T" and "References\nbait" in body)
    test(
        "html",
        parse_html_doc('<meta name="citation_title" content="paper">')[0]["title"] == ["paper"],
    )
    test("encoding", decode(b"\xef\xbb\xbf{}\n")[0] == "{}\n")
    test(
        "negation",
        not overclaim_scan("不构成实时全网覆盖、全局最新性判断或正式纳排替代")
        and overclaim_scan("不主张联网，但已经验证全网100%零遗漏"),
    )
    test(
        "numbers",
        not verify_coverage_numbers(
            "每组保留 5 条，T01 保留 15 条，Stage I (n=5)", {"final_hits_count": 1},
            [{"name": "T01", "rows": [{}] * 15}],
        )
        and verify_coverage_numbers("最终命中总数 2024", {"final_hits_count": 1}),
    )
    schema = dict(
        properties=dict(
            summary=dict(type="string", minLength=None),
            nested=dict(
                type="array", items=dict(additionalProperties=False, properties={"a": {}})
            ),
        )
    )
    result, errs = project(
        dict(
            summary={},
            conservation_summary=dict.fromkeys(
                (
                    "eligible_reference_count",
                    "baseline_hits_count",
                    "final_hits_count",
                    "residual_missed_count",
                ),
                0,
            ),
            nested=[dict(a=3, b=5)],
        ),
        schema,
        [],
        False,
    )
    test(
        "schema",
        not errs and isinstance(result["summary"], str) and result["nested"] == [dict(a=3)],
    )
    real = mkdir(tmp / "real")
    alias = tmp / "alias"
    alias.symlink_to(real, target_is_directory=True)
    test("ancestor", absolute(alias / "child") == real / "child")
    return checks


def main():
    a = argparse.ArgumentParser()
    a.add_argument("--stdlib-only", action="store_true")
    a.add_argument("--strict-github", action="store_true")
    args = a.parse_args()
    count = package(ROOT, strict_github=args.strict_github)
    with tempfile.TemporaryDirectory() as d:
        t = Path(d).resolve()
        for j, p in enumerate(ROOT.rglob("*.py")):
            py_compile.compile(str(p), cfile=str(t / f"{j}.pyc"), doraise=True)
        checks = probes(t, args.stdlib_only)
        hashes = []
        for flag in (False, True):

            def edit(i, data):
                write(i / "z" / "large_scale_literature_policy.pdf", make_pdf())

            i, w, o = demo(t / "alias" / str(flag), flag, edit)
            doc = next(
                x for x in inventory(w.resolve())["assets"] if x["relpath"].endswith(".pdf")
            )
            require(
                doc["status"] == "ok" and doc["role"] == "retained_reference_graph_or_doc",
                "document misrouted",
            )
            require(not list(w.rglob("*.jsonl")) and not list(o.rglob("*.jsonl")), "runtime jsonl forbidden")
            hashes.append(digest(load(w / "coverage_analysis_results.json")))
        require(len(set(hashes)) == 1, "mode mismatch")
        print(
            dump(
                dict(
                    pass_probes=len(checks),
                    package_files=count,
                    mode_runs=2,
                    gates=8,
                    sha256=hashes[0],
                    status="PASS",
                )
            )
        )


if __name__ == "__main__":
    run(main)
