from reference_set_builder import *


def parse_expression(s):
    tokens = re.findall(r'"[^"]*"|\(|\)|[^\s()"]+', s)
    require(s.count('"') % 2 == 0, "unbalanced quotes")
    pos = 0

    def parse(level=0):
        nonlocal pos
        require(pos < len(tokens), "missing operand")
        k = tokens[pos]
        pos += 1
        if k == "(":
            node = parse()
            require(tokens[pos] == ")", "unbalanced parentheses")
            pos += 1
        elif k.upper() == "NOT":
            node = ["NOT", parse(3)]
        else:
            require(k.upper() not in ("AND", "OR", ")"), "unexpected operator")
            node = ["TERM", k.strip('"')]
        while pos < len(tokens) and tokens[pos] != ")":
            op = tokens[pos].upper()
            precedence = 1 if op == "OR" else 2
            if precedence <= level:
                break
            if op in ("OR", "AND"):
                pos += 1
            else:
                op = "AND"
            node = [op, node, parse(precedence)]
        return node

    node = parse()
    require(pos == len(tokens), "unbalanced expression")
    return node


def lock(w, plan, inv):
    check_schema(plan, "coverage_audit_plan")
    history = lines(w / "tool_trace.jsonl")
    require(
        next(x for x in reversed(history) if x["tool"] == "coverage_inventory")["output_sha256"]
        == inventory_hash(inv),
        "inventory drift",
    )
    for key in ("year_gap", "jaccard"):
        require(
            plan["matching_policy"].get(key, RULES["matching"][key]) == RULES["matching"][key],
            "matching policy conflicts with frozen rules",
        )
    frozen = load(w / "frozen_reference_set.json")
    require(
        freeze(inv["references"], plan["reference_set_source_policy"]) == frozen,
        "reference drift",
    )
    require(sha(w / "corpus_chunks.jsonl") == inv["chunks_sha256"], "chunk drift")
    ev = evidence(w)
    trees = {}
    order = []
    for q in plan["queries"]:
        key = q["query_id"]
        it = q["iteration_id"]
        require(key not in trees, "duplicate query")
        prove(q, ev)
        require(not overclaim_scan(q["rationale"]), "query overclaim")
        window = q["date_window"]
        start, end = window["start_date"], window["end_date"]
        for d in (start, end):
            if d:
                datetime.date.fromisoformat(d)
        require(not start or not end or start <= end, "invalid window")
        trees[key] = parse_expression(q["boolean_expression"])
        if it not in order:
            order.append(it)
    order = plan["iteration_policy"].get("iteration_order") or order
    require(
        len(set(order)) == len(order)
        and set(order) == {q["iteration_id"] for q in plan["queries"]},
        "iteration order",
    )
    return dict(
        rules_sha256=digest(RULES),
        taxonomy_sha256=digest(TAX),
        frozen_ref_sha256=digest(frozen),
        plan_sha256=digest(plan),
        inventory_sha256=inventory_hash(inv),
        query_asts=trees,
        iteration_order=order,
    )


def main():
    a = parser("plan").parse_args()
    w = a.work
    inv = inventory(w)
    plan = load(a.plan or w / "coverage_audit_plan.json")
    result = lock(w, plan, inv)
    write(w / "coverage_audit_plan.json", plan)
    write(w / "rules_lock.json", result)
    trace(w, "query_iteration_audit", plan, result)
    print(result["plan_sha256"])


if __name__ == "__main__":
    run(main)
