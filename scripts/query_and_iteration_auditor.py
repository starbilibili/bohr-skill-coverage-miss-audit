from reference_set_builder import *


# The two bundled stage schemas use a small subset of Draft 2020-12.
# Only accept a fully verified positive here. An unfamiliar rule or any
# failure goes to the full validator for the original path and diagnostics.
_STAGE_KEYS = frozenset(("$schema", "type", "required", "properties", "items",
                        "minItems", "minLength", "const", "enum"))
_STAGE_TYPES = {dict: "object", list: "array", str: "string", bool: "boolean", type(None): "null"}


def _stage_valid(value, spec, depth=0):
    if not isinstance(spec, dict) or depth > 32 or not _STAGE_KEYS.issuperset(spec):
        return False
    if "type" in spec and _STAGE_TYPES.get(type(value)) not in many(spec["type"]):
        return False
    if "const" in spec and value is not spec["const"]:
        return False
    if "enum" in spec and (not isinstance(value, str) or value not in spec["enum"]):
        return False
    if isinstance(value, dict):
        if any(k not in value for k in spec.get("required", ())):
            return False
        for key, child in spec.get("properties", {}).items():
            if key in value and not _stage_valid(value[key], child, depth + 1):
                return False
    elif isinstance(value, list):
        if len(value) < spec.get("minItems", 0):
            return False
        if "items" in spec:
            item = spec["items"]
            if item == {"type": "object"}:
                return all(type(x) is dict for x in value)
            return all(_stage_valid(x, item, depth + 1) for x in value)
    elif isinstance(value, str) and len(value) < spec.get("minLength", 0):
        return False
    return True


def stage_schema_errors(value, schema):
    if _stage_valid(value, schema):
        return []
    return validate_against_contract(value, schema, root_schema=schema, return_details=True)


# A negative prefilter only. Core owns all skip, template and token semantics.
_PLACEHOLDER_HINT = re.compile(r"TODO|TBD|FIXME|PLACEHOLDER|FILL_IN|REPLACE_ME|bootstrap_|\{\{", re.I)


def stage_placeholders(value):
    return has_placeholder_guard(value) if _PLACEHOLDER_HINT.search(txt(value)) else []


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
            require(pos < len(tokens) and tokens[pos] == ")", "unbalanced parentheses")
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


def locked_references(w, history, fingerprints):
    """Reuse only a previously audited ledger with identical inputs and full content."""
    audit = next((row for row in reversed(history) if row.get("tool") == "query_iteration_audit"), None)
    lock_path = w / "rules_lock.json"
    frozen_path = w / "frozen_reference_set.json"
    if not audit or not lock_path.is_file() or not frozen_path.is_file():
        return None
    lock_data = load(lock_path)
    if audit.get("output_sha256") != digest(lock_data):
        return None
    if any(lock_data.get(key) != value for key, value in fingerprints.items()):
        return None
    data = readable(frozen_path).read_bytes()
    if not data.endswith(b"\n") or digest(data[:-1]) != lock_data.get("frozen_ref_sha256"):
        return None
    return json.loads(data), lock_data["frozen_ref_sha256"]


def lock_with_accumulator(w, plan, inv, acc=None, *, verified=None):
    local_acc = acc if acc is not None else ErrorAccumulator("plan")
    hits = stage_placeholders(plan)
    if hits:
        local_acc.add(
            "PLACEHOLDER_IN_PLAN",
            f"Plan contains disallowed placeholder token(s): {hits[:5]}",
            path="$.plan",
            fix_hint="Replace all TODO/TBD/FIXME/PLACEHOLDER strings with explicit values.",
        )
    plan_schema = load(ROOT / "schemas/coverage_audit_plan.schema.json")
    schema_errs = stage_schema_errors(plan, plan_schema)
    if schema_errs:
        local_acc.extend_from_schema_errors(schema_errs)

    history = read_trace(w)
    inv_rows = [x for x in history if x.get("tool") == "coverage_inventory"]
    inv_hash = inventory_hash(inv)
    if not inv_rows or inv_rows[-1].get("output_sha256") != inv_hash:
        local_acc.add(
            "INVENTORY_DRIFT",
            "inventory drift",
            path="$.inventory",
            fix_hint="Re-run inventory before locking plan.",
        )

    mp = as_dict(plan.get("matching_policy"))
    for key in ("year_gap", "jaccard"):
        if mp.get(key, RULES["matching"][key]) != RULES["matching"][key]:
            local_acc.add(
                "MATCHING_POLICY_CONFLICT",
                "matching policy conflicts with frozen rules",
                path=f"$.matching_policy.{key}",
                fix_hint=f"Set matching_policy.{key} to {RULES['matching'][key]!r}.",
            )

    fingerprints = dict(
        rules_sha256=digest(RULES), taxonomy_sha256=digest(TAX),
        inventory_sha256=inv_hash, plan_sha256=digest(plan),
    )
    frozen_hash = digest({})
    if isinstance(plan.get("reference_set_source_policy"), dict):
        frozen_path = w / "frozen_reference_set.json"
        cached = locked_references(w, history, fingerprints)
        if cached is None:
            frozen = freeze(inv["references"], plan["reference_set_source_policy"])
            encoded = dump(frozen).encode()
            frozen_hash = digest(encoded)
            if not frozen_path.is_file() or sha(frozen_path) != digest(encoded + b"\n"):
                local_acc.add(
                    "REFERENCE_DRIFT",
                    "reference drift",
                    path="$.reference_set_source_policy",
                    fix_hint="Run reference_set_builder with current plan policy.",
                )
        else:
            frozen, frozen_hash = cached
        if verified is not None:
            verified.update(frozen)

    cp = chunks_path(w, write_mode=False)
    if not cp.exists() or sha(cp) != inv["chunks_sha256"]:
        local_acc.add(
            "CHUNK_DRIFT",
            "chunk drift",
            path="$.corpus_chunks",
            fix_hint="Re-run inventory to refresh corpus_chunks.json.",
        )

    ev = evidence(w)
    trees = {}
    order = []
    queries = as_list(plan.get("queries"))
    for idx, q in enumerate(queries):
        if not isinstance(q, dict):
            local_acc.add("QUERY_INVALID", "query item must be object", path=f"$.queries[{idx}]")
            continue
        key = q.get("query_id")
        it = q.get("iteration_id")
        if key in trees:
            local_acc.add("DUPLICATE_QUERY", f"duplicate query {key}", path=f"$.queries[{idx}].query_id", fix_hint="Use unique query_id values.")
        for ce in cite_errors(q, ev):
            local_acc.add("QUERY_UNVERIFIED_QUOTE", ce, path=f"$.queries[{idx}].anchor", fix_hint="Bind anchor and verbatim quote from non-References corpus_chunks.")
        if isinstance(q.get("rationale"), str) and overclaim_scan(q["rationale"]):
            local_acc.add("QUERY_OVERCLAIM", "query overclaim", path=f"$.queries[{idx}].rationale", fix_hint="Remove overclaiming phrasing from rationale.")
        window = as_dict(q.get("date_window"))
        start, end = window.get("start_date"), window.get("end_date")
        bad_date = False
        for d_name, d in (("start_date", start), ("end_date", end)):
            if d:
                try:
                    datetime.date.fromisoformat(d)
                except ValueError:
                    bad_date = True
                    local_acc.add("INVALID_DATE", f"invalid date {d}", path=f"$.queries[{idx}].date_window.{d_name}", fix_hint="Use YYYY-MM-DD ISO date or null.")
        if not bad_date and start and end and start > end:
            local_acc.add("INVALID_WINDOW", "invalid window", path=f"$.queries[{idx}].date_window", fix_hint="Ensure start_date <= end_date.")
        try:
            trees[key] = parse_expression(as_str(q.get("boolean_expression")))
        except (ValueError, IndexError) as exc:
            local_acc.add("BOOLEAN_SYNTAX", str(exc), path=f"$.queries[{idx}].boolean_expression", fix_hint="Balance quotes and parentheses with AND/OR/NOT.")
        if it and it not in order:
            order.append(it)

    ip = as_dict(plan.get("iteration_policy"))
    order = ip.get("iteration_order") or order
    if len(set(order)) != len(order) or set(order) != {q.get("iteration_id") for q in queries if isinstance(q, dict)}:
        local_acc.add("ITERATION_ORDER", "iteration order", path="$.iteration_policy.iteration_order", fix_hint="Align iteration_order uniquely with query iteration_ids.")

    if acc is None and local_acc.has_errors:
        require(False, "; ".join(local_acc.blocking_issues(limit=5)))

    return dict(
        **fingerprints,
        frozen_ref_sha256=frozen_hash,
        query_asts=trees,
        iteration_order=order,
    )


def lock(w, plan, inv):
    return lock_with_accumulator(w, plan, inv, acc=None)


def main():
    a = parser("plan").parse_args()
    w = a.work
    inv = inventory(w)
    plan = load(a.plan or w / "coverage_audit_plan.json")
    result = lock(w, plan, inv)
    write(w / "coverage_audit_plan.json", plan)
    write(w / "rules_lock.json", result)
    trace(w, "query_iteration_audit", plan, result, roots=inv)
    print(result["plan_sha256"])


if __name__ == "__main__":
    run(main)
