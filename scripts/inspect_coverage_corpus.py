from common import *
from harness_core.bounded_io import decode_cursor, encode_cursor


def main():
    p = parser()
    g = p.add_mutually_exclusive_group()
    options = {
        "list": "assets",
        "refs": "references",
        "hits": "hits",
        "iterations": "iterations",
        "ref-graph": "graph",
        "faults": "faults",
        "workflows": "workflow_items",
        "tables": "tables",
    }
    for k, v in options.items():
        g.add_argument("--" + k, action="store_const", const=v, dest="scope")
    for k in ("doc", "record", "search", "regex"):
        g.add_argument("--" + k)
    p.add_argument("--include-references", action="store_true")
    p.add_argument("--cursor", default="")
    for k, d in [("limit", 20), ("max-chars", HARD_MAX_CHARS), ("offset", 0)]:
        p.add_argument("--" + k, type=int, default=d)
    a = p.parse_args()
    inv = inventory(a.work)
    scope = a.scope or "assets"
    if a.record:
        scope = "record"
        rows = [x for x in inv["references"] + inv["hits"] if x["raw_id"] == a.record]
    elif a.doc or a.search or a.regex:
        scope = "chunks"
        pat = re.compile(a.regex or re.escape(a.search or ""), re.I)
        rows = [
            r
            for r in evidence(a.work).values()
            if (not a.doc or a.doc == r["asset_id"])
            and (a.include_references or not r["in_references"])
            and pat.search(r["text"])
        ]
    else:
        rows = inv[scope]
    cur_off = decode_cursor(a.cursor) if a.cursor else None
    start = cur_off if cur_off is not None else max(a.offset, 0)
    cap = min(HARD_MAX_CHARS, max(1, a.max_chars))
    output = [
        dump(
            dict(
                retrieval_scope=scope,
                total=len(rows),
                offset=start,
                diagnostics="" if rows else "broaden terms or inspect --list",
            )
        )
    ]
    for idx, r in enumerate(rows[start : start + max(1, min(50, a.limit))], start):
        room = cap - len("\n".join(output)) - 56
        if room < 80:
            break
        output.append(dump(r)[: min(1200, room)])
    next_off = start + len(output) - 1
    tail = f"--offset {next_off} --cursor {encode_cursor(next_off)}" if next_off < len(rows) else f"--offset {next_off}"
    output.append(tail)
    out = "\n".join(output)[:cap]
    trace(a.work, "inspect", scope, out)
    print(out, end="")


if __name__ == "__main__":
    run(main)
