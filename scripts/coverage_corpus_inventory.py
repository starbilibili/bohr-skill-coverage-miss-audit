"""Read local evidence without converting hits or document bibliographies into a known set."""

from common import *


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


def pdfstr(b):
    if not isinstance(b, bytes):
        return str(b or "")
    if b.startswith((b"\xfe\xff", b"\xff\xfe")):
        return b.decode("utf-16", "replace")
    try:
        return b.decode()
    except UnicodeError:
        return b.decode("cp1252", "replace")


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
            ref = PDF_REF.match(data, m.start())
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


def pdf_boxes(rect, quads):
    boxes = []
    for i in range(0, len(quads) - 7, 8):
        xx, yy = quads[i : i + 8 : 2], quads[i + 1 : i + 8 : 2]
        boxes.append([min(xx), min(yy), max(xx), max(yy)])
    return boxes or ([rect] if len(rect) == 4 else [])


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


@contextmanager
def office(path):
    import zipfile
    with zipfile.ZipFile(path) as archive:
        for entry in archive.infolist():
            require(entry.file_size <= 500 * entry.compress_size, "office compression ratio")
        yield archive


def xlsx(path):
    import xml.etree.ElementTree as ET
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


def bib_entries(text, issues):
    macros = {}
    pat = re.compile(r"(?im)(?:^[ \t]*|(?<=[})])[ \t]*)@([\w-]+)\s*([({])")
    spaces = re.compile(r"\s*")
    sep = re.compile(r"[\s,]*")
    assignment = re.compile(r"([A-Za-z0-9_.:/-]+)\s*=\s*")
    token = re.compile(r"[^,\s#})]+")
    markers = iter(pat.finditer(text))
    m = next(markers, None)
    while m:
        start, kind, close = m.end(), m[1].lower(), "}" if m[2] == "{" else ")"
        m = next(markers, None)
        stop = m.start() if m else len(text)
        if kind in ("preamble", "comment"):
            continue
        pos = spaces.match(text, start, stop).end()
        try:
            rec = {"type": kind}
            if kind != "string":
                comma = text.index(",", pos, stop)
                rec["bibkey"] = text[pos:comma]
                pos = comma + 1
            while True:
                pos = sep.match(text, pos, stop).end()
                if pos < stop and text[pos] == close:
                    break
                key = assignment.match(text, pos, stop)
                field = key[1].lower()
                pos = key.end()
                parts = []
                while True:
                    pos = spaces.match(text, pos, stop).end()
                    require(pos < stop, "missing field")
                    if text[pos] in '{"':
                        end = "}" if text[pos] == "{" else '"'
                        depth = 0
                        j = pos + 1
                        while j < stop:
                            c = text[j]
                            if c == "\\":
                                j += 2
                                continue
                            if depth == 0 and c == end:
                                break
                            depth += (c == "{") - (c == "}")
                            j += 1
                        require(j < stop, "unterminated")
                        parts.append(text[pos + 1:j])
                        pos = j + 1
                    else:
                        bare = token.match(text, pos, stop)[0]
                        parts.append(macros.get(bare.lower(), bare))
                        pos += len(bare)
                    pos = spaces.match(text, pos, stop).end()
                    if pos >= stop or text[pos] != "#":
                        break
                    pos += 1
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
            yield {"_corrupt": text[start:stop].strip()}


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
    import sqlite3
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
        related_dois=related_dois(get("relation")),
        is_erratum=is_correction(val("type", "ty", "version_state"), title),
        version=val("version", "m1", "arxiv_version"),
        keywords=many(get("keywords", "kw", "keywordlist")),
        citation_count=get(
            "citedbycount", "cited_by_count", "is_referenced_by_count", "citation_count"
        ),
        raw=raw,
    )


def parse_xml(text):
    import xml.etree.ElementTree as ET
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
    from html.parser import HTMLParser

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


PDF_REF = REF
REF = r"reference_set|gold_refs?|known_relevant|known_works?|benchmark_refs?|expert_list|review_refs?|known_set|gold_standard|seed_refs?|seed_papers?|seed_records?|curated_refs?|included_studies|参考集|已知集"
REF_NAME_HINT = re.compile(
    r"included|curated|known|benchmark|guideline|seed|consensus|gold|eligible|review_list|纳入|已知|清单|参考",
    re.I,
)
SEARCH_NAME_HINT = re.compile(
    r"scopus|pubmed|medline|crossref|openalex|europepmc|epmc|wos|web_of_science|embase|cochrane|hits?|results?|search|batch|iter_?\d+",
    re.I,
)
REF_DOC_HEADING = re.compile(
    r"(?:included\s+(?:studies|articles|papers)|selected\s+studies|known\s+(?:relevant|works|literature|studies)|benchmark\s+(?:references?|studies)|gold\s+standard|curated\s+(?:studies|works|references)|eligible\s+(?:studies|articles)|consensus\s+(?:studies|references)|key\s+studies|landmark\s+studies|reference\s+(?:set|list)|纳入研究|纳入文献|入选文献|已知相关文献|已知文献|参考清单|参考集|综述文献|指南文献|专家清单)",
    re.I,
)
_DOI_LABELED_RX = re.compile(r"(?:doi\s*[:：]\s*|https?://(?:dx\.)?doi\.org/)(10\.\d{4,9}/[^\s<>\"\x27\]);,]+)", re.I)
_DOI_BODY_RX = re.compile(r"10\.\d{4,9}/[^\s<>\"\x27\]);,]+", re.I)
_PMID_BODY_RX = re.compile(r"\bPMID\s*[:：]?\s*([1-9]\d{4,})\b", re.I)
_PMCID_BODY_RX = re.compile(r"\b(PMC\d{4,})\b", re.I)
_ARXIV_BODY_RX = re.compile(r"\barXiv\s*[:：]?\s*((?:\d{4}\.\d{4,5}|[a-z.-]+/\d{7})(?:v\d+)?)\b", re.I)
_OPENALEX_BODY_RX = re.compile(r"(?:https?://openalex\.org/|\bOpenAlex\s*[:：]?\s*)(W\d{5,})\b", re.I)


def _extract_body_metadata(lines_in_body, meta):
    if not lines_in_body:
        return meta
    body_text = "\n".join(lines_in_body)
    meta["body"] = body_text
    if not meta.get("doi"):
        m = _DOI_LABELED_RX.search(body_text)
        if not m:
            head_tail = "\n".join(lines_in_body[:15] + lines_in_body[-15:])
            m = _DOI_BODY_RX.search(head_tail) or _DOI_BODY_RX.search(body_text)
            if m:
                meta["doi"] = m.group(0).rstrip(".,;")
        else:
            meta["doi"] = m.group(1).rstrip(".,;")
    if not meta.get("pmid"):
        pm = _PMID_BODY_RX.search(body_text)
        if pm:
            meta["pmid"] = pm.group(1)
    if not meta.get("pmcid"):
        pmc = _PMCID_BODY_RX.search(body_text)
        if pmc:
            meta["pmcid"] = pmc.group(1).upper()
    if not meta.get("arxiv_id"):
        ax = _ARXIV_BODY_RX.search(body_text)
        if ax:
            meta["arxiv_id"] = ax.group(1)
    if not meta.get("openalex_id"):
        oa = _OPENALEX_BODY_RX.search(body_text)
        if oa:
            meta["openalex_id"] = oa.group(1).upper()
    if not meta.get("title"):
        for ln in lines_in_body[:12]:
            s = ln.strip().lstrip("#").strip()
            if len(s) >= 8 and not re.match(r"^(?:abstract|introduction|methods|title|doi|https?://|pmid|arxiv|openalex)\b", s, re.I):
                meta["title"] = s[:240]
                break
    return meta


def _parse_doc_reference_entries(rows, allow_references_section=False):
    def _scan_rows(use_ref_sec_only):
        entries = []
        in_ref_section = not use_ref_sec_only
        raw_lines = []
        for b in rows:
            if b.get("same_page") or b.get("cross_page"):
                continue
            if use_ref_sec_only and b.get("in_references"):
                continue
            sec = str(b.get("section") or "")
            txt_b = str(b.get("text") or "").strip()
            if not txt_b or "|" in txt_b:
                continue
            if use_ref_sec_only:
                if REF_DOC_HEADING.search(sec):
                    in_ref_section = True
                elif txt_b.startswith("#"):
                    in_ref_section = bool(REF_DOC_HEADING.search(txt_b))
                    continue
                if not in_ref_section:
                    continue
            else:
                if not (b.get("in_references") or REF_DOC_HEADING.search(sec) or REF_DOC_HEADING.search(txt_b)):
                    continue
                if txt_b.startswith("#") or re.fullmatch(r"[\d. ]*(?:references|bibliography|works cited|参考文献)[:：]?", txt_b.strip("# "), re.I):
                    continue
            for ln in txt_b.splitlines():
                s = ln.strip()
                if s:
                    raw_lines.append(s)

        merged = []
        for s in raw_lines:
            if merged and re.match(r"^(?:doi\s*[:：]|https?://|pmid\s*[:：]|pmcid\s*[:：]|arxiv\s*[:：]|openalex\s*[:：])", s, re.I):
                merged[-1] = merged[-1] + " " + s
            else:
                merged.append(s)

        for raw_s in merged:
            s = re.sub(r"^(?:[-*]\s+|\[\d+\]\s+|\d+[.)]\s+)", "", raw_s).strip()
            if len(s) < 10:
                continue
            doi_m = _DOI_LABELED_RX.search(s) or _DOI_BODY_RX.search(s)
            pmid_m = _PMID_BODY_RX.search(s)
            pmc_m = _PMCID_BODY_RX.search(s)
            arx_m = _ARXIV_BODY_RX.search(s)
            oa_m = _OPENALEX_BODY_RX.search(s)
            yr_m = re.search(r"\b((?:19|20)\d{2})\b", s)
            if doi_m or pmid_m or pmc_m or arx_m or oa_m:
                title_clean = re.sub(r"(?:doi|https?://\S+|pmid|pmcid|arxiv|openalex).*$", "", s, flags=re.I).strip(" .;-:|")
                rec = {"title": title_clean or s[:140]}
                if doi_m:
                    rec["doi"] = (doi_m.group(1) if doi_m.lastindex else doi_m.group(0)).rstrip(".,;")
                if pmid_m:
                    rec["pmid"] = pmid_m.group(1)
                if pmc_m:
                    rec["pmcid"] = pmc_m.group(1).upper()
                if arx_m:
                    rec["arxiv_id"] = arx_m.group(1)
                if oa_m:
                    rec["openalex_id"] = oa_m.group(1).upper()
                if yr_m:
                    rec["year"] = int(yr_m.group(1))
                entries.append(rec)
        return entries

    out = _scan_rows(use_ref_sec_only=True)
    if not out and allow_references_section:
        out = _scan_rows(use_ref_sec_only=False)
    return out
REFROLE = "reference_set_source"
HIT = "search_result_batch"
DOC = "retained_reference_graph_or_doc"
STATE = "incremental_import_state"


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
    scope_info = resolve_input_scope(i, a.case, a.task)
    c = scope_info["case_path"]
    task = scope_info["task_path"]
    require(
        (c.is_relative_to(i) or c.parent == i.parent)
        and (task.is_relative_to(i) or task.parent == i.parent),
        "controls outside input",
    )
    case = json.loads(decode(readable(c).read_bytes())[0])
    require("case_id" in case, "missing case_id")
    mkdir(w)
    mkdir(o)
    keep_controls = []
    ext_controls = {}
    if c.is_relative_to(i):
        case_rel = c.relative_to(i).as_posix()
        keep_controls.append(case_rel)
    else:
        case_rel = "_controls/" + c.name
        ext_controls[case_rel] = "../" + c.name
    if task.is_relative_to(i):
        keep_controls.append(task.relative_to(i).as_posix())
    elif task.is_file():
        ext_controls["_controls/" + task.name] = "../" + task.name
    scan_scope = {
        "materials_rel": scope_info["materials_rel"],
        "declared_rels": scope_info["declared_rels"],
        "keep_controls": keep_controls,
        "ext_controls": ext_controls,
        "isolate_controls": True,
    }
    manifest = scan(i, a.exclude, scope=scan_scope)
    inv = dict(
        input=str(i),
        work=str(w),
        output=str(o),
        case_id=case["case_id"],
        case_path=case_rel,
        materials_rel=scope_info["materials_rel"],
        scan_scope=scan_scope,
        exclude=a.exclude,
        assets=[],
        references=[],
        hits=[],
        faults=[],
        iterations=[],
        graph=[],
        tables=[],
        workflow_items=workflows(case),
        issues=list(scope_info["warnings"]),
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
    task_txt_hint = ""
    if task.is_file():
        try:
            task_txt_hint = decode(readable(task).read_bytes())[0]
        except Exception:
            task_txt_hint = ""
    hinted_ref_names = set()
    for ln_h in (task_txt_hint + "\n" + txt(case.get("research_question"))).splitlines():
        if re.search(r"known|reference|included|benchmark|curated|review|guideline|seed|gold|已知|参考|纳入|综述|指南|清单", ln_h, re.I):
            for fn_m in re.findall(r"([A-Za-z0-9_.-]+\.(?:pdf|md|txt|csv|tsv|json|bib|ris|docx|html|xlsx))", ln_h, re.I):
                hinted_ref_names.add(fn_m.lower())

    mat_rel_prefix = (scope_info["materials_rel"] + "/") if scope_info["materials_rel"] != "." else ""
    for n, (rel, m) in enumerate(manifest.items(), 1):
        p = (i / ext_controls[rel]).resolve() if rel in ext_controls else (i / rel)
        ext = p.suffix.lower()
        name = p.stem.lower()
        rel_low = rel.lower()
        aid = f"S{n:03}"
        spec = (
            declared.get(rel)
            or (declared.get(rel[len(mat_rel_prefix):]) if mat_rel_prefix and rel.startswith(mat_rel_prefix) else None)
            or declared.get(p.name)
            or {}
        )
        is_hinted_ref = (p.name.lower() in hinted_ref_names) or (bool(REF_NAME_HINT.search(name)) and not SEARCH_NAME_HINT.search(rel_low))
        in_search_dir = bool(re.search(r"(?:^|/)(?:iter_?\d+|round_?\d+|batch_?\d+|search[_-]?results?|hits?)(?:/|$)", rel_low))
        is_proto_doc = bool(re.search(r"protocol|strategy|plan|readme|notes|guide|summary|report|task", name, re.I))
        is_search_doc = (in_search_dir or (bool(SEARCH_NAME_HINT.search(name)) and (ext == ".pdf" or bool(re.search(r"hits?|results?|export|response|records", name, re.I))))) and not is_hinted_ref and not is_proto_doc and "graph" not in name and "policy" not in name
        role = (
            "control_meta"
            if p in (c, task)
            else REFROLE
            if re.search(REF, name)
            else HIT
            if ext in DOCS and is_search_doc
            else DOC
            if ext in DOCS
            else STATE
            if re.search("incremental|import_state", name)
            or ("fault" in name and ext not in (".csv", ".tsv", ".xlsx"))
            else DOC
            if "graph" in name
            else REFROLE
            if is_hinted_ref and ext not in DOCS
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
        it = iteration(rel_low)
        if not it.startswith("iter_"):
            if re.search(r"\b(?:baseline|initial|primary)\b|初检|基线", rel_low, re.I):
                it = "iter_0"
            elif re.search(r"\b(?:supplement(?:ary)?|rescue|update|follow[-_]?up)\b|补检", rel_low, re.I):
                it = "iter_1"
        db_alias = next(
            (
                canon
                for pat, canon in (
                    (r"\bwos\b|web[_\s-]*of[_\s-]*science", "wos"),
                    (r"pubmed|medline", "pubmed"),
                    (r"europe\s*pmc|epmc", "europepmc"),
                    (r"crossref", "crossref"),
                    (r"openalex", "openalex"),
                    (r"scopus", "scopus_bib" if ext == ".bib" else "scopus"),
                    (r"embase", "embase"),
                    (r"cochrane", "cochrane"),
                )
                if re.search(pat, rel_low, re.I)
            ),
            None,
        )
        db = next(
            (x for x in RULES["source_priority_order"] if x in rel_low),
            db_alias
            or {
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
            if not data:
                return
            cols = {str(k).lower().strip() for k in data[0]}
            bib_cols = set(
                "title article_title paper_title doi pmid pmcid arxiv_id eprint openalex_id display_name ti 标题 题名".split()
            )
            if not (cols & bib_cols):
                return
            if not spec.get("role") and kind != REFROLE:
                ref_cols = {
                    "canonical_ref_id", "ref_id", "seed_id", "known_relevant",
                    "inclusion_reason", "is_seed", "benchmark_status", "included_study_id",
                    "study_id", "benchmark_id", "gold_id", "curated_id", "included",
                    "known_work", "review_inclusion", "guideline_ref",
                }
                search_cols = {"query_id", "iteration_id", "search_raw_id", "hit_rank", "boolean_expression"}
                if kind == HIT and (cols & ref_cols) and not (cols & search_cols):
                    kind = REFROLE
                    asset.update(role=REFROLE, source_role=REFROLE)
                elif kind == HIT and (is_hinted_ref or REF_NAME_HINT.search(str(label))) and not (cols & search_cols) and not SEARCH_NAME_HINT.search(rel_low):
                    kind = REFROLE
                    asset.update(role=REFROLE, source_role=REFROLE)
                elif kind == HIT and ({"source_role", "role"} & cols):
                    vals = [str(r.get("source_role") or r.get("role") or "") for r in data[:5]]
                    if vals and all(re.search(REF + "|^reference$", v, re.I) for v in vals if v):
                        kind = REFROLE
                        asset.update(role=REFROLE, source_role=REFROLE)
            if kind != DOC:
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
                or (str(v["round"]) if v.get("round") is not None else "")
                or (str(v["iteration"]) if v.get("iteration") is not None else "")
                or v.get("search_round")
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
                pdf_chunks = list(line_chunks(aid, pages, ext))
                lines_in_body = [b["text"] for b in pdf_chunks if not b["in_references"]]
                all_pdf_lines = [b["text"] for b in pdf_chunks]
                body_joined = "\n".join(lines_in_body)
                all_joined = "\n".join(all_pdf_lines)
                id_count_all = (
                    len(_DOI_BODY_RX.findall(all_joined))
                    + len(_PMID_BODY_RX.findall(all_joined))
                    + len(_ARXIV_BODY_RX.findall(all_joined))
                    + len(_OPENALEX_BODY_RX.findall(all_joined))
                )
                if not spec.get("role") and role == DOC:
                    if (REF_DOC_HEADING.search(all_joined) or is_hinted_ref) and id_count_all >= 2:
                        role = REFROLE
                        asset.update(role=REFROLE, source_role=REFROLE)
                if role in (HIT, REFROLE):
                    meta = {k.lower().lstrip("/"): v for k, v in pdf["metadata"].items() if v}
                    _extract_body_metadata(all_pdf_lines if role == REFROLE else lines_in_body, meta)
                    doc_entries = _parse_doc_reference_entries(pdf_chunks, allow_references_section=(role == REFROLE)) if role == REFROLE else []
                    if doc_entries:
                        for ent in doc_entries:
                            emit(ent, role, base)
                    else:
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
                    if not spec.get("role"):
                        has_search_marker = isinstance(v, dict) and any(
                            k in v for k in ("message", "resultList", "search_results", "hits")
                        ) or (isinstance(v, dict) and "meta" in v and "results" in v)
                        if isinstance(v, dict) and any(re.fullmatch(REF, k, re.I) for k in v) and not has_search_marker:
                            role = REFROLE
                            asset.update(role=REFROLE, source_role=REFROLE)
                        elif isinstance(v, list) and v and all(isinstance(x, dict) for x in v):
                            if not any(x.get("query_id") or x.get("iteration_id") for x in v) and any(
                                re.search(REF + "|^reference$", str(x.get("source_role") or x.get("role") or ""), re.I)
                                or x.get("is_seed") or x.get("known_relevant") or x.get("inclusion_reason") or x.get("canonical_ref_id")
                                for x in v
                            ):
                                role = REFROLE
                                asset.update(role=REFROLE, source_role=REFROLE)
                        elif isinstance(v, dict) and not has_search_marker and role == HIT:
                            vals = [x for val in v.values() if isinstance(val, list) for x in val[:5] if isinstance(x, dict)]
                            if vals and not any(x.get("query_id") or x.get("iteration_id") for x in vals) and any(
                                re.search(REF + "|^reference$", str(x.get("source_role") or x.get("role") or ""), re.I)
                                or x.get("is_seed") or x.get("known_relevant") or x.get("inclusion_reason") or x.get("canonical_ref_id")
                                for x in vals
                            ):
                                role = REFROLE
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
                    if not spec.get("role") and role == HIT and rows and not re.search(r"scopus|pubmed|crossref|openalex|europepmc|wos|embase|hits?|results?|search|batch|iter_?\d+", name):
                        if not any(isinstance(v, dict) and (v.get("query_id") or v.get("iteration_id")) for v in rows) and any(
                            isinstance(v, dict) and (
                                re.search(REF + "|^reference$", str(v.get("source_role") or v.get("role") or v.get("keywords") or ""), re.I)
                                or v.get("is_seed") or v.get("inclusion_reason")
                            )
                            for v in rows
                        ):
                            role = REFROLE
                            asset.update(role=REFROLE, source_role=REFROLE)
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
                tbl_list = list(md_tables(rows))
                if not spec.get("role") and role == DOC and ext in (".md", ".txt", ".html", ".htm", ".docx"):
                    all_doc_txt = "\n".join(b["text"] for b in rows if not b.get("same_page"))
                    if all_doc_txt and (REF_DOC_HEADING.search(all_doc_txt) or is_hinted_ref):
                        has_bib_tbl = any(
                            data and set(str(k).lower() for k in data[0]) & {"title", "doi", "pmid", "arxiv_id", "openalex_id"}
                            and not (set(str(k).lower() for k in data[0]) & {"query_id", "boolean_expression"})
                            for data in tbl_list
                        )
                        id_cnt = (
                            len(_DOI_BODY_RX.findall(all_doc_txt))
                            + len(_PMID_BODY_RX.findall(all_doc_txt))
                            + len(_ARXIV_BODY_RX.findall(all_doc_txt))
                            + len(_OPENALEX_BODY_RX.findall(all_doc_txt))
                        )
                        if has_bib_tbl or id_cnt >= 2:
                            role = REFROLE
                            asset.update(role=REFROLE, source_role=REFROLE)
                for data in tbl_list:
                    table("markdown", data, role, base)
                if role in (HIT, REFROLE) and ext in (".md", ".txt", ".docx") and not tbl_list:
                    doc_entries = _parse_doc_reference_entries(rows, allow_references_section=(role == REFROLE)) if role == REFROLE else []
                    if doc_entries:
                        for ent in doc_entries:
                            emit(ent, role, base)
                    elif not any(x["asset_id"] == aid for x in inv["references"] + inv["hits"]):
                        body_lines = [b["text"] for b in rows if (role == REFROLE or not b["in_references"]) and not b.get("same_page")]
                        if body_lines:
                            meta = _extract_body_metadata(body_lines, {})
                            if meta.get("title") or meta.get("doi") or meta.get("pmid") or meta.get("arxiv_id") or meta.get("openalex_id"):
                                emit(meta, role, base)
            blocks.extend(rows)
            blocks.extend(cross_page_chunks(rows))
        except Exception as e:
            problem("corrupt_or_unparseable:" + type(e).__name__)
            if role in (HIT, REFROLE):
                emit({}, role, base, True)
    write(w / "snapshot_manifest.json", manifest)
    cp = chunks_path(w, write_mode=True)
    write_lines(cp, blocks)
    write(w / "tables_index.json", inv["tables"])
    inv["chunks_sha256"] = sha(cp)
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
    trace(w, "coverage_inventory", manifest, inv, roots=inv)
    schema, _ = contract(case)
    write(
        o / "result.json",
        early_partial_result(
            case["case_id"],
            schema,
            inv["assets"],
            inv["issues"] + ["coverage pending"],
        ),
    )
    print(dump(summary))


def main():
    p = parser("input", "case", "output", "task")
    p.add_argument("--exclude", action="extend", nargs="+", default=[])
    build(p.parse_args())


if __name__ == "__main__":
    run(main)
