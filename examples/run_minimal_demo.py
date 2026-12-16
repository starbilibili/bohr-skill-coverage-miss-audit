"""Synthetic example only. All generated files live in a temporary sandbox."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from common import *


def launch(w, name, *args, stdlib=False, code=0):
    cmd = [sys.executable, "-B", ROOT / "scripts" / (name + ".py"), "--work", w, *args]
    if stdlib:
        cmd += ["--stdlib-only"]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
    if r.returncode != code:
        raise RuntimeError(name + " " + r.stdout[:450] + r.stderr[-450:])
    return r.stdout


def demo(d, stdlib=False, edit=None, overlay=None, projection=None):
    i, w, o = [d / n for n in ("input files", "work files", "output files")]
    for src in (ROOT / "examples/minimal_case").iterdir():
        write(i / src.name, src.read_bytes())
    data = load(ROOT / "examples/minimal_case_replay.json")
    if edit:
        edit(i, data)

    def go(name, *args):
        return launch(w, name, *args, stdlib=stdlib)

    go("coverage_corpus_inventory", "--input", i, "--case", i / "case.json", "--output", o)
    inv = load(w / "coverage_inventory.json")
    aid = next(
        x["asset_id"] for x in inv["assets"] if x["relpath"] == "search_protocol_and_queries.md"
    )
    for name in ["coverage_audit_plan", "coverage_audit_payload"]:
        write(w / (name + ".json"), dump(data[name]).replace("[S007:", f"[{aid}:") + "\n")
    write(w / "draft.md", data["draft"])
    go("reference_set_builder")
    go("query_and_iteration_auditor", "--plan", w / "coverage_audit_plan.json")
    if overlay:
        overlay(w, inv, data)
    write(w / "review_overlay.json", data["review_overlay"])
    go("coverage_and_miss_analyzer", "--review-overlay", w / "review_overlay.json")
    go("coverage_and_miss_analyzer", "--rollback-verify")
    go("coverage_reconciler", "--payload", w / "coverage_audit_payload.json")
    if projection is not None:
        write(w / "projection.json", projection)
    go(
        "contract_compiler",
        "--case",
        i / "case.json",
        "--output",
        o,
        "--append-missing-claims",
        *(["--projection", w / "projection.json"] if projection is not None else []),
    )
    go("consistency_auditor", "--output", o)
    return i, w, o


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--stdlib-only", action="store_true")
    a = p.parse_args()
    with tempfile.TemporaryDirectory() as t:
        i, w, o = demo(Path(t).resolve(), a.stdlib_only)
        r = load(o / "result.json")
        c = r["conservation_summary"]
        h = (
            subprocess.check_output([sys.executable, "-B", "-I", o / "repro_coverage_audit.py"])
            .decode()
            .strip()
        )
        require(
            h == digest(load(w / "coverage_analysis_results.json"))
            and all(load(w / "gate_report.json")["gates"].values()),
            "gate verification",
        )
        require(
            r["status"] == "partial"
            and [x["added_unique_hits_count"] for x in r["iteration_evaluations"]] == [2, 0, 3]
            and c["eligible_reference_count"] == 7,
            "unexpected example",
        )
        print(
            dump(
                dict(
                    example="synthetic",
                    sha256=h,
                    status=r["status"],
                    gates=8,
                    baseline=c["baseline_hits_count"],
                    final=c["final_hits_count"],
                    residual=c["residual_missed_count"],
                    rollback=load(w / "rollback_verification.json")["hash_match_rate"],
                )
            )
        )


if __name__ == "__main__":
    main()
