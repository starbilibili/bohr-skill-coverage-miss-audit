"""Shared file boundaries, evidence matching and portable readers."""

from decimal import Decimal, getcontext
import datetime, hashlib, io, json, math, os, re
import stat, sys, unicodedata, zlib
from collections import defaultdict, Counter
from functools import lru_cache
from pathlib import Path
from contextlib import contextmanager

ROOT = Path(__file__).resolve().parents[1]


def as_dict(v):
    return v if isinstance(v, dict) else {}


def as_list(v):
    return v if isinstance(v, list) else []


def as_str(v):
    return v if isinstance(v, str) else ""


def dump(v):
    return json.dumps(
        v, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":")
    )


def digest(v):
    return hashlib.sha256(v if isinstance(v, bytes) else dump(v).encode()).hexdigest()


def require(ok, msg):
    if not ok:
        raise ValueError(msg)


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


BRIEF_MAX_CHARS = 1200
BRIEF_MAX_TOKENS = 400
HARD_MAX_CHARS = 2400

# Standalone stages use only the individual validators. Import those same
# sources as a private namespace package to avoid starting the CLI framework
# through harness_core/__init__.py. Library callers share the public package.
_core_package = "harness_core"
if Path(sys.argv[0]).stem in {
    "coverage_corpus_inventory", "reference_set_builder", "query_and_iteration_auditor",
    "coverage_and_miss_analyzer", "coverage_reconciler", "contract_compiler", "consistency_auditor",
}:
    _core_package = "_coverage_validators"
    _package = type(sys)(_core_package)
    _package.__path__ = [str(ROOT / "scripts/harness_core")]
    sys.modules[_core_package] = _package

_pending_roots = set()


def set_batch_roots(*roots):
    _pending_roots.update(r if r in _batch_roots else Path(r).resolve() for r in roots if r is not None)
    if _core_package == "harness_core":
        from harness_core import bounded_io
    bounded = sys.modules.get(_core_package + ".bounded_io")
    if bounded:
        bounded.set_batch_roots(*_pending_roots)
        _pending_roots.clear()


def _core(module):
    mod = __import__(_core_package + "." + module, fromlist=[module])
    if _pending_roots:
        set_batch_roots()
    return mod


class _LazyModule:
    def __init__(self, name, loader=__import__):
        self.name, self.loader = name, loader

    def __getattr__(self, attr):
        module = self.loader(self.name)
        return getattr(module, attr)


_cs = _LazyModule("common_schema", _core)
for _name in ("argparse", "base64", "csv", "shutil", "tempfile", "subprocess", "shlex"):
    globals()[_name] = _LazyModule(_name)


def _defer(module, name):
    def call(*args, **kwargs):
        return getattr(_core(module), name)(*args, **kwargs)
    return call


for _name in ("compile_final_reply_brief", "md_bullets", "md_table", "paginate_items",
              "read_records", "truncate_text_bounded", "write_json", "write_json_records"):
    globals()[_name] = _defer("bounded_io", _name)
for _name in ("bootstrap_outputs", "emit_skeletons", "has_placeholder_guard", "scaffold_draft"):
    globals()[_name] = _defer("bootstrap_skeleton", _name)


def __getattr__(name):
    if name in ("ErrorAccumulator", "AccumulatedValidationError"):
        return getattr(_core("error_accumulator"), name)
    if name in ("sqlite3", "zipfile", "html", "xml"):
        return __import__(name)
    raise AttributeError(name)


# Each CLI process handles one batch. Keep the resolved roots for subsequent
# reads and writes, including paths reconstructed from the inventory.
_batch_roots = set()
_root_names = set()


def absolute(p):
    raw = p if isinstance(p, Path) and p.is_absolute() else Path(p).absolute()
    require(".." not in raw.parts, "unsafe parent")
    require(not raw.is_symlink(), "symlink boundary " + str(raw))
    # A fully checked absolute path with no link needs no second realpath walk.
    # Check ancestors above the registered root too, in case a parent changed.
    inside = bool(_batch_roots)
    parent = os.path.dirname(str(raw))
    resolved = raw
    while parent and parent != os.path.dirname(parent):
        if os.path.islink(parent):
            if inside:
                base = Path(parent).parent.resolve()
                require(
                    Path(parent) not in _batch_roots
                    and not any(base.is_relative_to(root) for root in _batch_roots),
                    "symlink boundary " + parent,
                )
            resolved = raw.resolve()
        if inside and parent in _root_names:
            inside = False
        parent = os.path.dirname(parent)
    return resolved


def safe(rel):
    require(
        isinstance(rel, str)
        and rel
        and not re.search(r"(^/|\\|^[A-Za-z]:|[\x00])", rel)
        and all(t not in (".", "..", "") for t in rel.split("/")),
        "unsafe path " + str(rel),
    )
    return rel


def readable(p):
    p = absolute(p)
    m = p.stat().st_mode
    require(stat.S_ISREG(m) and m & 0o444, "file_unreadable " + str(p))
    return p


class _PackageReader:
    def __init__(self, path, device, inode):
        self.stream = path.open("rb", buffering=0)
        st = os.fstat(self.stream.fileno())
        require((st.st_dev, st.st_ino) == (device, inode), "package file changed")

    def __del__(self):
        if hasattr(self, "stream"):
            self.stream.close()


# Reuse open descriptors on network filesystems, never the bytes. A
# replacement gets a new identity, and in-place edits are read each time.
_package_file = lru_cache(maxsize=12)(_PackageReader)


def package_bytes(p):
    path = readable(p)
    st = path.stat()
    if not hasattr(os, "pread") or not path.is_relative_to(ROOT):
        return path.read_bytes()
    stream = _package_file(path, st.st_dev, st.st_ino).stream
    data = os.pread(stream.fileno(), st.st_size + 1, 0)
    require(len(data) == st.st_size, "package file size changed")
    return data


def sha(p):
    h = hashlib.sha256()
    with readable(p).open("rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def load(p):
    data = (package_bytes(p) if isinstance(p, Path) and p.is_relative_to(ROOT)
            else readable(p).read_bytes())
    return json.loads(data.decode("utf-8-sig"))


def trace_path(w, write_mode=False):
    jp = Path(w) / "tool_trace.json"
    lp = Path(w) / "tool_trace.jsonl"
    if write_mode or jp.is_file() or not lp.is_file():
        return jp
    return lp


def chunks_path(w, write_mode=False):
    jp = Path(w) / "corpus_chunks.json"
    lp = Path(w) / "corpus_chunks.jsonl"
    if write_mode or jp.is_file() or not lp.is_file():
        return jp
    return lp


def lines(p):
    path = Path(p)
    if not path.exists() and path.suffix == ".json":
        legacy = path.with_suffix(".jsonl")
        if legacy.exists():
            path = legacy
    text = readable(path).read_text("utf-8-sig").strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
        if isinstance(parsed, list):
            return parsed
        if isinstance(parsed, dict) and isinstance(parsed.get("records"), list):
            return parsed["records"]
        return [parsed]
    except ValueError:
        return [json.loads(l) for l in text.splitlines() if l.strip()]


def read_trace(w):
    tp = trace_path(w, write_mode=False)
    return lines(tp) if tp.exists() else []


def chmod(p, m):
    try:
        os.chmod(p, m)
    except OSError:
        pass


def mkdir(p):
    p = absolute(p)
    if not p.exists():
        mkdir(p.parent)
        p.mkdir(exist_ok=True)
        chmod(p, 0o755)
    return p


@contextmanager
def atomic(p):
    p = absolute(p)
    require(not p.is_relative_to("/input"), "read-only input")
    if not p.parent.is_dir():
        mkdir(p.parent)
    fd, tmp = tempfile.mkstemp(dir=p.parent, suffix=".tmp")
    os.close(fd)
    try:
        os.chmod(tmp, 0o600)
        yield Path(tmp)
        os.chmod(tmp, 0o644)
        os.replace(tmp, p)
    finally:
        Path(tmp).unlink(missing_ok=True)


def write(p, v):
    with atomic(p) as t:
        if isinstance(v, bytes):
            t.write_bytes(v)
        else:
            t.write_text(v if isinstance(v, str) else dump(v) + "\n", "utf8")


def write_canonical(p, value):
    """Write the canonical JSON line and return the bytes used for trace digests."""
    encoded = dump(value).encode()
    write(p, encoded + b"\n")
    return encoded


def encoded_utf8_size(value):
    """Return exact UTF-8 byte length written by write(path, value) (with trailing newline)."""
    return len(dump(value).encode("utf-8")) + 1


def encoded_row_sizes(rows):
    """Return exact serialized UTF-8 byte length (+1 separator) per array element."""
    return [len(dump(x).encode("utf-8")) + 1 for x in rows]


def write_lines(p, rows):
    data = list(rows)
    if Path(p).suffix == ".json":
        write(p, data)
    else:
        write(p, "".join(dump(x) + "\n" for x in data))


def replay_command(w, roots=None):
    argv, inv = sys.argv, roots or load(w / "coverage_inventory.json")
    roots = [
        (ROOT, "S"),
        (Path(inv["input"]), "I"),
        (w, "W"),
        (Path(inv["output"]), "O"),
    ]
    roots.sort(key=lambda pair: len(str(pair[0])), reverse=True)

    def portable(arg):
        option, sep, value = arg.partition("=") if arg.startswith("--") else ("", "", arg)
        if (
            value
            and not value.startswith(("-", "{"))
            and ("/" in value or (len(value) < 230 and Path(value).exists()))
        ):
            path = Path(value).resolve()
            prefix = shlex.quote(option + sep) if sep else ""
            for base, variable in roots:
                if path.is_relative_to(base):
                    tail = path.relative_to(base).as_posix()
                    suffix = "" if tail == "." else "/" + shlex.quote(tail)
                    return prefix + '"$' + variable + '"' + suffix
            if Path(value).is_absolute():
                return prefix + '"$W"/' + shlex.quote(path.name)
        for root, name in roots:
            if str(root) in arg:
                return shlex.quote("[redacted]")
        return shlex.quote(arg)

    return (
        'python3 -B "$S"/scripts/'
        + shlex.quote(Path(argv[0]).name)
        + " "
        + " ".join(portable(arg) for arg in argv[1:] if arg != "--stdlib-only")
    )


def inventory_hash(inv):
    # Different sandbox locations must give the same provenance fingerprint.
    return digest({k: v for k, v in inv.items() if k not in ("input", "work", "output")})


def trace(w, tool, inputs, outputs, *, roots=None, **extra):
    rp = trace_path(w, write_mode=False)
    wp = trace_path(w, write_mode=True)
    inv = roots or load(w / "coverage_inventory.json")
    history = lines(rp) if rp.exists() else []
    row = dict(
        tool=tool,
        sequence=len(history) + 1,
        input_sha256=digest(inputs),
        output_sha256=inventory_hash(outputs)
        if tool == "coverage_inventory"
        else digest(outputs),
        replay_cmd=replay_command(w, inv),
        **extra,
    )
    write_lines(wp, history + [row])


def _resolve_options(opts):
    _batch_roots.clear()
    _root_names.clear()
    for name in ("work", "input", "output"):
        path = getattr(opts, name, None)
        if path:
            root = absolute(path)
            _batch_roots.add(root)
            _root_names.add(str(root))
    set_batch_roots(*_batch_roots)
    # Resolve the roots together, independent of argument order. During
    # replay keep auxiliary paths intact until inventory() registers the
    # input and output roots and readable() can check every component.
    for name, value in vars(opts).items():
        if isinstance(value, Path):
            if hasattr(opts, "input") or name in (
                "work",
                "output",
                "facets_out",
            ):
                setattr(opts, name, absolute(value))
            else:
                absolute(value)
                setattr(opts, name, value.absolute())
    return opts


class BatchParser:
    """Parse simple stage invocations directly. Preserve argparse for the full CLI."""
    def __init__(self):
        self.options = []
        self.standard = None

    def add_argument(self, *args, **kwargs):
        if self.standard is not None:
            return self.standard.add_argument(*args, **kwargs)
        self.options.append((args, kwargs))

    def _standard(self):
        if self.standard is None:
            self.standard = argparse.ArgumentParser()
            for args, kwargs in self.options:
                self.standard.add_argument(*args, **kwargs)
        return self.standard

    def __getattr__(self, attr):
        return getattr(self._standard(), attr)

    def parse_args(self, *args, **kwargs):
        if not args and not kwargs and self.standard is None:
            fast = self._named(sys.argv[1:])
            if fast is not None:
                return _resolve_options(fast)
        return _resolve_options(self._standard().parse_args(*args, **kwargs))

    def _named(self, argv):
        from types import SimpleNamespace
        flags = {}
        values = {}
        for names, spec in self.options:
            if len(names) != 1 or not names[0].startswith("--"):
                return None
            name = names[0]
            key = name[2:].replace("-", "_")
            if spec == {"action": "store_true"}:
                cast, default = None, False
            elif spec == {"type": Path} or name == "--work":
                cast, default = Path, None
            elif set(spec) == {"default"}:
                cast, default = str, spec["default"]
            elif spec.get("action") == "extend":
                values[key] = spec["default"]
                continue
            else:
                return None
            flags[name] = (key, cast)
            values[key] = default
        tokens = iter(argv)
        for flag in tokens:
            if flag not in flags:
                return None
            key, cast = flags[flag]
            if cast:
                arg = next(tokens, None)
                if not arg or arg.startswith("-"):
                    return None
                values[key] = cast(arg)
            else:
                values[key] = True
        return SimpleNamespace(**values) if values.get("work") else None


def parser(*names):
    a = BatchParser()
    a.add_argument("--work", type=Path, required=True)
    a.add_argument("--stdlib-only", action="store_true")
    for n in names:
        a.add_argument("--" + n, type=Path)
    return a


def run(main):
    try:
        main()
    except Exception as e:
        if "--work" in sys.argv:
            w = absolute(sys.argv[sys.argv.index("--work") + 1])
            if (w / "coverage_inventory.json").is_file():
                write(
                    w / "blocking_issues.json",
                    dict(blocking_issues=[str(e)[:400]], stage=Path(sys.argv[0]).stem),
                )
        print("BLOCKED", str(e)[:390], file=sys.stderr)
        sys.exit(2)


def separate(*paths):
    for a in paths:
        for b in paths:
            if a is not b:
                require(not a.is_relative_to(b), "overlapping roots")
    require(len(set(paths)) == len(paths), "duplicate root")


_JOINS = re.compile(r"(?<=\w)-[ \t]*\r?\n\s*(?=\w)")
_PUNCT = str.maketrans("–—−‐‑“”’‘", '-----""' + "''")
_EMPTY_QUOTE = re.compile(r"[.\s…]")
_GAP = re.compile(r"\.{3,}|…")
_LEFT_DIGIT = re.compile(r"\d\.?$")
_RIGHT_DIGIT = re.compile(r"\.?\d")


def normalize(s, join=False):
    s = (
        unicodedata.normalize("NFKC", s)
        .translate(_PUNCT)
        .replace("\xad", "")
    )
    s = _JOINS.sub("\ue000", s)
    return " ".join(s.replace("\ue000", "" if join else "-").split()).casefold()


def quote_in_text(quote, text):
    if not as_str(quote) or not isinstance(text, str) or not _EMPTY_QUOTE.sub("", quote):
        return False
    if "\f" in text:
        if text.count("\f") != 1 or re.search(
            r"(?:^|[\n\f])\s*#*\s*(references|bibliography|参考文献)\s*(?:\n|$)",
            text,
            re.I,
        ):
            return False
        left, right = text.split("\f", 1)
        if quote_in_text(quote, left) or quote_in_text(quote, right):
            return False
        text = left.rstrip() + "\n" + right.lstrip()
    for join in (True, False):
        bits = [b.strip() for b in _GAP.split(normalize(quote, join)) if b.strip()]
        pos = 0
        body = normalize(text, join)
        for b in bits:
            # Literal search avoids compiling a distinct regex for each quoted title.
            while True:
                start = body.find(b, pos)
                if start < 0:
                    break
                end = start + len(b)
                left_ok = not b[0].isdigit() or not _LEFT_DIGIT.search(body[max(0, start-2):start])
                right_ok = not b[-1].isdigit() or not _RIGHT_DIGIT.match(body[end:end+2])
                if left_ok and right_ok:
                    pos = end
                    break
                pos = start + 1
            if start < 0:
                break
        else:
            if bits:
                return True
    return False


def compact(anchors, max_n=12):
    if isinstance(anchors, str):
        matches = list(re.finditer(r"\[[^\]\n]*:(?:l\d+-l\d+|col\d+(?:-\d+)?)\]", anchors))
        if len(matches) <= max_n:
            return anchors.rstrip(" ,|")
        return anchors[: matches[max_n - 1].end()].rstrip(" ,|") + f" …(+{len(matches) - max_n})"
    a = [str(x).strip(" ,|[]–-") for x in anchors]
    return ", ".join(a[:max_n]) + (f" …(+{len(a) - max_n})" if len(a) > max_n else "")


compact_anchors = compact


def decode(b):
    for e in (
        ["utf-8-sig"]
        + (["utf-16"] if b.startswith((b"\xff\xfe", b"\xfe\xff")) else [])
        + ["gb18030", "cp1252"]
    ):
        try:
            return b.decode(e), e
        except UnicodeError:
            pass
    return b.decode("cp1252", "replace"), "cp1252-lossy"


# Empty user password only, PDF Standard Security revisions 2 and 3.
def rc4(key, b):
    s = list(range(256))
    j = 0
    for i in range(256):
        j = (j + s[i] + key[i % len(key)]) % 256
        s[i], s[j] = s[j], s[i]
    i = j = 0
    out = bytearray()
    for x in b:
        i = (i + 1) % 256
        j = (j + s[i]) % 256
        s[i], s[j] = s[j], s[i]
        out.append(x ^ s[(s[i] + s[j]) % 256])
    return bytes(out)


PAD = bytes.fromhex("28bf4e5e4e758a4164004e56fffa01082e2e00b6d0683e802f0ca9fe6453697a")


def md5(b):
    return hashlib.md5(b).digest()


def empty_key(enc, fid):
    rev = enc["/R"]
    if rev == 3 and "/Length" not in enc:
        for bits in (40, 128):
            try:
                return empty_key({**enc, "/Length": bits}, fid)
            except ValueError:
                continue
        raise ValueError("locked")
    require(rev in (2, 3) and enc["/Filter"] == "/Standard", "unsupported encryption")
    n = 5 if rev == 2 else int(enc.get("/Length", 40)) // 8
    key = md5(PAD + enc["/O"] + enc["/P"].to_bytes(4, "little", signed=True) + fid)[:n]
    if rev == 2:
        check = rc4(key, PAD)
    else:
        for _ in range(50):
            key = md5(key)[:n]
        check = md5(PAD + fid)
        for i in range(20):
            check = rc4(bytes(x ^ i for x in key), check)
    require(enc["/U"].startswith(check), "locked")
    return key


def decrypt_stream(key, num, gen, raw, size):
    seed = key + num.to_bytes(3, "little") + gen.to_bytes(2, "little")
    return rc4(md5(seed)[: min(16, len(key) + 5)], raw[:size])


WRAPS = (
    "schema",
    "json_schema",
    "output_schema",
    "result_schema",
    "result_json",
    "response_schema",
    "result_json_schema",
)
TYPES = {
    "object": dict,
    "array": list,
    "string": str,
    "boolean": bool,
    "integer": int,
    "number": (int, float),
    "null": type(None),
}
KEYS = set(
    "type properties required enum const nullable anyOf oneOf allOf items additionalProperties $schema $defs definitions $ref pattern minimum maximum minItems maxItems minLength maxLength title default description examples format".split()
)


def _normalize_schema_types(node):
    if isinstance(node, dict):
        props = node.get("properties")
        if isinstance(props, dict):
            node = {
                **node,
                "properties": {
                    k: (
                        {"type": t}
                        if isinstance(t, str) and t in TYPES
                        else _normalize_schema_types(t)
                    )
                    for k, t in props.items()
                },
            }
        for key in ("items", "additionalProperties", "unevaluatedProperties", "unevaluatedItems"):
            if isinstance(node.get(key), dict):
                node = {**node, key: _normalize_schema_types(node[key])}
        for key in ("allOf", "anyOf", "oneOf"):
            if isinstance(node.get(key), list):
                node = {**node, key: [_normalize_schema_types(x) for x in node[key]]}
        for key in ("$defs", "definitions"):
            if isinstance(node.get(key), dict):
                node = {**node, key: {k: _normalize_schema_types(v) for k, v in node[key].items()}}
    return node


def contract(case):
    fallback = load(ROOT / "schemas/result_fallback.schema.json")
    schema, notes = _cs.discover_output_contract(as_dict(case), fallback_schema=fallback)
    schema = _normalize_schema_types(schema)
    return schema, notes


def deref(s, root):
    return _cs.deref(s, root)


def validate_against_contract(
    value,
    schema,
    notes=None,
    *,
    root=None,
    root_schema=None,
    accumulator=None,
    return_details=False,
):
    r_schema = root_schema if root_schema is not None else (root if root is not None else schema)
    return _cs.validate_against_contract(
        value,
        schema,
        notes=notes,
        root_schema=r_schema,
        accumulator=accumulator,
        return_details=return_details,
    )


def schema_choices(spec, root):
    return _cs.schema_choices(spec, root)


def prune_closed(value, subschema, root_schema=None):
    root = root_schema if root_schema is not None else subschema
    # For a simple object schema, a flat row projection is just a key filter.
    # Leave all conditionals, nested contracts and validation to the engine.
    if (not isinstance(value, dict) or not isinstance(subschema, dict)
            or subschema.keys() - {"$schema", "$defs", "definitions", "title", "description",
                                    "type", "properties", "required", "additionalProperties"}):
        return _cs.prune_closed(value, subschema, root)
    arrays = {}
    props = as_dict(subschema.get("properties"))
    for name, spec in props.items():
        rows = value.get(name)
        if not (isinstance(rows, list) and rows and isinstance(spec, dict)
                and spec.get("type") == "array"
                and not spec.keys() - {"type", "items", "minItems", "maxItems"}):
            continue
        row = spec.get("items")
        if isinstance(row, dict) and set(row) == {"$ref"}:
            row = deref(row, root)
        if (not isinstance(row, dict) or row.get("type") != "object"
                or row.keys() - {"type", "properties", "additionalProperties", "required"}
                or row.get("additionalProperties", True) not in (True, False)):
            continue
        keys = as_dict(row.get("properties"))
        if any(v != {} for v in keys.values()):
            continue
        if row.get("additionalProperties") is False:
            rows = [{k: v for k, v in x.items() if k in keys} if isinstance(x, dict) else x
                    for x in rows]
        arrays[name] = rows
    if arrays:
        props = {k: {} if k in arrays else v for k, v in props.items()}
        return _cs.prune_closed({**value, **arrays}, {**subschema, "properties": props}, root)
    return _cs.prune_closed(value, subschema, root)


def property_specs(schema, name):
    return _cs.property_specs(schema, name)


def status_of(schema, success):
    return _cs.status_of(schema, success)


def with_status(obj, schema, success):
    return _cs.with_status(obj, schema, success)


def downgrade(obj, schema, errors):
    return _cs.downgrade(obj, schema, errors)


def early_partial_result(case_id, schema, sources, uncertainty, extra=None):
    base = {}
    if isinstance(schema, dict):
        for k, pspec in as_dict(schema.get("properties")).items():
            if k in as_list(schema.get("required")):
                base[k] = _cs.build_schema_placeholder(pspec, schema)
    base.update(
        case_id=case_id,
        sources=sources,
        uncertainty=list(uncertainty) or ["coverage pending"],
        change_records=["inventory complete"],
    )
    if isinstance(extra, dict):
        base.update(extra)
    return prune_closed(with_status(base, schema, False), schema, schema)


class TraceLogger:
    def __init__(self, w):
        self.work = w

    def log(self, *args, **kw):
        trace(self.work, *args, **kw)


RULES = load(ROOT / "config/coverage_and_miss_rules.yaml")
TAX = load(ROOT / "config/evidence_and_audit_taxonomy.yaml")
FAULTS = re.compile(TAX["faults"], re.I)
getcontext().prec = 28

# BEGIN PORTABLE
PRIVATE_RAW_KEYS = frozenset(
    {
        "file",
        "file_paths",
        "path",
        "local_path",
        "attachment",
        "attachments",
        "abs_path",
        "local_uri",
    }
)


@lru_cache(maxsize=1024)
def _private(key):
    return key.casefold().replace("-", "_") in PRIVATE_RAW_KEYS


def strip_private_raw_fields(obj):
    # Copy only the paths leading to a removed key. Clean branches are read-only.
    out = obj
    if isinstance(obj, dict):
        for k, v in obj.items():
            if _private(k):
                if out is obj:
                    out = obj.copy()
                del out[k]
            elif isinstance(v, (list, dict)):
                clean = strip_private_raw_fields(v)
                if v is not clean:
                    if out is obj:
                        out = obj.copy()
                    out[k] = clean
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            if isinstance(v, (list, dict)):
                clean = strip_private_raw_fields(v)
                if v is not clean:
                    if out is obj:
                        out = obj.copy()
                    out[i] = clean
    return out


sanitize_work_raw = strip_private_raw_fields


def many(x):
    return x if isinstance(x, list) else [x] if x is not None and x != "" else []


def txt(x):
    if isinstance(x, list):
        return " ".join(map(txt, x))
    if isinstance(x, dict):
        return txt(list(x.values()))
    return "" if x is None else str(x)


def truth(x):
    return txt(x).lower().strip() in {"yes", "1", "true", "y"}


def latex(s):
    if not any(c in s for c in "{}\\$"):
        return s
    s = re.sub(r"\$[_^](\{[^{}$]+\}|[^$]+)\$", r"\1", s)
    s = re.sub(r"(?<!\\)[_^]\{([^{}]+)\}", r"\1", s)
    return (
        re.sub(r"""\\['"\x60^~=.](?:\{)?([A-Za-z])\}?""", r"\1", s)
        .replace("{", "")
        .replace("}", "")
    )


RELATION_KEYS = {
    "is-preprint-of", "has-preprint", "preprint-of", "updates", "is-updated-by",
    "is-correction-of", "is-corrected-by", "erratum-for", "replaces", "is-replaced-by",
}
CORRECTION_PREFIX = r"^\s*(?:(?:author|publisher)\s+correction|erratum|corrigendum|correction)\s*:\s*"


DOI_PREFIX = re.compile(r"^(?:doi:\s*|https?://(?:dx\.)?doi.org/)")
DOI_VALID = re.compile(RULES["matching"]["doi"])
CORRECTION_RX = re.compile(CORRECTION_PREFIX, re.I)


def related_dois(relation):
    result = set()
    for rel in many(relation):
        if isinstance(rel, dict):
            values = [v for k, entries in rel.items()
                      if k.lower().replace("_", "-") in RELATION_KEYS for v in many(entries)]
        else:
            values = [rel]
        for v in values:
            if isinstance(v, dict):
                v = v.get("id") or v.get("DOI") or v.get("doi")
            doi = DOI_PREFIX.sub("", txt(v).strip().lower()).rstrip(".,;")
            if DOI_VALID.fullmatch(doi):
                result.add(doi)
    return sorted(result)


def is_correction(kind, title):
    return txt(kind).strip().lower() in {"erratum", "correction", "corrigendum"} or bool(
        CORRECTION_RX.match(title)
    )


# END PORTABLE
MATERIALS_KEYS = (
    "materials_dir", "materials_root", "corpus_dir", "corpus_root",
    "documents_dir", "docs_dir", "data_dir", "data_root",
    "source_dir", "source_root", "sources_dir",
)
CONTROL_DIRS = {
    "work", "output", "_work", "_output", ".git", "__pycache__",
    ".pytest_cache", ".mypy_cache", "node_modules",
}
CONTROL_FILES = {
    ".ds_store", "thumbs.db", "rubric.json", "grading_rubric.json",
    "answer_key.json", "expected_result.json", "expected_output.json",
}


def resolve_input_scope(input_base, case_path=None, task_path=None):
    input_base = absolute(input_base)
    exp_case = absolute(case_path) if case_path else None
    if exp_case and exp_case.is_file():
        c = exp_case
    elif (input_base / "case.json").is_file():
        c = input_base / "case.json"
    elif input_base.parent != input_base and (input_base.parent / "case.json").is_file():
        c = input_base.parent / "case.json"
    else:
        c = exp_case or (input_base / "case.json")

    exp_task = absolute(task_path) if task_path else None
    if exp_task and exp_task.is_file():
        t = exp_task
    elif (input_base / "task.md").is_file():
        t = input_base / "task.md"
    elif c.parent != input_base and (c.parent / "task.md").is_file():
        t = c.parent / "task.md"
    else:
        t = exp_task or (input_base / "task.md")

    case_obj = None
    if c.is_file():
        try:
            loaded = json.loads(decode(readable(c).read_bytes())[0])
            if isinstance(loaded, dict):
                case_obj = loaded
        except Exception:
            case_obj = None

    allowed = [input_base]
    if c.parent not in allowed:
        allowed.append(c.parent)

    def _within(cand):
        return any(cand.is_relative_to(b) for b in allowed)

    mat_root = None
    warnings = []
    declared_rels = set()
    if case_obj:
        for key in ("assets", "resources", "files", "documents", "reference_set_files", "search_result_files"):
            val = case_obj.get(key)
            for x in (val if isinstance(val, list) else [val] if val is not None else []):
                name = (
                    (x.get("path") or x.get("file") or x.get("filename"))
                    if isinstance(x, dict) else (x if isinstance(x, str) else "")
                )
                if name:
                    declared_rels.add(str(name).removeprefix("/input/").lstrip("./"))
        containers = [case_obj] + [
            case_obj[k] for k in ("input", "paths", "inputs") if isinstance(case_obj.get(k), dict)
        ]
        for container in containers:
            for key in MATERIALS_KEYS:
                val = container.get(key)
                if not isinstance(val, str) or not val.strip():
                    continue
                cand = Path(val.strip())
                opts = [cand] if cand.is_absolute() else [c.parent / cand, input_base / cand]
                for opt in opts:
                    try:
                        res = opt.resolve()
                    except OSError:
                        continue
                    if not _within(res) or not res.is_relative_to(input_base):
                        if not _within(res):
                            warnings.append(f"out_of_bounds_materials_path:{key}={val}")
                        continue
                    if res.is_dir():
                        mat_root = res
                        break
                if mat_root is not None:
                    break
                warnings.append(f"declared_materials_missing:{key}={val}")
            if mat_root is not None:
                break

    if mat_root is None:
        mat_root = input_base
    mat_rel = mat_root.relative_to(input_base).as_posix()
    return {
        "input_base": input_base,
        "case_path": c,
        "task_path": t,
        "materials_root": mat_root,
        "materials_rel": mat_rel,
        "declared_rels": sorted(declared_rels),
        "warnings": warnings,
    }


def scan(i, exclude, scope=None):
    scope = scope or {}
    mat_rel = scope.get("materials_rel") or "."
    declared_rels = set(scope.get("declared_rels") or ())
    keep_controls = set(scope.get("keep_controls") or ())
    ext_controls = scope.get("ext_controls") or {}
    exclude_set = set(exclude or ())
    skip_controls = bool(scope.get("isolate_controls", True))

    def _in_scope(rel, is_dir=False):
        if mat_rel == ".":
            return True
        if rel in keep_controls or rel in declared_rels:
            return True
        if rel == mat_rel or rel.startswith(mat_rel + "/"):
            return True
        if is_dir and (mat_rel + "/").startswith(rel + "/"):
            return True
        return False

    def visit(p):
        for f in sorted(p.iterdir()):
            rel = f.relative_to(i).as_posix()
            if rel in exclude_set:
                continue
            fname_low = f.name.lower()
            is_d = f.is_dir() and not f.is_symlink()
            if skip_controls and rel not in declared_rels and rel not in keep_controls:
                if is_d and fname_low in CONTROL_DIRS:
                    continue
                if not is_d and not f.is_symlink() and fname_low in CONTROL_FILES:
                    continue
            if not _in_scope(rel, is_dir=is_d):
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

    out = dict(visit(i))
    for rel, rel_or_abs in sorted(ext_controls.items()):
        if rel in exclude_set:
            continue
        ep = Path(rel_or_abs) if Path(rel_or_abs).is_absolute() else (i / rel_or_abs).resolve()
        if ep.is_file():
            try:
                out[rel] = dict(sha256=sha(ep))
            except (OSError, ValueError):
                out[rel] = dict(issue="file_unreadable")
    return out


class _Pattern:
    """Compile stage-specific patterns once, on first use."""
    def __init__(self, source, flags=0):
        self.source = source
        self.flags = flags

    def __getattr__(self, method):
        compiled = re.compile(self.source, self.flags)
        self.__dict__.update(search=compiled.search, finditer=compiled.finditer,
                             split=compiled.split, fullmatch=compiled.fullmatch, sub=compiled.sub)
        return getattr(compiled, method)


STUDY_SECTION = (
    r"Introduction|Background|Methods?|Materials?\s+and\s+Methods|Patients?\s+and\s+Methods|"
    r"Methods\s+and\s+Materials|Evaluation|Study\s+Design|Methodology|Experimental(?:\s+\w+)?|"
    r"Results(?:\s+and\s+Discussion)?|Discussion|引言|背景|材料与方法|研究方法|方法|结果|讨论"
)
BODY_HEADING = _Pattern(
    r"[#\s\d.IVX-]*(?:Appendix|Supplementary|Supporting Information|Extended Data|Tables|Figures|"
    rf"{STUDY_SECTION}|Conclusions?|附录|补充材料)"
    r"(?:\s*(?:[A-Z]\d*|\d+|Materials?|Information|Methods|Tables|Figures))?"
    r"(?:\s*[:：–—-].*)?",
    re.I,
)
LEX = re.compile(rb"%[^\r\n]*|<<|>>|<[a-fA-F0-9\s]*>|\[|\]|\(|/?[^\s<>\[\]()%/]+")
REF = re.compile(rb"(\d+)\s+\d+\s+R\b")
TEXT_MARKS = ("highlight", "underline", "strikeout", "squiggly")
PDF_OBJECT = re.compile(rb"(\d+)\s+(\d+)\s+obj\b(.*?)endobj", re.S)
PDF_BACKENDS = {
    "fitz": """import fitz
doc=fitz.open(p)
if doc.needs_pass and not doc.authenticate(''): raise ValueError('locked')
pages=[x.get_text('text') for x in doc]""",
    "pdftotext": None,
    "pypdf": """from pypdf import PdfReader
doc=PdfReader(p)
if doc.is_encrypted and not doc.decrypt(''): raise ValueError('locked')
pages=[x.extract_text() or '' for x in doc.pages]""",
    "pdfminer": "from pdfminer.high_level import extract_text\npages=extract_text(p).split('\\f')",
    "pdfplumber": "import pdfplumber\npages=[x.extract_text() or '' for x in pdfplumber.open(p,password='').pages]",
}
BAD_GLYPH = re.compile(r"�|\(cid:\d+\)")
UNSAFE_CONTROL = re.compile(r"[\x00-\x08\x0e-\x1f]")
MIN_READABLE = 20
ABSTRACT_LABEL = re.compile(
    r"^(Methods?|Results?|Background|Conclusion|目的|方法|结果)[:：]", re.I
)
MISSING = {"", "NA", "N/A", "NaN", "ND", "NULL"}
DOCS = set(".pdf .txt .tex .docx .md .html .htm .xml".split())


# Keep the historical reader API without parsing every format reader in
# processes that only verify a JSON ledger.
def _reader(name):
    def call(*args, **kwargs):
        import coverage_corpus_inventory
        return getattr(coverage_corpus_inventory, name)(*args, **kwargs)
    return call


for _name in (
    'leaves_references', 'pdfstr', 'pdf_tokens', 'values', 'pdf_lines',
    'ordered', 'cmap_for', 'pdf_boxes', 'pdf_trailer', 'parse_pdf',
    'clean', 'extract_pdf', 'office', 'xlsx', 'bib_entries',
    'ris_entries', 'sqltables', 'chunks', 'line_chunks', 'same_page_chunks',
    'cross_page_chunks', 'md_tables', 'date_value', 'record', 'parse_xml',
    'content', 'parse_europepmc_xml', 'parse_publisher_xml', 'parse_html_doc',
):
    globals()[_name] = _reader(_name)


scalar = txt
bibtex = bib_entries
prune_for_schema = prune_closed


def inventory(w):
    inv = load(w / "coverage_inventory.json")
    require(w == Path(inv["work"]), "wrong work")
    roots = [absolute(inv[k]) for k in ("input", "work", "output")]
    separate(*roots)
    _batch_roots.update(roots)
    _root_names.update(map(str, roots))
    set_batch_roots(*_batch_roots)
    return inv


def check_schema(v, name):
    errors = validate_against_contract(v, load(ROOT / f"schemas/{name}.schema.json"))
    require(not errors, str(errors[:10]))


_evidence_cache = {}


def evidence(w):
    cp = readable(chunks_path(w))
    st = cp.stat()
    key = (str(cp.resolve()), st.st_mtime_ns, st.st_size)
    # A same-size edit with restored mtime still invalidates the parsed evidence.
    stamp = (st.st_ino, st.st_ctime_ns)
    cached = _evidence_cache.get(key)
    if cached is None or cached[0] != stamp:
        rows = {x["anchor"]: x for x in lines(cp)}
        _evidence_cache.clear()
        _evidence_cache[key] = (stamp, rows)
    return _evidence_cache[key][1]


def citation_pairs(row):
    primary_a = row.get("evidence_anchor") or row.get("anchor") or row.get("source_anchor")
    primary_q = row.get("evidence_quote") or row.get("quote") or row.get("source_quote")
    aq = as_dict(row.get("anchor_quotes"))
    extra_anchors = []
    for key in ("anchors", "evidence_anchors", "source_anchors"):
        extra_anchors.extend(many(row.get(key)))
    pairs = []
    seen_anchors = set()
    if isinstance(primary_a, list):
        extra_anchors = list(primary_a) + extra_anchors
        primary_a = None
    if primary_a:
        q_val = aq[primary_a] if primary_a in aq else primary_q
        pairs.append((primary_a, q_val))
        seen_anchors.add(primary_a)
    for ak, qv in aq.items():
        if ak not in seen_anchors:
            pairs.append((ak, qv))
            seen_anchors.add(ak)
    for ak in extra_anchors:
        if ak and ak not in seen_anchors:
            pairs.append((ak, aq.get(ak, primary_q)))
            seen_anchors.add(ak)
    return pairs


def cite_errors(row, ev, assets=None, *, verified=None):
    if not isinstance(row, dict):
        return ["invalid citation row"]
    pairs = citation_pairs(row)
    if not pairs:
        return ["unverified quote None"]

    def resolve_block(anchor):
        if anchor in ev:
            return ev[anchor]
        if isinstance(anchor, str) and not anchor.startswith("[") and ":" in anchor:
            alt = f"[{anchor}]"
            if alt in ev:
                return ev[alt]
        return {}

    errs = []
    for anchor, quote in pairs:
        cacheable = verified is not None and assets is None and isinstance(quote, str)
        if cacheable and (anchor, quote) in verified:
            continue
        block = resolve_block(anchor)
        if not (
            block
            and not block.get("in_references")
            and (assets is None or block["asset_id"] in assets)
            and isinstance(quote, str)
            and quote.strip()
            and quote_in_text(quote, block["text"])
        ):
            errs.append(f"unverified quote {anchor}")
        elif cacheable:
            verified.add((anchor, quote))
    return errs


def prove(row, ev, assets=None):
    errs = cite_errors(row, ev, assets=assets)
    require(not errs, errs[0] if len(errs) == 1 else "; ".join(errs))


def prose(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if k not in TAX["skip"] and k not in ("anchor_quotes", "evidence_anchors", "anchors", "source_anchors"):
                yield from prose(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from prose(v)


_OVERCLAIM = _Pattern(TAX["overclaim"], re.I)
_NEGATION = _Pattern(TAX["negation"], re.I)
_CLAUSES = _Pattern(
        r"[\n。;；!?！？]|(?<!\d)(?<!\bcf)(?<!\bFig)(?<!\bFigs)(?<!\bvs)"
        r"(?<!\bal)(?<!\bDr)(?<!\be\.g)(?<!\bi\.e)\.(?!\d)(?=\s+(?:[A-Z0-9]|(?-i:[\u4e00-\u9fff]))|$)"
        r"|但是?|然而|不过|(?<!冷|忘|退)却|反而|(?<!从|因|进)而(?=\s*(?:iter_?\d+|Q\d+))|\b(?:but|however|yet|nevertheless)\b",
        re.I,
)


def clauses(s):
    return _CLAUSES.split(s)


def negated(s):
    return bool(_NEGATION.search(s))


def overclaim_scan(value):
    return [
        m.group()
        for s in prose(value)
        for c in clauses(s)
        for m in _OVERCLAIM.finditer(c)
        if not negated(c[: m.start()])
    ]


def estimate_tokens(s):
    return sum(
        max(1, math.ceil(len(x) / 4)) if x.isascii() else 1.25
        for x in re.findall(r"[a-zA-Z0-9]+|[^\s]|\n", s)
    )


execute = run

__all__ = [k for k in globals() if not k.startswith("_")]
if _core_package == "harness_core":
    __all__ += ["ErrorAccumulator", "AccumulatedValidationError"]
else:
    ErrorAccumulator = _defer("error_accumulator", "ErrorAccumulator")
    __all__.append("ErrorAccumulator")
