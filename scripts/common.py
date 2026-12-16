"""Shared file boundaries, evidence matching and portable readers."""

import sqlite3, html
from decimal import Decimal, getcontext
import argparse, base64, csv, datetime, hashlib, io, json, math, os, re, shlex
import shutil, stat, subprocess, sys, tempfile, unicodedata, zipfile, zlib
import xml.etree.ElementTree as ET
from collections import defaultdict, Counter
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


# Each CLI process handles one batch. Keep the resolved roots for subsequent
# reads and writes, including paths reconstructed from the inventory.
_batch_roots = set()


def absolute(p):
    raw = Path(p).absolute()
    require(not raw.is_symlink(), "symlink boundary " + str(raw))
    require(".." not in raw.parts, "unsafe parent")
    if _batch_roots:
        for parent in raw.parents:
            if parent in _batch_roots:
                require(not parent.is_symlink(), "symlink boundary " + str(parent))
                break
            if parent.is_symlink():
                # Resolve only the prefix preceding this link. An ancestor
                # outside the batch (e.g. the system temp alias) is allowed.
                base = parent.parent.resolve()
                require(
                    not any(base.is_relative_to(root) for root in _batch_roots),
                    "symlink boundary " + str(parent),
                )
    return raw.resolve()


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


def sha(p):
    h = hashlib.sha256()
    with readable(p).open("rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def load(p):
    return json.loads(readable(p).read_text("utf-8-sig"))


def lines(p):
    return [json.loads(l) for l in readable(p).read_text().splitlines() if l]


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


def write_lines(p, rows):
    write(p, "".join(dump(x) + "\n" for x in rows))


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


def trace(w, tool, inputs, outputs, **extra):
    p = w / "tool_trace.jsonl"
    inv = load(w / "coverage_inventory.json")
    history = lines(p) if p.exists() else []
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
    write_lines(p, history + [row])


class BatchParser(argparse.ArgumentParser):
    def parse_args(self, *args, **kwargs):
        opts = super().parse_args(*args, **kwargs)
        _batch_roots.clear()
        for name in ("work", "input", "output"):
            path = getattr(opts, name, None)
            if path:
                _batch_roots.add(absolute(path))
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


STUDY_SECTION = (
    r"Introduction|Background|Methods?|Materials?\s+and\s+Methods|Patients?\s+and\s+Methods|"
    r"Methods\s+and\s+Materials|Evaluation|Study\s+Design|Methodology|Experimental(?:\s+\w+)?|"
    r"Results(?:\s+and\s+Discussion)?|Discussion|引言|背景|材料与方法|研究方法|方法|结果|讨论"
)
BODY_HEADING = re.compile(
    r"[#\s\d.IVX-]*(?:Appendix|Supplementary|Supporting Information|Extended Data|Tables|Figures|"
    rf"{STUDY_SECTION}|Conclusions?|附录|补充材料)"
    r"(?:\s*(?:[A-Z]\d*|\d+|Materials?|Information|Methods|Tables|Figures))?"
    r"(?:\s*[:：–—-].*)?",
    re.I,
)


def leaves_references(title, line):
    if len(title) > 80 or re.search(
        r"[.。]$|https?://|doi|\b(?:19|20)\d{2}\b|10\.\d+/", title, re.I
    ):
        return False
    parts = re.split(r"[:：–—-]", title.lstrip("- "), maxsplit=1)
    if len(parts) == 1 or not parts[1].strip():
        return True
    head, subtitle = parts
    if re.search(
        r"\b(?:press|publisher\w*|springer|elsevier|wiley|proceedings|journal|vol|pp?|pages?|eds?|"
        r"et al|review)\b|^\s*in\b|\d+\s*[-–—]\s*\d+|出版社|综述|第.+页",
        subtitle,
        re.I,
    ):
        return False
    return bool(
        re.match(r"^(?:#|\d|[IVX]+\.|\\(?:sub)*section)", line)
        or re.search(
            r"\b(?:Appendix|Supplementary|Supporting Information|Extended Data)\b|附录|补充材料",
            head,
            re.I,
        )
    )


def normalize(s, join=False):
    s = (
        unicodedata.normalize("NFKC", s)
        .translate(str.maketrans("–—−‐‑“”’‘", '-----""' + "''"))
        .replace("\xad", "")
    )
    s = re.sub(r"(?<=\w)-[ \t]*\r?\n\s*(?=\w)", "\ue000", s)
    return " ".join(s.replace("\ue000", "" if join else "-").split()).casefold()


def quote_in_text(quote, text):
    if not as_str(quote) or not isinstance(text, str) or not re.sub(r"[.\s…]", "", quote):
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
        bits = [b.strip() for b in re.split(r"\.{3,}|…", normalize(quote, join)) if b.strip()]
        pos = 0
        body = normalize(text, join)
        for b in bits:
            pattern = (
                (r"(?<!\d)(?<!\d\.)" if b[0].isdigit() else "")
                + re.escape(b)
                + (r"(?!\d|\.\d)" if b[-1].isdigit() else "")
            )
            found = re.compile(pattern).search(body, pos)
            if not found:
                break
            pos = found.end()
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


def pdfstr(b):
    if not isinstance(b, bytes):
        return str(b or "")
    if b.startswith((b"\xfe\xff", b"\xff\xfe")):
        return b.decode("utf-16", "replace")
    try:
        return b.decode()
    except UnicodeError:
        return b.decode("cp1252", "replace")


LEX = re.compile(rb"%[^\r\n]*|<<|>>|<[a-fA-F0-9\s]*>|\[|\]|\(|/?[^\s<>\[\]()%/]+")
REF = re.compile(rb"(\d+)\s+\d+\s+R\b")


def pdf_tokens(data):
    i = 0
    while True:
        m = LEX.search(data, i)
        if not m:
            return
        t, i = m[0], m.end()
        if t.startswith(b"%"):
            continue
        if t == b"(":
            depth, buf = 1, bytearray()
            while i < len(data) and depth:
                c = data[i : i + 1]
                i += 1
                if c == b"\\":
                    octal = re.match(rb"[0-7]{1,3}", data[i : i + 3])
                    if octal:
                        buf.append(int(octal[0], 8) % 256)
                        i += len(octal[0])
                        continue
                    c = data[i : i + 1]
                    i += 1
                    if c in (b"\r", b"\n"):
                        i += int(c == b"\r" and data[i : i + 1] == b"\n")
                        continue
                    c = {
                        b"n": b"\n",
                        b"r": b"\r",
                        b"t": b"\t",
                        b"b": b"\b",
                        b"f": b"\f",
                    }.get(c, c)
                else:
                    depth += (c == b"(") - (c == b")")
                if depth:
                    buf.extend(c)
            yield bytes(buf)
        elif t.startswith(b"<") and t != b"<<":
            h = b"".join(t[1:-1].split())
            yield bytes.fromhex((h + b"0" * (len(h) % 2)).decode())
        elif re.fullmatch(rb"[+-]?(?:\d+\.?\d*|\.\d+)", t):
            ref = REF.match(data, m.start())
            if ref:
                yield (int(t),)
                i = ref.end()
            else:
                yield float(t) if b"." in t else int(t)
        else:
            yield t.decode("latin1")


def values(stream):
    for t in stream:
        if t in ("]", ">>"):
            return
        if t in ("[", "<<"):
            a = list(values(stream))
            yield a if t == "[" else dict(zip(a[::2], a[1::2]))
        else:
            yield t


def pdf_lines(stream, maps):
    x = y = ox = oy = leading = 0
    sx = sy = 1
    size, font, stack, spans = 12, "", [], []
    ctm = (1, 0, 0, 1, 0, 0)
    saved = []

    def point(x, y):
        a, b, c, d, e, f = ctm
        return a * x + c * y + e, b * x + d * y + f

    for op in values(pdf_tokens(stream)):
        if not isinstance(op, str) or op.startswith("/"):
            stack.append(op)
            continue
        args, stack = stack, []
        if op == "q":
            saved.append(ctm)
        elif op == "Q" and saved:
            ctm = saved.pop()
        elif op == "cm" and len(args) >= 6:
            a, b, c, d, e, f = args[-6:]
            A, B, C, D, _, _ = ctm
            ctm = (
                a * A + b * C,
                a * B + b * D,
                c * A + d * C,
                c * B + d * D,
                *point(e, f),
            )
        elif op == "BT":
            x = y = ox = oy = 0
            sx = sy = 1
        elif op == "Tf":
            font, size = args[-2:]
        elif op == "Tm":
            sx, sy = args[-6], args[-3]
            x, y = ox, oy = args[-2:]
        elif op in ("Td", "TD"):
            if op == "TD":
                leading = -args[-1]
            x = ox = ox + sx * args[-2]
            y = oy = oy + sy * args[-1]
        elif op == "TL":
            leading = args[-1]
        elif op in ("T*", "'", '"', "Tj", "TJ"):
            if op in ("T*", "'", '"'):
                x = ox
                y = oy = oy - sy * leading
            if op == "T*":
                continue
            cmap = maps.get(font, {})

            def decode(raw):
                if not cmap:
                    return pdfstr(raw)
                n = len(next(iter(cmap)))
                return "".join(cmap.get(raw[i : i + n], "�") for i in range(0, len(raw), n))

            s = "".join(
                decode(v) if isinstance(v, bytes) else (" " if v < -120 else "")
                for v in (args[-1] if op == "TJ" else [args[-1]])
            )
            width = sx * size * sum(1 if ord(c) > 255 else 0.5 for c in s)
            X, Y = point(x, y)
            if s.strip():
                spans.append((X, Y, s, abs(point(x + width, y)[0] - X), abs(sy * size * ctm[3])))
            x += width
    return spans


def ordered(spans, width):
    rows = sorted(spans, key=lambda s: (-round(s[1], 1), s[0]))
    # Fax OCR often emits one positioned word per Tj. Its nominal font
    # widths can extend past the gutter even when the words do not.
    if (
        len(rows) > 100
        and sum(len(s[2].split()) == 1 for s in rows) > 0.9 * len(rows)
        and sum(0.5 * width <= s[0] <= 0.52 * width for s in rows) > 12
        and sum(s[0] < 0.25 * width for s in rows) > 12
    ):
        lines = []
        for right_column in (False, True):
            line = []
            for span in sorted(rows, key=lambda x: -x[1]):
                if (span[0] >= width * 0.50) != right_column:
                    continue
                if line and line[0][1] - span[1] > 2:
                    lines.append(line)
                    line = []
                line.append(span)
            if line:
                lines.append(line)
        return [
            (
                line[0][0],
                line[0][1],
                " ".join(s[2].strip() for s in sorted(line, key=lambda x: x[0])),
                0,
                line[0][4],
            )
            for line in lines
        ], True
    left = [s for s in rows if s[0] < width * 0.45 and s[0] + s[3] <= width * 0.54]
    right = [s for s in rows if s[0] >= width * 0.48]
    if min(len(left), len(right)) >= 2 and max(
        min(s[1] for s in col) for col in (left, right)
    ) <= min(max(s[1] for s in col) for col in (left, right)):
        top = max(s[1] for s in right)
        return (
            [s for s in rows if s[1] > top]
            + [s for s in left if s[1] <= top]
            + [s for s in right]
            + [s for s in rows if s not in left + right and s[1] <= top]
        ), True
    return rows, False


def cmap_for(data):
    out = {}
    for kind, block in re.findall(rb"beginbf(char|range)(.*?)endbf\1", data, re.S):
        entries = values(pdf_tokens(block))
        for first in entries:
            last = first if kind == b"char" else next(entries)
            dest = next(entries)
            start = int.from_bytes(first, "big")
            count = min(65536, int.from_bytes(last, "big") - start + 1)
            for j in range(count):
                key = (start + j).to_bytes(len(first), "big")
                if isinstance(dest, list):
                    value = dest[j]
                else:
                    value = (int.from_bytes(dest, "big") + j).to_bytes(len(dest), "big")
                out[key] = value.decode("utf-16-be", "replace")
    return out


TEXT_MARKS = ("highlight", "underline", "strikeout", "squiggly")


def pdf_boxes(rect, quads):
    boxes = []
    for i in range(0, len(quads) - 7, 8):
        xx, yy = quads[i : i + 8 : 2], quads[i + 1 : i + 8 : 2]
        boxes.append([min(xx), min(yy), max(xx), max(yy)])
    return boxes or ([rect] if len(rect) == 4 else [])


PDF_OBJECT = re.compile(rb"(\d+)\s+(\d+)\s+obj\b(.*?)endobj", re.S)


def pdf_trailer(data):
    # Ignore trailer-like strings within objects, including page content streams.
    trailer = {}

    def read_gap(gap):
        for t in re.finditer(rb"\btrailer\s*(?=<<)", gap):
            trailer.update(as_dict(next(values(pdf_tokens(gap[t.end() :])), {})))

    end = 0
    for m in PDF_OBJECT.finditer(data):
        read_gap(data[end : m.start()])
        end = m.end()
        head = m[3].split(b"stream", 1)[0]
        if re.search(rb"/Type\s*/XRef\b", head):
            d = as_dict(next(values(pdf_tokens(head)), {}))
            if d.get("/Type") == "/XRef":
                trailer.update(d)
    read_gap(data[end:])
    return trailer


def parse_pdf(data, path, stdlib, trailer=None):
    if b"%PDF-" not in data[:1024] or b"%%EOF" not in data[-2048:]:
        raise ValueError("truncated_pdf")
    trailer = pdf_trailer(data) if trailer is None else trailer
    budget = 64000000
    objects, streams, issues = {}, {}, []

    def resolve(obj):
        return objects.get(obj[0]) if isinstance(obj, tuple) else obj

    def dictionary(ref):
        obj = resolve(ref)
        return obj if isinstance(obj, dict) else {}

    def numbers(ref):
        seq = resolve(ref)
        if not isinstance(seq, list):
            return []
        try:
            vals = [float(resolve(v)) for v in seq]
            return (
                [int(v) if v.is_integer() else v for v in vals]
                if all(map(math.isfinite, vals))
                else []
            )
        except (TypeError, ValueError, OverflowError):
            return []

    pending = {}
    for m in PDF_OBJECT.finditer(data):
        num = int(m[1])
        parts = re.split(rb"\bstream\r?\n|\bstream\r", m[3], 1)
        objects[num] = next(values(pdf_tokens(parts[0])), None)
        if len(parts) > 1:
            pending[num] = (int(m[2]), parts[1].rsplit(b"endstream", 1)[0])

    key = None
    if isinstance(trailer.get("/Encrypt"), (tuple, dict)):
        key = empty_key(dictionary(trailer["/Encrypt"]), resolve(trailer["/ID"])[0])
    for num, (gen, raw) in pending.items():
        obj = dictionary((num,))
        if key and obj.get("/Type") != "/XRef":
            size = resolve(obj.get("/Length"))
            if not isinstance(size, int) or size < 0:
                size = len(raw.rstrip(b"\r\n"))
            raw = decrypt_stream(key, num, gen, raw, size)
        filters = obj.get("/Filter", []) if isinstance(obj, dict) else []
        if isinstance(filters, str):
            filters = [filters]
        if isinstance(obj, dict) and obj.get("/Subtype") == "/Image":
            continue
        try:
            for filt in filters:
                if filt in ("/ASCII85Decode", "/A85"):
                    b85 = raw.strip()
                    if b85.endswith(b"~>") and not b85.startswith(b"<~"):
                        b85 = b"<~" + b85
                    raw = base64.a85decode(b85, adobe=True)
                elif filt in ("/ASCIIHexDecode", "/AHx"):
                    raw = bytes.fromhex(raw.strip().rstrip(b">").decode("ascii"))
                elif filt in ("/FlateDecode", "/Fl"):
                    raw = zlib.decompressobj().decompress(raw, budget + 1)
                    require(len(raw) <= budget, "PDF stream limit")
                else:
                    raise ValueError("unsupported PDF filter")
        except (ValueError, zlib.error):
            issues.append("stream_decode_error")
            continue
        budget -= len(raw)
        require(budget >= 0, "PDF stream limit")
        streams[num] = raw
        if isinstance(obj, dict) and obj.get("/Type") == "/ObjStm":
            try:
                first = int(obj["/First"])
                idx = list(map(int, raw[:first].split()))
                if not 0 < first < len(raw) or not idx or len(idx) % 2:
                    raise ValueError("invalid index")
                for k, off in zip(idx[::2], idx[1::2]):
                    if not 0 <= off < len(raw) - first:
                        raise ValueError("invalid offset")
                    objects[k] = next(values(pdf_tokens(raw[first + off :])))
            except (
                KeyError,
                ValueError,
                TypeError,
                OverflowError,
                StopIteration,
                RecursionError,
            ):
                issues.append("invalid_object_stream")
    meta, marks, pages, columns = {}, [], [], []
    for i in re.findall(rb"/Info\s+(\d+)\s+\d+\s+R", data):
        d = dictionary((int(i),))
        for field in [
            "Title",
            "Author",
            "Subject",
            "Keywords",
            "CreationDate",
            "DOI",
            "ModDate",
        ]:
            if d.get("/" + field):
                meta[field.lower()] = pdfstr(resolve(d["/" + field]))
    if key:
        meta.clear()
    tree, seen = [], set()

    def descend(node, inherited):
        d = resolve(node)
        if not isinstance(d, dict) or id(d) in seen:
            return
        seen.add(id(d))
        params = {
            **inherited,
            **{k: d[k] for k in ["/MediaBox", "/Resources", "/Rotate"] if k in d},
        }
        if d.get("/Type") == "/Page":
            tree.append({**params, **d})
        for child in resolve(d.get("/Kids")) or []:
            descend(child, params)

    for d in objects.values():
        if isinstance(d, dict) and d.get("/Type") == "/Catalog":
            descend(d.get("/Pages"), {})
    if not tree:
        tree = [d for d in objects.values() if isinstance(d, dict) and d.get("/Type") == "/Page"]
        issues.append("page_order_unverified")
    if not tree:
        raise ValueError("no_page_tree")
    has_content = False
    for p, d in enumerate(tree, 1):
        media = numbers(d.get("/MediaBox"))
        if len(media) != 4:
            media = [0, 0, 612, 792]
        contents = d.get("/Contents")
        refs = resolve(contents) if isinstance(resolve(contents), list) else [contents]
        spans, maps = [], {}
        resources = dictionary(d.get("/Resources"))
        for name, ref in dictionary(resources.get("/Font")).items():
            font = dictionary(ref)
            to = font.get("/ToUnicode")
            if isinstance(to, tuple):
                try:
                    maps[name] = cmap_for(streams[to[0]])
                except Exception:
                    issues.append("unsupported_cmap")
            elif font.get("/Subtype") == "/Type0":
                issues.append("missing_cmap")
        for ref in refs:
            if isinstance(ref, tuple):
                try:
                    has_content |= bool(streams[ref[0]].strip())
                    spans.extend(pdf_lines(streams[ref[0]], maps))
                except Exception:
                    issues.append("unsupported_page_stream")
        rows, two = ordered(spans, media[2] - media[0])
        if two:
            columns.append(p)
        pages.append("\n".join(s[2] for s in rows))
        for index, ref in enumerate(resolve(d.get("/Annots")) or []):
            a = resolve(ref)
            if not isinstance(a, dict):
                issues.append("missing_annotation_object")
                continue
            subtype = a.get("/Subtype", "/Other")[1:]
            rect = numbers(a.get("/Rect"))
            if len(rect) == 4:
                x0, y0, x1, y1 = rect
                rect = [min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)]
            marks.append(dict(page=p, rect=rect, kind=subtype))
    backend = "stdlib"
    return dict(
        text="\f".join(pages),
        annotations=marks,
        metadata=meta,
        issues=sorted(set(issues)),
        two_column_pages=columns,
        backend=backend,
        empty_pages=[i for i, s in enumerate(pages, 1) if not s.strip()],
    )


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


def clean(s):
    return any(c.isalnum() for c in s) and not (BAD_GLYPH.search(s) or UNSAFE_CONTROL.search(s))


def extract_pdf(path, stdlib_only=False):
    path = readable(path)
    raw = path.read_bytes()
    try:
        trailer = pdf_trailer(raw)
    except (ValueError, TypeError, RecursionError):
        # A malformed trailer must not allow an unchecked stdlib decode.
        trailer = None
    locked = isinstance((trailer or {}).get("/Encrypt"), (tuple, dict))
    images = len(re.findall(rb"/Subtype\s*/Image\b", raw))
    issues = []
    attempts = []
    text = ""
    engine = "none"
    base = {}
    best_fallback = None

    def consider(out, name):
        nonlocal text, engine, best_fallback
        if clean(out):
            text, engine = out, name
            return True
        readable, lost = BAD_GLYPH.subn("", out)
        count = sum(c.isalnum() for c in readable)
        if count >= MIN_READABLE and lost * 10 < count + lost:
            score = (count, -lost)
            if best_fallback is None or score > best_fallback[0]:
                best_fallback = score, name, UNSAFE_CONTROL.sub("", out)
        return False

    if b"%%EOF" not in raw[-2048:] or b"%PDF-" not in raw[:1024]:
        issues.append("truncated_pdf")
    else:
        # Prefer a clean deterministic extraction. Optional readers repair unsupported layouts.
        try:
            base = parse_pdf(raw, path, True, trailer)
            attempts.append("stdlib")
            if base["text"] and not {"missing_cmap", "unsupported_cmap"}.intersection(
                base["issues"]
            ):
                consider(base["text"], "stdlib")
        except Exception as exc:
            issues.append("stdlib:" + type(exc).__name__)
        incomplete = bool(
            {"missing_cmap", "unsupported_cmap", "unsupported_page_stream"}.intersection(
                base.get("issues", [])
            )
        )
        if (not text or incomplete) and not stdlib_only:
            # A clean prefix is a fallback, not proof of a complete decode.
            partial = (text, engine)
            text = ""
            for name, script in PDF_BACKENDS.items():
                cmd = ["pdftotext", "-enc", "UTF-8", str(path), "-"]
                if script:
                    cmd = [
                        sys.executable,
                        "-I",
                        "-B",
                        "-c",
                        "import sys\np=sys.argv[1]\n"
                        + script
                        + "\nsys.stdout.buffer.write('\\f'.join(pages).encode())",
                        str(path),
                    ]
                attempts.append(name)
                try:
                    out = subprocess.run(
                        cmd, capture_output=True, check=True, timeout=30
                    ).stdout.decode("utf8", errors="replace")
                    if incomplete and clean(out) and sum(c.isalnum() for c in out) < MIN_READABLE:
                        continue
                    if consider(out, name):
                        break
                except (subprocess.SubprocessError, OSError):
                    pass
            if (
                not text
                and partial[0]
                and (
                    not best_fallback
                    or best_fallback[0][0] <= sum(c.isalnum() for c in partial[0])
                )
            ):
                text, engine = partial
        issues.extend(base.get("issues", []))
    status = "ok"
    if not text and best_fallback:
        _, engine, text = best_fallback
        issues.append("partial_glyph_loss")
    elif not text and (locked or "truncated_pdf" in issues or not images):
        status = "corrupt_or_encrypted"
    elif images and sum(c.isalnum() for c in text) < min(MIN_READABLE, max(8, images * 3)):
        status = "unextractable_scan_layer"
    # Stream exporters terminate pages. Page-list backends only join them.
    if engine in ("pdftotext", "pdfminer"):
        text = text.rstrip("\r\n \t")
        n = text.count("\f") + 1
        real_blank = n in base.get("empty_pages", []) and n == base["text"].count("\f") + 1
        if not real_blank:
            text = text.removesuffix("\f")
    pages = (
        [(i, p.splitlines()) for i, p in enumerate(text.split("\f"), 1)] if status == "ok" else []
    )
    meta = base.get("metadata") or {}

    if status == "ok" and any(not any(s.strip() for s in ls) for _, ls in pages):
        issues.append("empty_pdf_page")
    return dict(
        pages=pages,
        metadata=meta,
        status=status,
        extractor=engine,
        issues=issues,
        encrypted=locked,
        attempts=attempts,
        two_column_pages=base.get("two_column_pages") or [],
        annotations=base.get("annotations") or [],
    )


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


def contract(case):
    v = case.get("output_contract")
    notes = ["text_spec: review original instructions"] if "text_spec" in as_dict(v) else []
    for _ in range(16):
        if isinstance(v, str):
            try:
                v = json.loads(v)
            except ValueError:
                break
        if not isinstance(v, dict) or not v:
            break
        inner = None
        for k in WRAPS:
            x = v.get(k)
            if isinstance(x, str) and x.lstrip().startswith("{"):
                try:
                    x = json.loads(x)
                except ValueError:
                    continue
            if isinstance(x, dict) and (set(x) & (KEYS | set(WRAPS)) or "summary" in x):
                inner = x.copy()
                for key in ("$defs", "definitions"):
                    if key in v:
                        inner[key] = {**as_dict(v[key]), **as_dict(x.get(key))}
                break
        if inner is not None:
            v = inner
            continue
        if set(v) == {"result_json"} and v["result_json"] == "result.json":
            break
        if (
            "properties" in v
            or "additionalProperties" in v
            or "$ref" in v
            or v.get("type") == "object"
            or "anyOf" in v
            or "allOf" in v
            or "oneOf" in v
        ):
            if isinstance(v.get("properties"), dict):
                v = {
                    **v,
                    "properties": {
                        k: {"type": t} if isinstance(t, str) and t in TYPES else t
                        for k, t in v["properties"].items()
                    },
                }
            return v, notes
        props = {k: {"type": t} for k, t in v.items() if isinstance(t, str) and t in TYPES}
        props.update(
            {
                k: t
                for k, t in v.items()
                if k not in KEYS and isinstance(t, dict) and set(t) & KEYS
            }
        )
        if props:
            return (
                dict(
                    type="object",
                    properties=props,
                    required=as_list(v.get("required")),
                    **{
                        k: v[k]
                        for k in ("$defs", "definitions", "additionalProperties")
                        if k in v
                    },
                ),
                notes,
            )
        break
    if v:
        notes.append("text_spec: review original instructions")
    return load(ROOT / "schemas/result_fallback.schema.json"), notes


def deref(s, root):
    seen = set()
    while "$ref" in s:
        ref = s["$ref"]
        require(ref.startswith("#/") and ref not in seen, "unsupported reference")
        seen.add(ref)
        item = root
        for k in ref[2:].split("/"):
            name = k.replace("~1", "/").replace("~0", "~")
            item = item[int(name)] if isinstance(item, list) else item[name]
        s = {**item, **{k: v for k, v in s.items() if k != "$ref"}}
    return s


def validate_against_contract(value, schema, notes=None, *, root=None):
    def validate(v, s, path):
        if isinstance(s, bool):
            return [] if s else [path + " prohibited"]
        s = deref(s, schema if root is None else root)
        if notes is not None:
            for k in sorted(set(s) - KEYS):
                if "annotation " + k not in notes:
                    notes.append("annotation " + k)
        if v is None and s.get("nullable"):
            return []
        errors = []
        for key in ("anyOf", "oneOf", "allOf"):
            if key in s:
                xs = [not validate(v, b, path) for b in s[key]]
                if not dict(anyOf=any(xs), oneOf=sum(xs) == 1, allOf=all(xs))[key]:
                    errors.append(path + " " + key)
        if "enum" in s and v not in s["enum"] or "const" in s and v != s["const"]:
            errors.append(path + " enum/const")
        ty = s.get("type")
        if ty and not any(
            t in TYPES
            and isinstance(v, TYPES[t])
            and not (isinstance(v, bool) and t in ("number", "integer"))
            for t in (ty if isinstance(ty, list) else [ty])
        ):
            return errors + [path + " type"]
        if isinstance(v, dict):
            props = as_dict(s.get("properties"))
            errors.extend(
                path + "." + k + " required" for k in as_list(s.get("required")) if k not in v
            )
            for k, x in v.items():
                child = props[k] if k in props else s.get("additionalProperties", True)
                if child is not True:
                    errors += validate(x, child, path + "." + k)
        elif isinstance(v, list) and "items" in s:
            for i, x in enumerate(v):
                errors += validate(x, s["items"], path + f"[{i}]")
        if isinstance(v, str) and s.get("pattern") and not re.search(s["pattern"], v):
            errors.append(path + " pattern")
        if isinstance(v, (str, list, int, float)):
            n = len(v) if isinstance(v, (str, list)) else v
            low, high = (
                ("minLength", "maxLength")
                if isinstance(v, str)
                else (("minItems", "maxItems") if isinstance(v, list) else ("minimum", "maximum"))
            )
            if (s.get(low) is not None and n < s[low]) or (
                s.get(high) is not None and n > s[high]
            ):
                errors.append(path + " bounds")
        return errors

    return validate(value, schema, "$")


def schema_choices(spec, root):
    """Yield groups of simultaneous constraints at a single instance location."""
    node = as_dict(deref(spec, root))
    groups = [[node]]
    for sub in node.get("allOf", []):
        groups = [a + b for a in groups for b in schema_choices(sub, root)]
    for key in ("anyOf", "oneOf"):
        if key in node:
            groups = [
                a + b for a in groups for sub in node[key] for b in schema_choices(sub, root)
            ]
    return groups


def prune_closed(value, subschema, root_schema=None):
    if root_schema is None:
        root_schema = subschema
    """Project a copy. A closed object restricts keys only at its own level."""
    if not isinstance(value, (dict, list)):
        return value

    def child(v, specs):
        specs = [s for s in specs if isinstance(s, dict) and s]
        if not specs:
            return v
        spec = specs[0] if len(specs) == 1 else {"allOf": specs}
        return prune_closed(v, spec, root_schema)

    def project_group(group):
        if isinstance(value, list):
            items = [s.get("items") for s in group]
            return [child(x, items) for x in value]
        result = {}
        for key, x in value.items():
            specs = [
                s.get("properties", {}).get(key, s.get("additionalProperties", True))
                for s in group
            ]
            if any(
                s.get("additionalProperties") is False and key not in s.get("properties", {})
                for s in group
            ):
                continue
            result[key] = child(x, specs)
        return result

    def retained(x):
        if isinstance(x, dict):
            return len(x) + sum(map(retained, x.values()))
        if isinstance(x, list):
            return sum(map(retained, x))
        return 0

    groups = schema_choices(subschema, root_schema)
    if len(groups) <= 1:
        return project_group(groups[0]) if groups else value

    # Check the whole union (including oneOf exclusivity) before preferring
    # the projection that retains the most fields.
    def rank(candidate):
        errors = validate_against_contract(candidate, subschema, root=root_schema)
        return -len(errors), retained(candidate)

    return max(map(project_group, groups), key=rank)


def property_specs(schema, name):
    for group in schema_choices(schema, schema):
        if any(
            s.get("additionalProperties") is False and name not in s.get("properties", {})
            for s in group
        ):
            continue
        yield {"allOf": [s["properties"][name] for s in group if name in s.get("properties", {})]}


def status_of(schema, success):
    specs = list(property_specs(schema, "status"))
    if not specs:
        return None
    words = (
        (
            "complete",
            "completed",
            "ok",
            "success",
            "succeeded",
            "done",
            "完成",
            "已完成",
        )
        if success
        else (
            "partial",
            "incomplete",
            "partial_success",
            "in_progress",
            "degraded",
            "needs_review",
            "warning",
            "failed",
            "部分完成",
            "未完成",
        )
    )
    for spec in specs:
        for group in schema_choices(spec, schema):
            for s in group:
                for x in [*as_list(s.get("enum")), s.get("const")]:
                    if str(x).lower() in words and not validate_against_contract(
                        x, spec, root=schema
                    ):
                        return x
    return words[0]


def with_status(obj, schema, success):
    result = dict(obj)
    state = status_of(schema, success)
    if state is not None:
        result["status"] = state
    return result


def downgrade(obj, schema, errors):
    result = with_status(obj, schema, False)
    for k in ("uncertainty", "change_records"):
        if isinstance(result.get(k), list):
            result[k] = result[k] + ["blocking_issues " + str(e)[:250] for e in errors[:20]]
    return prune_closed(result, schema, schema)


@contextmanager
def office(path):
    with zipfile.ZipFile(path) as archive:
        for entry in archive.infolist():
            require(entry.file_size <= 500 * entry.compress_size, "office compression ratio")
        yield archive


def xlsx(path):
    def xml(k):
        return ET.fromstring(z.read(k))

    def content(x):
        return "".join(t.text or "" for t in x.iterfind(".//{*}t"))

    with office(path) as z:
        shared = (
            [content(x) for x in xml("xl/sharedStrings.xml")]
            if "xl/sharedStrings.xml" in z.namelist()
            else []
        )
        dates = set()
        if "xl/styles.xml" in z.namelist():
            styles = xml("xl/styles.xml")
            custom = {
                x.get("numFmtId"): re.sub(r'\[[^]]*\]|"[^"]*"|\\.', "", x.get("formatCode") or "")
                for x in styles.findall(".//{*}numFmt")
            }
            for i, x in enumerate(styles.findall("{*}cellXfs/{*}xf")):
                f = x.get("numFmtId") or "0"
                if int(f) in [*range(14, 23), 45, 46, 47] or re.search(
                    "[ymdhs]", custom.get(f) or "", re.I
                ):
                    dates.add(i)
        for k in sorted(z.namelist()):
            if not re.match(r"xl/worksheets/[^/]+\.xml$", k):
                continue
            rows = []
            for r in xml(k).iterfind(".//{*}row"):
                row = []
                for c in r.findall("{*}c"):
                    col = 0
                    for a in re.findall("[A-Z]", c.get("r") or ""):
                        col = 26 * col + ord(a) - 64
                    row += [""] * (min(16384, col) - 1 - len(row))
                    v = c.findtext("{*}v") or ""
                    t = c.get("t") or "n"
                    if t == "inlineStr":
                        v = content(c)
                    elif t == "s" and v:
                        v = shared[int(v)]
                    elif (
                        t == "n"
                        and v
                        and not re.fullmatch(r"[12]\d{3}", v)
                        and int(c.get("s") or 0) in dates
                    ):
                        v = (
                            (datetime.datetime(1899, 12, 30) + datetime.timedelta(days=float(v)))
                            .isoformat()
                            .removesuffix("T00:00:00")
                        )
                    row.append(v)
                rows.append(row)
            yield Path(k).stem, rows


ABSTRACT_LABEL = re.compile(
    r"^(Methods?|Results?|Background|Conclusion|目的|方法|结果)[:：]", re.I
)
MISSING = {"", "NA", "N/A", "NaN", "ND", "NULL"}


class TraceLogger:
    def __init__(self, w):
        self.work = w

    def log(self, *args, **kw):
        trace(self.work, *args, **kw)


def bib_entries(text, issues):
    macros = {}
    pat = re.compile(r"(?im)(?:^[ \t]*|(?<=[})])[ \t]*)@([\w-]+)\s*([({])")
    markers = list(pat.finditer(text))
    for n, m in enumerate(markers):
        kind = m[1].lower()
        if kind in ("preamble", "comment"):
            continue
        t = text[m.end() : markers[n + 1].start() if n + 1 < len(markers) else len(text)].strip()
        close = "}" if m[2] == "{" else ")"
        try:
            rec = {"type": kind}
            if kind != "string":
                rec["bibkey"], t = t.split(",", 1)
            while True:
                t = t.lstrip(" \t\r\n,")
                if t.startswith(close):
                    break
                key = re.match(r"([A-Za-z0-9_.:/-]+)\s*=\s*", t)
                field = key[1].lower()
                t = t[key.end() :]
                parts = []
                while True:
                    t = t.lstrip()
                    if t[0] in '{"':
                        end = "}" if t[0] == "{" else '"'
                        depth = 0
                        j = 1
                        while j < len(t):
                            c = t[j]
                            if c == "\\":
                                j += 2
                                continue
                            if depth == 0 and c == end:
                                break
                            depth += (c == "{") - (c == "}")
                            j += 1
                        require(j < len(t), "unterminated")
                        parts.append(t[1:j])
                        t = t[j + 1 :]
                    else:
                        bare = re.match(r"[^,\s#})]+", t)[0]
                        parts.append(macros.get(bare.lower(), bare))
                        t = t[len(bare) :]
                    t = t.lstrip()
                    if not t.startswith("#"):
                        break
                    t = t[1:]
                rec[field] = "".join(parts)
            if kind == "string":
                macros.update({k: v for k, v in rec.items() if k != "type"})
                continue
            if "file" in rec:
                rec["file_paths"] = [
                    s.strip().strip(":").removesuffix(":PDF") for s in rec["file"].split(";")
                ]
            yield rec
        except (ValueError, TypeError, IndexError, AttributeError):
            issues.append("bib_entry_malformed")
            yield {"_corrupt": t}


def ris_entries(text):
    rec = {}
    last = ""
    for line in text.splitlines() + ["ER  -"]:
        m = re.match(r"^([A-Z0-9]{2})\s*-\s*(.*)", line)
        if not m:
            if last:
                rec[last][-1] += "\n" + line
            continue
        if m[1] in ("TY", "ER") and rec:
            yield rec
            rec = {}
            last = ""
        if m[1] != "ER":
            last = m[1]
            rec.setdefault(last, []).append(m[2])


def sqltables(p):
    url = readable(p).as_uri() + "?mode=ro"
    try:
        db = sqlite3.connect(url + "&immutable=1", uri=True)
    except sqlite3.Error:
        db = sqlite3.connect(url, uri=True)
    try:
        for (name,) in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ):
            q = '"' + name.replace('"', '""') + '"'
            yield (
                name,
                [[c[1] for c in db.execute("PRAGMA table_info(" + q + ")")]]
                + [
                    ["" if v is None else str(v) for v in r]
                    for r in db.execute("SELECT * FROM " + q)
                ],
            )
    finally:
        db.close()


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


def strip_private_raw_fields(obj):
    if isinstance(obj, dict):
        return {
            k: strip_private_raw_fields(v)
            for k, v in obj.items()
            if k.casefold().replace("-", "_") not in PRIVATE_RAW_KEYS
        }
    if isinstance(obj, list):
        return [strip_private_raw_fields(x) for x in obj]
    return obj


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


# END PORTABLE
DOCS = set(".pdf .txt .tex .docx .md .html .htm .xml".split())
from html.parser import HTMLParser


def chunks(a, pages, ext):
    rows = list(line_chunks(a, pages, ext))
    yield from rows
    if ext in DOCS:
        yield from same_page_chunks(rows)


def line_chunks(a, pages, ext):
    refs = abstract = False
    sec = "Title"
    for page, ls in pages:
        n = 0
        while n < len(ls):
            start = n + 1
            line = ls[n].strip()
            title = re.sub(r"^\\(?:sub)*section\*?\{(.*)\}$", r"\1", line.strip("# "))
            code = line.startswith(("```", "~~~"))
            n += 1
            if ext in (".json", ".yaml", ".yml"):
                n = len(ls)
            elif not line:
                continue
            elif code:
                while n < len(ls):
                    n += 1
                    if ls[n - 1].strip().startswith(line[:3]):
                        break
            elif line.count("|") >= 2 or (
                n < len(ls) and "|" in line and re.fullmatch(r"[ |:-]+", ls[n])
            ):
                while n < len(ls) and "|" in ls[n]:
                    n += 1
            else:
                if re.fullmatch(
                    r"[\d. ]*(references|bibliography|works cited|参考文献)[:：]?",
                    title,
                    re.I,
                ):
                    refs = True
                    sec = "References"
                elif BODY_HEADING.fullmatch(title) and not (
                    abstract and ABSTRACT_LABEL.match(title)
                ):
                    if not refs or (
                        re.search(
                            r"Appendix|Supplement|Tables|Figures|Extended Data|附录|补充材料",
                            title,
                            re.I,
                        )
                        and leaves_references(title, line)
                    ):
                        refs = abstract = False
                        sec = title
                elif not refs and re.fullmatch(
                    "Abstract|摘要|Statistics|Ethics|Data Availability|Materials and Methods",
                    title,
                    re.I,
                ):
                    sec = title
                    abstract = title.lower() in ("abstract", "摘要")
                elif not refs and line.startswith("#"):
                    sec = title
            short = re.sub(r"[^\w.-]", "_", sec)[:28]
            yield dict(
                asset_id=a,
                page=page,
                section=sec,
                start=start,
                end=n,
                code=code,
                in_references=refs,
                anchor=f"[{a}:{short}:p{page}:l{start}-l{n}]",
                text="\n".join(ls[start - 1 : n]),
            )


def same_page_chunks(rows):
    """Keep original line numbers, including soft wraps, for review and replay."""
    window = []
    for row in rows:
        line = row["text"].strip()
        if (
            row["in_references"]
            or row["code"]
            or row["start"] != row["end"]
            or line.startswith(("#", "\\section", "\\subsection"))
            or line == row["section"]
            or "|" in line
        ):
            window.clear()
            continue
        if window:
            prev = window[-1]
            if (
                prev["page"] != row["page"]
                or prev["section"] != row["section"]
                or prev["end"] + 1 != row["start"]
            ):
                window.clear()
        window.append(row)
        window = window[-3:]
        for size in range(2, len(window) + 1):
            first = window[-size]
            yield dict(
                first,
                same_page=True,
                end=row["end"],
                last_line=row["anchor"],
                anchor=first["anchor"].rsplit("-l", 1)[0] + f"-l{row['end']}]",
                text="\n".join(r["text"] for r in window[-size:]),
            )


def cross_page_chunks(rows):
    for x, y in zip(rows, rows[1:]):
        if x.get("same_page") or y.get("same_page"):
            continue
        if y["page"] == x["page"] + 1 and not any(
            z["in_references"] or z["code"] for z in [x, y]
        ):
            yield dict(
                x,
                text=x["text"] + "\n" + y["text"],
                cross_page=True,
                anchor=x["anchor"].split(":l")[0]
                + f"-p{y['page']}:cross_page:l{x['start']}-l{y['end']}]",
            )


def md_tables(rows):
    for x in rows:
        t = x["text"].splitlines()
        if (
            not (x["code"] or x["in_references"] or x.get("cross_page"))
            and len(t) > 1
            and "|" in t[0]
            and re.fullmatch("[| :\t-]+", t[1])
        ):
            yield [[v.strip() for v in l.strip("| ").split("|")] for l in t[:1] + t[2:]]


class HTML(HTMLParser):
    def __init__(self):
        super().__init__()
        self.buf = []
        self.hidden = False

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden = True
        if tag in ("p", "h1", "h2", "h3", "li", "br", "div", "tr"):
            self.buf.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.hidden = False

    def handle_data(self, data):
        if not self.hidden:
            self.buf.append(data)


scalar = txt
bibtex = bib_entries
prune_for_schema = prune_closed


def latex(s):
    return (
        re.sub(r"""\\['"\x60^~=.](?:\{)?([A-Za-z])\}?""", r"\1", s)
        .replace("{", "")
        .replace("}", "")
    )


def date_value(v):
    if isinstance(v, dict):
        parts = as_list(v.get("date-parts"))
        if parts:
            return "-".join(str(n).zfill(2) for n in as_list(parts[0]))
        v = v.get("date-time") or v.get("date")
    return scalar(v).replace("/", "-").rstrip("-")


def record(raw):
    d = {k.lower().replace("-", "_"): v for k, v in raw.items()}

    def get(*keys):
        return next(
            (d[k] for k in keys if d.get(k) is not None and d[k] != "" and d[k] != []),
            "",
        )

    def val(*keys):
        return scalar(get(*keys))

    authors = get("authors", "author", "au", "a1", "authorstring", "authorships") or as_dict(
        d.get("authorlist")
    ).get("author")
    names = []
    for a in many(authors):
        if isinstance(a, dict):
            a = as_dict(a.get("author")) or a
            name = (
                a.get("display_name")
                or a.get("fullName")
                or a.get("name")
                or ", ".join(
                    filter(
                        None,
                        [
                            a.get("family") or a.get("lastName"),
                            a.get("given") or a.get("firstName"),
                        ],
                    )
                )
            )
            if name:
                names.append(str(name))
        else:
            names.extend(
                re.split(r"\s+and\s+|;\s*|,\s*(?=[^,]+ [A-Z]{1,3}(?:,|$))", latex(scalar(a)))
            )
    title = latex(val("title", "ti", "t1", "display_name", "标题", "题名"))
    abstract = val("abstract", "abstracttext", "ab", "n2", "摘要")
    for key, src in [("title", title), ("abstract", abstract)]:
        if "\n" in src:
            cleaned = "\n".join(
                c["text"]
                for c in chunks("x", [(1, src.splitlines())], "")
                if not c["in_references"]
            )
            if key == "title":
                title = cleaned
            else:
                abstract = cleaned
    ids = as_dict(d.get("ids"))
    return dict(
        title=title,
        authors=names,
        abstract=abstract,
        doi=val("doi", "do", "doi_norm") or scalar(ids.get("doi")),
        arxiv_id=val("arxiv", "arxiv_id", "eprint", "arxiv_base_id"),
        pmid=val("pmid")
        or scalar(ids.get("pmid"))
        or (val("id") if val("source") == "MED" else ""),
        pmcid=val("pmcid") or scalar(ids.get("pmcid")),
        journal=val("container_title", "journal", "journaltitle", "jo", "jf", "t2", "期刊"),
        published_date=date_value(
            get(
                "published_date",
                "firstpublicationdate",
                "published_online",
                "published_print",
                "published",
                "issued",
                "publication_date",
                "da",
                "y1",
                "date",
                "py",
                "出版日期",
            )
        ),
        indexed_date=date_value(
            get(
                "indexed_date",
                "firstindexdate",
                "indexed",
                "imported_at",
                "import_date",
                "date_added",
                "local_import_time",
                "indexed_at",
                "入库日期",
            )
        ),
        year=val("year", "pubyear", "py", "publication_year"),
        type=val("type", "ty", "version_state"),
        version=val("version", "m1", "arxiv_version"),
        keywords=many(get("keywords", "kw", "keywordlist")),
        citation_count=get(
            "citedbycount", "cited_by_count", "is_referenced_by_count", "citation_count"
        ),
        raw=raw,
    )


def inventory(w):
    inv = load(w / "coverage_inventory.json")
    require(w == Path(inv["work"]), "wrong work")
    roots = [absolute(inv[k]) for k in ("input", "work", "output")]
    separate(*roots)
    _batch_roots.update(roots)
    return inv


def check_schema(v, name):
    errors = validate_against_contract(v, load(ROOT / f"schemas/{name}.schema.json"))
    require(not errors, str(errors[:10]))


def evidence(w):
    return {x["anchor"]: x for x in lines(w / "corpus_chunks.jsonl")}


def prove(row, ev, assets=None):
    a = row.get("evidence_anchor") or row.get("anchor")
    q = row.get("evidence_quote") or row.get("quote")
    block = ev.get(a) or {}
    require(
        block
        and not block.get("in_references")
        and (assets is None or block["asset_id"] in assets)
        and isinstance(q, str)
        and q.strip()
        and quote_in_text(q, block["text"]),
        f"unverified quote {a}",
    )


def prose(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if k not in TAX["skip"]:
                yield from prose(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from prose(v)


def clauses(s):
    return re.split(
        r"[\n。;；!?！？]|(?<!\d)(?<!\bcf)(?<!\bFig)(?<!\bFigs)(?<!\bvs)"
        r"(?<!\bal)(?<!\bDr)(?<!\be\.g)(?<!\bi\.e)\.(?!\d)(?=\s+[A-Z0-9\u4e00-\u9fff]|$)"
        r"|但是?|然而|不过|(?<!冷|忘|退)却|反而|(?<!从|因|进)而(?=\s*(?:iter_?\d+|Q\d+))|\b(?:but|however|yet|nevertheless)\b",
        s,
        flags=re.I,
    )


def negated(s):
    return bool(re.search(TAX["negation"], s, re.I))


def overclaim_scan(value):
    return [
        m.group()
        for s in prose(value)
        for c in clauses(s)
        for m in re.finditer(TAX["overclaim"], c, re.I)
        if not negated(c[: m.start()])
    ]


def parse_xml(text):
    require(not re.search(r"<!ENTITY", text, re.I), "unsafe xml")
    root = ET.fromstring(text)
    for e in root.iter():
        e.tag = e.tag.split("}")[-1]
    return root


def content(e):
    return "" if e is None else "".join(e.itertext()).strip()


def parse_europepmc_xml(root):
    for n in root.iter("result"):
        yield {e.tag: content(e) for e in n}


def parse_publisher_xml(root):
    refs = []
    for parent in root.iter():
        for child in list(parent):
            if child.tag.lower() in ("ref-list", "referencelist"):
                refs.append(content(child))
                parent.remove(child)
    meta = {e.get("pub-id-type", "id"): content(e) for e in root.iter("article-id")}
    for node in root.findall(".//ArticleIdList/ArticleId"):
        key = node.get("IdType", "").lower()
        if key in ("pubmed", "pmc", "doi"):
            meta[{"pubmed": "pmid", "pmc": "pmcid"}.get(key, key)] = content(node)
    pmid = content(root.find(".//PMID"))
    if pmid:
        meta["pmid"] = pmid
    meta.update(
        title=content(root.find(".//article-title")) or content(root.find(".//ArticleTitle")),
        authors=[
            content(e)
            for e in root.findall(".//contrib//surname") + root.findall(".//Author/LastName")
        ],
        abstract=content(root.find(".//abstract")) or content(root.find(".//Abstract")),
        year=content(root.find(".//pub-date/year")) or content(root.find(".//PubDate/Year")),
    )
    body = "\n".join(
        content(e)
        for e in root.iter()
        if e.tag in ("article-title", "title", "p", "ArticleTitle", "AbstractText")
    )
    return meta, (body or content(root)) + ("\nReferences\n" + "\n".join(refs) if refs else "")


def parse_html_doc(text):
    class Doc(HTML):
        def handle_starttag(self, tag, attrs):
            super().handle_starttag(tag, attrs)
            a = dict(attrs)
            k = (a.get("name") or "").lower()
            if k.startswith("citation_"):
                meta[k[9:]].append(a.get("content") or "")
            if tag.startswith("h") and tag[1:].isdigit():
                self.buf.append("\n")

        def handle_endtag(self, tag):
            super().handle_endtag(tag)
            if tag in ("p", "div", "li", "br") or tag.startswith("h"):
                self.buf.append("\n")

    meta = defaultdict(list)
    doc = Doc()
    doc.feed(text)
    return dict(meta), "".join(doc.buf)


def estimate_tokens(s):
    return sum(
        max(1, math.ceil(len(x) / 4)) if x.isascii() else 1.25
        for x in re.findall(r"[a-zA-Z0-9]+|[^\s]|\n", s)
    )


execute = run
