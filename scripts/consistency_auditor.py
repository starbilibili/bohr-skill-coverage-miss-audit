from contract_compiler import *


def main():
    a = parser("case", "output").parse_args()
    w = a.work
    inv = inventory(w)
    o = Path(inv["output"])
    require(not a.output or a.output == o, "wrong output")
    casepath = Path(inv["input"]) / inv["case_path"]
    require(not a.case or a.case.resolve() == casepath, "wrong case")
    schema, _ = contract(json.loads(decode(readable(casepath).read_bytes())[0]))
    candidate = load(w / "candidate.json")
    result = candidate["result"]
    history = lines(w / "tool_trace.jsonl")
    gates = {}
    problems = []

    def gate(n, fn):
        try:
            fn()
            gates[str(n)] = True
        except Exception as e:
            gates[str(n)] = False
            problems.append(
                "Gate "
                + str(n)
                + " "
                + str(e)
                .replace(str(w), "$W")
                .replace(str(o), "$O")
                .replace(inv["input"], "$I")[:180]
            )

    def first():
        require(
            sha(w / "candidate.json") == digest((dump(candidate) + "\n").encode()),
            "candidate bytes changed",
        )
        require(
            next(x for x in reversed(history) if x["tool"] == "contract_compile")["output_sha256"]
            == digest(candidate),
            "candidate changed",
        )
        prior = load(w / "gate_report.json") if (w / "gate_report.json").is_file() else {}
        current = sha(o / "result.json")
        require(
            current
            == digest(
                (
                    dump(
                        downgrade(result, schema, candidate["errors"])
                        if candidate["errors"]
                        else result
                    )
                    + "\n"
                ).encode()
            )
            or (
                prior.get("candidate_sha256") == digest(candidate)
                and current == prior.get("downgrade_sha256")
            ),
            "result changed",
        )
        require(rollback(w, inv) == load(w / "rollback_verification.json"), "rollback mismatch")
        require(load(w / "tables_index.json") == inv["tables"], "table drift")

    gate(1, first)
    gate(2, lambda: recompute(w))

    def third():
        require(result.get("case_id") == inv["case_id"], "case_id")
        errors = validate_against_contract(result, schema)
        require(not errors, str(errors[:3]))

    gate(3, third)

    def fourth():
        require(compile_batch(w, candidate["options"]) == candidate, "compile drift")
        require(not candidate["errors"], str(candidate["errors"][:3]))

    gate(4, fourth)

    def fifth():
        for k, v in artifacts(w, candidate).items():
            if k != "report.md":
                require(
                    readable(o / k).read_bytes() == (v if isinstance(v, bytes) else v.encode()),
                    k + " drift",
                )
        require(
            readable(w / "repro_coverage_audit.py").read_text() == repro(), "replay source drift"
        )
        s = subprocess.run(
            [sys.executable, "-B", "-I", str(o / "repro_coverage_audit.py")],
            capture_output=True,
            timeout=60,
        )
        require(
            s.returncode == 0
            and s.stdout.decode().strip()
            == load(w / "coverage_snapshot.json")["expected_sha256"],
            "replay mismatch",
        )

    gate(5, fifth)
    gate(
        6,
        lambda: require(
            readable(o / "report.md").read_bytes() == candidate["report"].encode(), "report drift"
        ),
    )

    def seventh():
        rows = load(o / "tool_trace.json")
        require(
            rows
            and history[: len(rows)] == rows
            and rows[-1]["tool"] == "contract_compile"
            and rows[-1]["output_sha256"] == digest(candidate),
            "trace drift",
        )
        require(
            any(
                x["tool"] == "coverage_rollback_verify"
                and x["verified"]
                and x["hash_match_rate"] == 1.0
                and x["output_sha256"] == digest(load(w / "rollback_verification.json"))
                for x in rows
            ),
            "missing rollback",
        )
        for x in rows:
            cmd = x["replay_cmd"]
            require(
                '"$S"' in cmd
                and not any(p in cmd for p in (inv["input"], str(ROOT), str(w), str(o)))
                and not re.search(r'(?<!")\$[SIWO]\b', cmd),
                "trace paths",
            )

    gate(7, seventh)

    def eighth():
        r = load(w / "reconciled_coverage_audit.json")
        b = readable(o / "final_reply_brief.md").read_text("utf8")
        require(
            r["uncertainty"] and b.strip() and len(b) <= 2500 and estimate_tokens(b) <= 400,
            "brief budget",
        )
        audit_prose(b, r, inv["tables"])
        affirmative = re.sub(r"\b(?:not|cannot)\s+complete\b", "", b, flags=re.I)
        require(
            candidate["status"] in b
            and not (
                r["partial_required"]
                and (
                    re.search(r"\bcomplete\b", affirmative, re.I)
                    or candidate["status"] != "partial"
                )
            ),
            "status",
        )

    gate(8, eighth)
    report = dict(
        gates=gates,
        blocking_issues=problems,
        candidate_sha256=digest(candidate),
        status="partial" if problems else candidate["status"],
    )
    if problems:
        try:
            rebuilt = compile_batch(w, candidate["options"])
            result = rebuilt["result"]
        except Exception:
            pass
        result = downgrade(result, schema, problems)
        write(o / "final_reply_brief.md", "partial · " + problems[0] + "\n")
    write(o / "result.json", result)
    if problems:
        report["downgrade_sha256"] = sha(o / "result.json")
    write(w / "gate_report.json", report)
    trace(w, "consistency_audit", candidate, report)
    print(dump(report)[:490])
    if problems:
        sys.exit(2)


if __name__ == "__main__":
    run(main)
