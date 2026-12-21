from contract_compiler import *
from common import _core


def _refresh_diagnostics_and_state(w, inv, candidate, gates, problems, final_status):
    passed = not problems
    diag = dict(
        stage="audit",
        case_id=inv["case_id"],
        status=final_status if passed else "partial",
        pipeline_status="complete" if passed else "partial",
        audit_passed=passed,
        gates_passed=sum(1 for v in gates.values() if v),
        blocking_issues=[] if passed else list(problems),
        advisory_issues=list(candidate.get("advisory_issues") or [])[:20],
        uncomputed_required_fields=[],
        bootstrap_only=False,
        bootstrap_placeholder_only=False,
        result_fallback=False,
        next_cmd=(
            ""
            if (passed and final_status == "complete")
            else 'python3 -B "$S/scripts/skill_runner.py" status --work "$W"'
        ),
        timestamp=now(),
    )
    write_json(w / "partial_diagnostics.json", diag)
    if (w / "state.json").is_file():
        mgr = _core("skill_runner").StateManager(w)
        if passed:
            mgr.record_step_ok(
                "audit",
                artifacts={"gate_report": "gate_report.json", "partial_diagnostics": "partial_diagnostics.json"},
                next_cmd="",
                status="complete",
                advisory_issues=diag["advisory_issues"],
                case_id=inv["case_id"],
            )
        else:
            acc = ErrorAccumulator("audit")
            for p_msg in problems:
                acc.add("AUDIT_GATE_FAILED", p_msg, path="$.audit", fix_hint="Inspect gate_report.json and re-run compile/audit.")
            mgr.record_step_fail("audit", acc, next_cmd='python3 -B "$S/scripts/skill_runner.py" audit --work "$W"')


def main():
    a = parser("case", "output").parse_args()
    w = a.work
    inv = inventory(w)
    o = Path(inv["output"])
    require(not a.output or a.output == o, "wrong output")
    ext_map = (inv.get("scan_scope") or {}).get("ext_controls") or {}
    casepath = (Path(inv["input"]) / ext_map[inv["case_path"]]).resolve() if inv["case_path"] in ext_map else Path(inv["input"]) / inv["case_path"]
    require(not a.case or a.case.resolve() == casepath, "wrong case")
    schema, _ = contract(json.loads(decode(readable(casepath).read_bytes())[0]))
    candidate = load(w / "candidate.json")
    encoded = dump(candidate).encode()
    candidate_hash = digest(encoded)
    result = candidate["result"]
    history = read_trace(w)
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
            sha(w / "candidate.json") == digest(encoded + b"\n"),
            "candidate bytes changed",
        )
        require(
            next(x for x in reversed(history) if x["tool"] == "contract_compile")["output_sha256"]
            == candidate_hash,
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
                prior.get("candidate_sha256") == candidate_hash
                and current == prior.get("downgrade_sha256")
            ),
            "result changed",
        )
        require(rollback(w, inv) == load(w / "rollback_verification.json"), "rollback mismatch")
        require(load(w / "tables_index.json") == inv["tables"], "table drift")

    # Replay reads only the published snapshot. Verify the source before
    # launching it, and bind the result to the same bytes again at Gate 5.
    try:
        replay_path = readable(o / "repro_coverage_audit.py")
        require(replay_path.read_bytes() == repro().encode(), "replay source drift")
        replay_snapshot = sha(o / "coverage_snapshot.json")
        replay = subprocess.Popen(
            [sys.executable, "-B", "-I", str(replay_path)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        replay_error = None
    except Exception as exc:
        replay_error = exc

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
        if replay_error:
            raise replay_error
        try:
            replay_stdout, _ = replay.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            replay.kill()
            replay.communicate()
            raise
        for k, v in artifacts(w, candidate).items():
            if k != "report.md":
                require(
                    readable(o / k).read_bytes() == (v if isinstance(v, bytes) else v.encode()),
                    k + " drift",
                )
        require(
            readable(w / "repro_coverage_audit.py").read_text() == repro(), "replay source drift"
        )
        require(replay_snapshot == sha(o / "coverage_snapshot.json"), "replay snapshot drift")
        require(
            replay.returncode == 0
            and replay_stdout.decode().strip() == load(w / "coverage_snapshot.json")["expected_sha256"],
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
            and rows[-1]["output_sha256"] == candidate_hash,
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
        nonlocal r_rec
        r_rec = r = load(w / "reconciled_coverage_audit.json")
        b = readable(o / "final_reply_brief.md").read_text("utf8")
        require(
            r["uncertainty"] and b.strip() and len(b) <= BRIEF_MAX_CHARS and estimate_tokens(b) <= 400,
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

    r_rec = None
    gate(8, eighth)
    final_status = "partial" if problems else candidate["status"]
    error_details = [
        {
            "code": f"GATE_{idx}_FAILED",
            "path": f"$.gates.{idx}",
            "message": p_msg,
            "fix_hint": "Fix the failing gate and re-run compile + audit.",
        }
        for idx, p_msg in enumerate(problems, 1)
    ]
    report = dict(
        gates=gates,
        gates_passed=sum(1 for v in gates.values() if v),
        audit_passed=not problems,
        blocking_issues=problems,
        error_details=error_details,
        fix_hints=[d["fix_hint"] for d in error_details],
        candidate_sha256=candidate_hash,
        status=final_status,
    )
    if problems:
        try:
            rebuilt = compile_batch(w, candidate["options"])
            result = rebuilt["result"]
        except Exception:
            pass
        result = downgrade(result, schema, problems)
        write(o / "final_reply_brief.md", "partial · " + sanitize_partial_text(problems[0]) + "\n")
    else:
        write(
            o / "final_reply_brief.md",
            render_brief(
                r_rec,
                final_status,
                blocking_issues=r_rec.get("blocking_issues"),
                optional_issues=candidate.get("options", {}).get("optional_issues"),
            ),
        )
    write(o / "result.json", result)
    if problems:
        report["downgrade_sha256"] = sha(o / "result.json")
    _refresh_diagnostics_and_state(w, inv, candidate, gates, problems, final_status)
    write(w / "gate_report.json", report)
    trace(w, "consistency_audit", encoded, report, roots=inv)
    print(dump(report)[:490])
    if problems:
        sys.exit(2)


if __name__ == "__main__":
    run(main)
