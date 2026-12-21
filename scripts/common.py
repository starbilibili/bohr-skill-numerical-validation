"""Local parsers and shared I/O. All positions refer to the input, never a renamed copy."""

import base64
import copy
import csv
import hashlib
import io
import json
import math
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
import zlib
from html.parser import HTMLParser
from pathlib import Path

from harness_core.common_schema import (
    build_schema_placeholder,
    prune_closed,
    status_of,
    with_status,
)
from harness_core.common_schema import (
    validate_against_contract as _core_validate,
)
from harness_core.common_schema import downgrade as downgrade_closed
from harness_core.bounded_io import (
    compile_final_reply_brief,
    estimate_tokens,
    md_bullets,
    md_table,
    truncate_text_bounded,
)
from harness_core.bounded_io import paginate_items as paginate_page
from harness_core.error_accumulator import AccumulatedValidationError, ErrorAccumulator

VERSION = "1.0"
ROOT = Path(__file__).resolve().parents[1]


def digest(data):
    return hashlib.sha256(data).hexdigest()


def hashfile(path):
    h = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1048576), b""):
            h.update(chunk)
    return h.hexdigest()


def uid(*values):
    return digest(json.dumps(values, ensure_ascii=False, sort_keys=True).encode())[:20]


def dump(obj):
    return json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False) + "\n"


def load(path):
    return json.loads(Path(path).read_text("utf-8-sig"))


def write(path, obj):
    path = Path(path)
    if isinstance(obj, bytes):
        mkdir(path.parent)
        with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as f:
            f.write(obj)
        try:
            os.chmod(f.name, 0o644)
        except OSError:
            pass
        os.replace(f.name, path)
        return
    mkdir(path.parent)
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, suffix=".tmp", delete=False
    ) as f:
        f.write(obj if isinstance(obj, str) else dump(obj))
    try:
        os.chmod(f.name, 0o644)
    except OSError:
        pass
    os.replace(f.name, path)


def yaml(text):
    """Indentation maps/sequences, scalar values and JSON flow syntax. No evaluation."""
    try:
        return json.loads(text)
    except ValueError:
        pass
    rows = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or s in ("---", "..."):
            continue
        n = len(line) - len(line.lstrip())
        if s.startswith("- ") and re.match(r'[^{}"\[\]]+:(?: |$)', s[2:]):
            rows.append((n, "-"))
            n, s = n + 2, s[2:]
        rows.append((n, s))

    def scalar(s):
        try:
            return json.loads(s)
        except ValueError:
            if s.startswith("[") and s.endswith("]"):
                return [scalar(a.strip()) for a in s[1:-1].split(",") if a.strip()]
            return s.strip("'")

    def sequence(i):
        return rows[i][1] == "-" or rows[i][1].startswith("- ")

    def block(i, depth, indentless=False):
        seq = sequence(i)
        out = [] if seq else {}
        while i < len(rows) and rows[i][0] == depth:
            if indentless and not sequence(i):
                break
            s = rows[i][1]
            i += 1
            if seq:
                if not s.startswith("-"):
                    raise ValueError("mixed YAML block")
                value = s[1:].strip()
            else:
                match = re.match(r"""("[^"]*"|'[^']*'|[^:]+)(:)(.*)""", s)
                key, sep, value = match.groups() if match else ("", "", "")
                if not sep:
                    raise ValueError("unsupported YAML")
                key, value = key.strip(" \"'"), value.strip()
            if not value and not seq and i < len(rows) and rows[i][0] == depth and sequence(i):
                value, i = block(i, depth, True)
            elif not value and i < len(rows) and rows[i][0] > depth:
                value, i = block(i, rows[i][0])
            else:
                value = scalar(value)
            if seq:
                out.append(value)
            else:
                out[key] = value
        return out, i

    if not rows:
        return {}
    result, end = block(0, rows[0][0])
    if end != len(rows):
        raise ValueError("YAML indentation")
    return result


def identifiers(text, meta):
    front = re.split(
        r"(?im)(?:^|\f)\s*(?:\d+\.?\s*)?(?:[# ]*(?:references\b|参考文献|bibliography\b|works cited))",
        text,
    )[0]
    for field, pattern in [
        ("github", r"https?://github\.com/[^\s)<>]+"),
        ("doi", r"\b(10\.\d{4,9}/[-._;()/:A-Z0-9]+)"),
        ("arxiv", r"\barxiv\s*:?\s*(\d{4}\.\d{4,5}(?:v\d+)?|[a-z.-]+/\d{7}(?:v\d+)?)"),
    ]:
        hit = re.search(pattern, front, re.I)
        if hit and not meta.get(field):
            meta[field] = hit[0] if field == "github" else hit[1].rstrip(".,;)")


def local(tag):
    return tag.split("}")[-1]


def xmlmeta(root):
    meta = {}
    for el in root.iter():
        key = local(el.tag).lower()
        key = {
            "creator": "author",
            "creators": "author",
            "date": "date",
            "creationdate": "created",
            "publicationyear": "year",
            "identifier": "identifier",
            "subject": "subject",
        }.get(key, key)
        if key in (
            "title",
            "author",
            "year",
            "doi",
            "created",
            "date",
            "subject",
            "identifier",
            "keywords",
            "publisher",
        ):
            value = " ".join(" ".join(el.itertext()).split())
            if value:
                meta.setdefault(key, value)
    identifiers(meta.get("identifier", ""), meta)
    return meta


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
                    c = {b"n": b"\n", b"r": b"\r", b"t": b"\t", b"b": b"\b", b"f": b"\f"}.get(c, c)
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
            ctm = (a * A + b * C, a * B + b * D, c * A + d * C, c * B + d * D, *point(e, f))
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
    left = [s for s in rows if s[0] < width * 0.45 and s[0] + s[3] <= width * 0.54]
    right = [s for s in rows if s[0] >= width * 0.48]
    if min(len(left), len(right)) >= 2 and max(min(s[1] for s in col) for col in (left, right)) <= min(
        max(s[1] for s in col) for col in (left, right)
    ):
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
    return boxes or (
        [[min(rect[0], rect[2]), min(rect[1], rect[3]), max(rect[0], rect[2]), max(rect[1], rect[3])]]
        if len(rect) == 4
        else []
    )


def parse_pdf(data, path, stdlib):
    if b"%PDF-" not in data[:1024] or b"%%EOF" not in data[-2048:]:
        raise ValueError("truncated_pdf")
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
                [int(v) if v.is_integer() else v for v in vals] if all(map(math.isfinite, vals)) else []
            )
        except (TypeError, ValueError, OverflowError):
            return []

    for m in re.finditer(rb"(?s)(\d+)\s+\d+\s+obj\b(.*?)endobj", data):
        num = int(m[1])
        parts = re.split(rb"\bstream\r?\n|\bstream\r", m[2], 1)
        obj = next(values(pdf_tokens(parts[0])), None)
        objects[num] = obj
        if len(parts) > 1:
            raw = parts[1].rsplit(b"endstream", 1)[0]
            filters = obj.get("/Filter", []) if isinstance(obj, dict) else []
            if isinstance(filters, str):
                filters = [filters]
            if isinstance(obj, dict) and obj.get("/Subtype") == "/Image":
                continue
            try:
                for filt in filters:
                    if filt in ("/ASCII85Decode", "/A85"):
                        raw = base64.a85decode(raw.strip(), adobe=True)
                    elif filt in ("/ASCIIHexDecode", "/AHx"):
                        raw = bytes.fromhex(raw.strip().rstrip(b">").decode("ascii"))
                    elif filt in ("/FlateDecode", "/Fl"):
                        raw = zlib.decompress(raw)
                    else:
                        raise ValueError("unsupported PDF filter")
            except (ValueError, zlib.error):
                issues.append("stream_decode_error")
                continue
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
                except (KeyError, ValueError, TypeError, OverflowError, StopIteration, RecursionError):
                    issues.append("invalid_object_stream")
    meta, rectangles, pages, columns = {}, [], [], []
    xmp = {}
    for k, d in objects.items():
        if not isinstance(d, dict):
            continue
        if d.get("/Type") == "/Metadata" and k in streams:
            try:
                xmp.update(xmlmeta(ET.fromstring(streams[k])))
            except ET.ParseError:
                issues.append("invalid_xmp")
    for i in re.findall(rb"/Info\s+(\d+)\s+\d+\s+R", data):
        d = dictionary((int(i),))
        for key in ["Title", "Author", "Subject", "Keywords", "CreationDate", "DOI", "ModDate"]:
            if d.get("/" + key):
                meta[key.lower()] = pdfstr(resolve(d["/" + key]))
    if xmp:
        meta["xmp"] = xmp
        for k, v in xmp.items():
            meta.setdefault(k, v)
    identifiers(str(meta), meta)
    tree, seen = [], set()

    def descend(node, inherited):
        d = resolve(node)
        if not isinstance(d, dict) or id(d) in seen:
            return
        seen.add(id(d))
        params = {**inherited, **{k: d[k] for k in ["/MediaBox", "/Resources", "/Rotate"] if k in d}}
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
        for ref in resolve(d.get("/Annots")) or []:
            annotation = dictionary(ref)
            boxes = pdf_boxes(numbers(annotation.get("/Rect")), numbers(annotation.get("/QuadPoints")))
            if boxes:
                rectangles.append(dict(page=p, boxes=boxes))
    backend = "stdlib"
    identifiers("\n".join(pages[:2]), meta)
    return dict(
        text="\f".join(pages),
        annotations=rectangles,
        metadata=meta,
        issues=sorted(set(issues)),
        two_column_pages=columns,
        backend=backend,
        empty_pages=[i for i, s in enumerate(pages, 1) if not s.strip()],
    )


def docx(data):
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        root = ET.fromstring(z.read("word/document.xml"))
        lines = [
            "".join(t.text or "" for t in p.iter() if local(t.tag) == "t")
            for p in root.iter()
            if local(p.tag) == "p"
        ]
        return dict(text="\n".join(lines), metadata={}, annotations=[])


def bib_entries(text):
    for m in re.finditer(r"(?im)@\s*(\w+)\s*[{(]\s*([^,\s]+)\s*,", text):
        if m[1].lower() in ("comment", "preamble", "string"):
            continue
        pos = m.end()
        row = dict(entrytype=m[1], citekey=m[2])
        while True:
            key = re.match(r"\s*,?\s*([\w:-]+)\s*=\s*", text[pos:])
            if not key:
                break
            pos += key.end()
            if pos >= len(text):
                break
            start = pos
            if text[pos] in '{"':
                opener = text[pos]
                pos += 1
                depth = 1
                while depth and pos < len(text):
                    c = text[pos]
                    if c == "\\":
                        pos += 1
                    elif opener == '"':
                        depth -= c == '"'
                    else:
                        depth += (c == "{") - (c == "}")
                    pos += 1
                if depth:
                    raise ValueError("unclosed_bib_field")
                value = text[start + 1 : pos - 1]
            else:
                while pos < len(text) and text[pos] not in ",})\n":
                    pos += 1
                value = text[start:pos].strip()
            row[key[1].lower()] = value
        yield row


def prose_lines(text):
    fence = ""
    for line in text.splitlines():
        if fence:
            if line.strip().startswith(fence) and not line.strip().rstrip(fence[0]):
                fence = ""
            yield ""
            continue
        start = re.match(r"^\s*(`{3,}|~{3,})", line)
        if start:
            fence = start[1]
        yield "" if fence else line


def ris_records(text):
    key_map = {
        "TI": "title",
        "T1": "title",
        "AU": "authors",
        "A1": "authors",
        "PY": "year",
        "Y1": "year",
        "JO": "venue",
        "JF": "venue",
        "T2": "venue",
        "DO": "doi",
        "L1": "file",
        "ID": "alias",
    }
    record = {}
    for line in text.splitlines():
        match = re.match(r"([A-Z0-9]{2})\s+-\s*(.*)", line)
        if not match:
            continue
        tag, value = match.groups()
        if tag in ("TY", "ER"):
            if record:
                yield str(record.get("alias", "")), record
            record = {}
        elif tag in key_map:
            key = key_map[tag]
            if key == "authors":
                record.setdefault(key, []).append(value)
            else:
                record.setdefault(key, value)
    if record:
        yield str(record.get("alias", "")), record


def tagged_records(text, ext):
    if ext == ".enw":
        pattern = r"^%(\S)\s+(.+)"
        mapping = {
            "T": "title",
            "A": "authors",
            "D": "year",
            "J": "venue",
            "R": "doi",
            "K": "keywords",
            ">": "file",
            "F": "alias",
        }
    else:
        pattern = r"^([A-Z0-9]{2,4})\s*-\s*(.+)"
        mapping = {
            "PMID": "alias",
            "TI": "title",
            "AU": "authors",
            "FAU": "full_authors",
            "DP": "year",
            "JT": "venue",
            "AID": "doi",
            "LID": "doi",
            "OT": "keywords",
        }
    record = {}
    for line in [*text.splitlines(), ""]:
        match = re.match(pattern, line)
        if not line.strip() or match and match[1] in ("0", "PMID"):
            if record:
                if "full_authors" in record:
                    record["authors"] = record.pop("full_authors")
                yield str(record.get("alias", "")), record
                record = {}
        if match and match[1] in mapping:
            name, value = mapping[match[1]], match[2]
            if name in ("authors", "full_authors", "keywords"):
                record.setdefault(name, []).append(value)
            elif name != "doi" or re.search(r"10\.\d{4,9}/", value):
                record.setdefault(name, value)


def normalize(s, join=False):
    s = unicodedata.normalize("NFKC", s).replace("\u00ad", "")
    s = re.sub("[‐‑‒–—―−]", "-", s)
    s = s.translate(str.maketrans("‘’“”", "''\"\""))
    if join:
        s = re.sub(r"(?<=\w)-[ \t]*\n\s*(?=\w)", "", s)
    return re.sub(r"\s+", " ", re.sub(r"-\s*\n\s*", "-", s)).strip()


BODY_HEADING = re.compile(
    r"[#\s\d.IVX-]*(?:Appendix|Supplementary|Supporting Information|Extended Data|Tables|Figures|"
    r"Introduction|Methods|Results|Discussion|Conclusions?|附录|补充材料|引言|方法|结果|讨论)"
    r"(?:\s*(?:[A-Z]\d*|\d+|Materials?|Information|Methods|Tables|Figures))?"
    r"(?:\s*[:：–—-].*)?",
    re.I,
)


TYPES = {
    "array": list,
    "object": dict,
    "string": str,
    "integer": int,
    "number": (float, int),
    "boolean": bool,
    "null": type(None),
}
ANNOTATIONS = {
    "type",
    "description",
    "title",
    "nullable",
    "required",
    "properties",
    "additionalProperties",
    "items",
    "enum",
    "const",
    "default",
    "examples",
    "$schema",
    "$id",
    "minItems",
    "minLength",
    "minimum",
    "maximum",
}
WRAPS = (
    "output_contract",
    "result.json",
    "schema",
    "json_schema",
    "result_schema",
    "output_schema",
    "contract",
    "result",
    "output",
    "response_format",
    "structure",
    "result_json",
    "response_schema",
    "result_json_schema",
)


sha256_bytes = digest
atomic_write_text = atomic_write_json = write
normalize_text = normalize


def obj(v):
    return v if isinstance(v, dict) else {}


def arr(v):
    return v if isinstance(v, list) else []


def string(v):
    return v.strip() if isinstance(v, str) else ""


def unique(values):
    return list(dict.fromkeys(values))


def signature(value):
    return digest(json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode())


def lines(rows):
    return "".join(json.dumps(x, ensure_ascii=False, default=str) + "\n" for x in rows)


def readlines(path):
    return [json.loads(x) for x in Path(path).read_text("utf8").splitlines() if x.strip()]


def csv_text(rows, keys):
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\n")
    w.writerow(keys)
    for row in rows:
        w.writerow(
            [
                json.dumps(row[k], ensure_ascii=False)
                if isinstance(row.get(k), (list, dict))
                else row.get(k)
                for k in keys
            ]
        )
    return out.getvalue()


def decode_text(data):
    candidates = ["utf-8-sig"]
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        candidates.append("utf-16")
    for enc in candidates + ["gb18030", "cp1252"]:
        try:
            text = data.decode(enc)
        except UnicodeError:
            continue
        notes = [] if enc == "utf-8-sig" else ["decoded_as:" + enc]
        if "\0" in text:
            notes.append("nul_bytes")
        return text, enc, notes
    return data.decode("cp1252", "replace"), "cp1252", ["undecodable_bytes"]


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


BAD_GLYPH = re.compile(r"\ufffd|\(cid:\d+\)")
UNSAFE_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def clean(s):
    # Backends use form feeds as page boundaries.
    return any(c.isalnum() for c in s) and not (
        BAD_GLYPH.search(s) or UNSAFE_CONTROL.search(s.replace("\f", ""))
    )


def extract_pdf(path, stdlib_only=False):
    path = Path(path).resolve()
    raw = path.read_bytes()
    effective_stdlib = bool(stdlib_only) or os.environ.get("S8_STDLIB_ONLY") == "1"
    locked = bool(re.search(rb"/Encrypt\s+(?:\d+\s+\d+\s+R\b|<<)", raw))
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
        if not locked:
            readable, lost = BAD_GLYPH.subn("", out)
            count = sum(c.isalnum() for c in readable)
            if count >= 20 and lost * 10 < count + lost:
                score = (count, -lost)
                if best_fallback is None or score > best_fallback[0]:
                    best_fallback = score, name, out
        return False

    if b"%%EOF" not in raw[-2048:] or b"%PDF-" not in raw[:1024]:
        issues.append("truncated_pdf")
    else:
        if not effective_stdlib:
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
                    out = subprocess.run(cmd, capture_output=True, check=True, timeout=30).stdout.decode(
                        "utf8", errors="replace"
                    )
                    if consider(out, name):
                        break
                except (subprocess.SubprocessError, OSError):
                    pass
        try:
            base = parse_pdf(raw, path, True)
            issues.extend(base["issues"])
            if not text:
                attempts.append("stdlib")
                if not (locked and b"/Filter /Standard" in raw):
                    consider(base["text"], "stdlib")
        except Exception as exc:
            issues.append("stdlib:" + str(exc)[:120])
    status = "ok"
    if not text and best_fallback:
        _, engine, text = best_fallback
        issues.append("partial_glyph_loss")
    elif not text and (locked or "truncated_pdf" in issues or not images):
        status = "corrupt_or_encrypted"
    elif images and len(re.sub(r"\W", "", text)) < max(8, images * 3):
        status = "unextractable_scan_layer"
    pages = (
        [(i, UNSAFE_CONTROL.sub("", p).splitlines())
         for i, p in enumerate(text.rstrip("\n").removesuffix("\f").split("\f"), 1)]
        if status == "ok"
        else []
    )
    meta = base.get("metadata") or {}
    identifiers("\n".join("\n".join(ls) for _, ls in pages[:2]), meta)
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


class Article(HTMLParser):
    def __init__(self):
        super().__init__()
        self.skip = 0
        self.items = []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.skip += 1
        if tag in ("p", "li", "tr", "br", "h1", "h2", "h3", "div"):
            self.items.append("\n\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.skip = max(0, self.skip - 1)

    def handle_data(self, data):
        if not self.skip:
            self.items.append(data)


def parse_structured_doc(path, raw_bytes):
    ext = Path(path).suffix.lower()
    rows = []
    meta = {}
    notes = []
    marks = []
    if ext == ".docx":
        data = docx(raw_bytes)
        text = data["text"]
        meta = data["metadata"]
        marks = data["annotations"]
        enc = "docx"
    else:
        text, enc, notes = decode_text(raw_bytes)
        if "nul_bytes" in notes:
            raise ValueError("nul_bytes")
        if ext in (".htm", ".html"):
            parser = Article()
            parser.feed(text)
            text = "".join(parser.items)
        elif ext == ".xml":
            tree = ET.fromstring(text)
            meta = xmlmeta(tree)
            text = "\n\n".join(x.strip() for x in tree.itertext() if x.strip())
        elif ext == ".bib":
            rows = list(bib_entries(text))
            for r in rows:
                r["attachments"] = []
                for part in (r.get("file") or "").split(";"):
                    part = re.sub(r":[\w.+-]+/[\w.+-]+$", "", part.strip())
                    if part:
                        r["attachments"].append(part.split(":")[-1].replace("\\", "/"))
        elif ext in (".enw", ".ris", ".nbib"):
            rows = [v for k, v in (ris_records(text) if ext == ".ris" else tagged_records(text, ext))]
        elif ext in (".csv", ".tsv"):
            rows = list(csv.DictReader(io.StringIO(text), delimiter="," if ext == ".csv" else "\t"))
        elif ext in (".yaml", ".yml", ".json", ".jsonl"):
            v = (
                [json.loads(x) for x in text.splitlines() if x.strip()]
                if ext == ".jsonl"
                else json.loads(text)
                if ext == ".json"
                else yaml(text)
            )
            rows = arr(v) or [obj(v)]
            if isinstance(v, dict):
                meta = {
                    k: v[k] for k in ("title", "year", "authors", "version", "doi", "arxiv") if v.get(k)
                }
        elif ext in (".md", ".markdown", ".txt", ".tex"):
            match = re.match(r"^---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?=\r?\n|$)", text, re.S)
            if match:
                try:
                    meta = obj(yaml(match[1]))
                except ValueError:
                    notes.append("invalid_frontmatter")
                text = "\n" * match[0].count("\n") + text[match.end() :]
            text = "\f".join("\n".join(prose_lines(page)) for page in text.split("\f"))
    pages = [(i, p.splitlines()) for i, p in enumerate(text.split("\f"), 1)]
    return dict(
        metadata=meta,
        pages=pages,
        records=rows,
        extractor=enc,
        issues=notes,
        annotations=marks,
        status="ok" if text.strip() else "empty_text",
    )


def quote_in_text(quote, text):
    if not string(quote) or not string(text):
        return False

    def form(s):
        return normalize(re.sub(r"(?<=\w)[-‐‑]\s*\n\s*(?=\w)", "\ue000", s))

    hay = form(text)
    for join in (False, True):
        parts = [p.strip() for p in re.split(r"\.{3,}", normalize(quote, join))]
        if len(parts) > 1 and any(
            len(re.findall("[A-Za-z]", p)) < 8 and len(re.findall("[\u3400-\u9fff]", p)) < 4
            for p in parts
        ):
            continue
        pos = 0
        for part in parts:
            if not part:
                break
            if "\ue000" in hay or part[0].isdigit() or part[-1].isdigit():
                pattern = "\ue000?".join("[-\ue000]" if c == "-" else re.escape(c) for c in part)
                if part[0].isdigit():
                    pattern = r"(?<![\d.])" + pattern
                if part[-1].isdigit():
                    pattern = pattern + r"(?!\d|\.\d)"
                m = re.search(pattern, hay[pos:])
                if not m:
                    break
                pos += m.end()
            else:
                index = hay.find(part, pos)
                if index < 0:
                    break
                pos = index + len(part)
        else:
            return True
    return False


ANCHOR = re.compile(r"\[[^\]\n]+:[^\]\n]+\]|\[[\w.-]+:[\w.-]+:p\d+:para\d+:l\d+-l\d+\]")


def compact_anchors(anchors, max_n=12):
    if isinstance(anchors, str):
        matches = list(ANCHOR.finditer(anchors))
        if len(matches) <= max_n:
            return anchors
        pos = matches[max_n].start()
        return (
            anchors[:pos].rstrip(" ,|–-")
            + f" …(+{len(matches) - max_n}) "
            + ANCHOR.sub("", anchors[pos:]).strip(" ,|[]–-")
        )
    return compact_anchors(" ".join(anchors), max_n)


def compact(text):
    return "\n".join(compact_anchors(x) for x in text.split("\n"))


def set_status(obj, schema, partial=False):
    """Use the contract's spelling for each publication stage."""
    if isinstance(schema, dict) and "_card_a_view" in schema:
        state = status_of(schema, not partial)
        if state is None:
            obj.pop("status", None)
        else:
            obj["status"] = state
        return
    view = contract_view(schema)
    props = view.get("properties") or {}
    if view.get("additionalProperties") is False and "status" not in props:
        obj.pop("status", None)
        return
    choices = props["status"].get("enum") if isinstance(props.get("status"), dict) else None
    aliases = (
        ("partial", "incomplete", "degraded", "partial_success", "warning", "needs_review", "pending", "failed", "error")
        if partial
        else ("complete", "completed", "ok", "success", "done", "passed", "verified")
    )
    if choices is not None:
        spellings = {v.lower(): v for v in choices if isinstance(v, str)}
        for alias in aliases:
            if alias in spellings:
                obj["status"] = spellings[alias]
                return
        if partial:
            # Never publish a success value when no pending state is representable.
            obj.pop("status", None)
            return
    obj["status"] = aliases[0]


def downgrade(obj, failures, schema):
    set_status(obj, schema, partial=True)
    view = contract_view(schema)
    if view.get("additionalProperties") is not False or "blocking_issues" in (
        view.get("properties") or {}
    ):
        obj["blocking_issues"] = unique(list(obj.get("blocking_issues") or []) + failures)
    if isinstance(schema, dict) and "_card_a_view" in schema:
        pruned = prune_closed(dict(obj), schema)
        obj.clear()
        obj.update(pruned)


seq = arr
fingerprint = signature
ANNOTATIONS.update(
    [
        "$defs",
        "definitions",
        "anyOf",
        "oneOf",
        "allOf",
        "pattern",
        "maxItems",
        "maxLength",
        "uniqueItems",
        "$comment",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "minProperties",
        "maxProperties",
    ]
)


def resolve_refs(node, root, notes, stack=()):
    if isinstance(node, bool):
        return node
    if isinstance(node, list):
        return [resolve_refs(x, root, notes, stack) for x in node]
    if not isinstance(node, dict):
        return node
    ref = node.get("$ref")
    extra = {}
    if ref:
        if not ref.startswith("#/") or ref in stack:
            raise ValueError("Unsupported reference " + ref)
        target = root
        for bit in ref[2:].split("/"):
            target = target[bit.replace("~1", "/").replace("~0", "~")]
        extra = resolve_refs(target, root, notes, stack + (ref,))
    own = {
        k: resolve_refs(v, root, notes, stack)
        for k, v in node.items()
        if k not in ("$ref", "$defs", "definitions")
    }
    if isinstance(extra, bool):
        return own if own else extra
    merged = {**extra, **own}
    if isinstance(extra.get("properties"), dict) and isinstance(own.get("properties"), dict):
        merged["properties"] = {**extra["properties"], **own["properties"]}
    if isinstance(extra.get("required"), list) and isinstance(own.get("required"), list):
        merged["required"] = unique(extra["required"] + own["required"])
    return merged


ADVANCED_KEYS = (
    "unevaluatedProperties", "unevaluatedItems", "if", "not",
    "$recursiveRef", "$dynamicRef", "dependentSchemas", "patternProperties", "prefixItems",
)


def _has_advanced(node, seen=None):
    if isinstance(node, dict):
        if seen is None:
            seen = set()
        if id(node) in seen:
            return False
        seen.add(id(node))
        if any(k in node for k in ADVANCED_KEYS):
            return True
        return any(_has_advanced(v, seen) for v in node.values())
    if isinstance(node, list):
        return any(_has_advanced(v, seen) for v in node)
    return False


def _has_recursive_ref(root):
    def target(ref):
        if not isinstance(ref, str) or not ref.startswith("#/"):
            return None
        cur = root
        for bit in ref[2:].split("/"):
            bit = bit.replace("~1", "/").replace("~0", "~")
            if not isinstance(cur, dict) or bit not in cur:
                return None
            cur = cur[bit]
        return cur

    def refs_in(node):
        if isinstance(node, dict):
            if isinstance(node.get("$ref"), str):
                yield node["$ref"]
            for value in node.values():
                yield from refs_in(value)
        elif isinstance(node, list):
            for value in node:
                yield from refs_in(value)

    for ref in set(refs_in(root)):
        seen, pending = set(), [ref]
        while pending:
            cur = pending.pop()
            if cur in seen:
                continue
            seen.add(cur)
            subtree = target(cur)
            if subtree is None:
                continue
            for nxt in refs_in(subtree):
                if nxt == ref:
                    return True
                pending.append(nxt)
    return False


def contract_view(schema):
    if isinstance(schema, dict) and isinstance(schema.get("_card_a_view"), dict):
        return schema["_card_a_view"]
    return schema if isinstance(schema, dict) else {}


def _preserve_advanced(raw, notes):
    from harness_core.common_schema import schema_choices

    props, req, addl = {}, [], None
    for group in schema_choices(raw, raw):
        for branch in group:
            props.update(obj(branch.get("properties")))
            req += arr(branch.get("required"))
            if branch.get("additionalProperties") is False:
                addl = False
    view = {"properties": props, "required": unique(req)}
    if addl is not None:
        view["additionalProperties"] = addl
    notes.append("Draft 2020-12 contract preserved; validated by harness_core.common_schema")
    return {**raw, "_card_a_view": view}


def flatten_schema(node, active=()):
    """Merge same-level combinators into a properties/required view. Never descend into properties/items."""
    if not isinstance(node, dict) or id(node) in active:
        return {}
    props = dict(obj(node.get("properties")))
    req = list(seq(node.get("required")))
    addl = node.get("additionalProperties")
    for op in ("allOf", "anyOf", "oneOf"):
        branches = [b for b in seq(node.get(op)) if isinstance(b, dict)]
        if op != "allOf":
            branches = [b for b in branches if b.get("type") != "null"]
            if not branches or not all(
                b.get("type") == "object" or "properties" in b for b in branches
            ):
                continue
        for b in branches:
            view = flatten_schema(b, active + (id(node),))
            props.update(obj(view.get("properties")))
            if op == "allOf":
                req += seq(view.get("required"))
                if view.get("additionalProperties") is False:
                    addl = False
    out = dict(props and {"properties": props} or {})
    if req:
        out["required"] = unique(req)
    if addl is not None:
        out["additionalProperties"] = addl
    return out


def contract(raw, notes=None):
    """Return a normalized object schema. Preserve prose for human review."""
    if notes is None:
        notes = []
    if not raw:
        notes.append("No contract supplied. Using fallback.")
        return {}
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, (dict, list)):
                return contract(parsed, notes)
        except ValueError:
            pass
        notes.append("text_spec (manual review): " + raw)
        return {"text_spec": raw}
    if isinstance(raw, list):
        props = {
            x if isinstance(x, str) else x.get("name", x.get("key")): {} if isinstance(x, str) else x
            for x in raw
            if isinstance(x, (str, dict))
        }
        props.pop(None, None)
        return contract({"properties": props}, notes)
    if not isinstance(raw, dict):
        notes.append("Unknown contract format")
        return {}
    if not any(k in raw for k in ("properties", "fields", "required_fields")):
        for key in WRAPS:
            if key in ("result", "output", "structure") and (
                set(raw) - ANNOTATIONS - {key, "name", "format", "version"}
            ):
                continue
            if key in raw and (
                isinstance(raw[key], (dict, list))
                or (
                    isinstance(raw[key], str)
                    and not re.fullmatch(r"[\w.-]+\.json", raw[key])
                    and raw[key] not in TYPES
                )
            ):
                wrapped = raw[key]
                # Resolve local references only after preserving all enclosing definitions.
                if isinstance(wrapped, str):
                    try:
                        wrapped = json.loads(wrapped)
                    except ValueError:
                        pass
                if isinstance(wrapped, dict) and any(
                    x in wrapped
                    for x in (
                        *WRAPS,
                        "$ref",
                        "type",
                        "properties",
                        "fields",
                        "required",
                        "required_fields",
                        "anyOf",
                        "oneOf",
                        "allOf",
                        "additionalProperties",
                    )
                ):
                    wrapped = wrapped.copy()
                    for name in ("$defs", "definitions"):
                        if name in raw:
                            wrapped[name] = {**obj(raw[name]), **obj(wrapped.get(name))}
                inner = contract(wrapped, notes)
                if "required" in raw:
                    inner["required"] = unique(seq(inner.get("required")) + seq(raw["required"]))
                if "additionalProperties" in raw:
                    inner["additionalProperties"] = raw["additionalProperties"]
                return inner
        if "text_spec" in raw:
            return contract(str(raw["text_spec"]), notes)
    if _has_advanced(raw) or _has_recursive_ref(raw):
        return _preserve_advanced(raw, notes)
    raw = resolve_refs(raw, raw, notes)
    if any(op in raw for op in ("allOf", "anyOf", "oneOf")):
        view = flatten_schema(raw)
        if "properties" in view:
            raw["properties"] = {**obj(view.get("properties")), **obj(raw.get("properties"))}
        if "required" in view:
            raw["required"] = unique(seq(view.get("required")) + seq(raw.get("required")))
        if view.get("additionalProperties") is False:
            raw["additionalProperties"] = False
            for branch in seq(raw.get("allOf")):
                if isinstance(branch, dict) and branch.get("additionalProperties") is False:
                    branch["additionalProperties"] = True
    props = raw.get("properties") or raw.get("fields") or raw.get("required_fields")
    if "properties" in raw:
        props = obj(raw["properties"])
    if isinstance(props, list):
        props = contract(props, notes).get("properties", {})
    if props is None:
        props = {
            k: v for k, v in raw.items() if k not in ANNOTATIONS and not k.startswith(("$", "x-", "x_"))
        }
        if raw.get("type") == "object" and not raw.get("required"):
            props = {}
    if not isinstance(props, dict):
        return contract(str(props), notes)
    for k in sorted(raw.keys() - ANNOTATIONS - {"fields", "required_fields"} - props.keys()):
        notes.append("Unverified annotation: " + k)
    props = {k: shape(v, notes, k) for k, v in props.items()}
    required = seq(raw.get("required")) + [k for k, v in props.items() if obj(v).get("required") is True]
    if "required_fields" in raw:
        required += list(props)
    forced_type = "object"
    raw_types = raw.get("type")
    raw_types = raw_types if isinstance(raw_types, list) else [raw_types]
    if "null" in raw_types:
        forced_type = ["object", "null"]
    for op in ("anyOf", "oneOf"):
        if op in raw and any(
            isinstance(b, dict) and b.get("type") == "null" for b in seq(raw[op])
        ):
            forced_type = ["object", "null"]
    return dict(
        {k: v for k, v in raw.items() if k in ANNOTATIONS},
        type=forced_type,
        properties=props,
        required=unique(required),
    )


def shape(spec, notes, key):
    if isinstance(spec, bool):
        return spec
    if isinstance(spec, str) and spec in TYPES:
        return {"type": spec}
    if not isinstance(spec, dict):
        notes.append(f"{key}: descriptive field, check manually")
        return {}
    for k in sorted(spec.keys() - ANNOTATIONS):
        notes.append(f"{key}: unverified annotation {k}")
    out = dict(spec)
    if "properties" in spec:
        out["properties"] = {
            k: shape(v, notes, key + "." + k) for k, v in obj(spec["properties"]).items()
        }
    for op in ("anyOf", "oneOf", "allOf"):
        if op in spec:
            out[op] = [shape(b, notes, key + "." + op) for b in seq(spec[op])]
    if "items" in spec:
        out["items"] = shape(spec["items"], notes, key + "[]")
    return out


def validate(value, spec, notes, path="$", seen=None):
    if seen is None and isinstance(spec, dict) and (
        "_card_a_view" in spec or _has_advanced(spec)
    ):
        return _core_validate(value, spec, notes)
    if isinstance(spec, bool):
        return [] if spec else [path + ": disallowed"]
    spec = obj(spec)
    if seen is None:
        seen = set()
    if isinstance(value, (dict, list)):
        marker = (id(spec), id(value))
        if marker in seen:
            return []
        seen = seen | {marker}
    types = spec.get("type", [])
    types = types if isinstance(types, list) else [types]
    known = [t for t in types if isinstance(t, str) and t in TYPES]
    if value is None and (spec.get("nullable") is True or "null" in known):
        return []
    if len(known) != len(types):
        notes.append(f"{path}: unknown type {types}")
    if known and not any(
        isinstance(value, TYPES[t]) and not (type(value) is bool and t in ("number", "integer"))
        for t in known
    ):
        return [f"{path}: expected {types}"]

    def bound(key, default):
        v = spec.get(key)
        return v if type(v) in (int, float) and math.isfinite(v) else default

    errors = []
    for op in ("anyOf", "oneOf", "allOf"):
        if op in spec:
            branches = seq(spec[op])
            n = sum(not validate(value, b, notes, path, seen) for b in branches)
            if not {"oneOf": n == 1, "anyOf": n > 0, "allOf": n == len(branches)}[op]:
                errors.append(path + ": " + op)
    if isinstance(value, str):
        if len(value) > bound("maxLength", len(value)) or not re.search(
            spec.get("pattern") or "", value
        ):
            errors.append(path + ": length/pattern")
    if isinstance(value, list):
        if len(value) > bound("maxItems", len(value)) or (
            spec.get("uniqueItems") and len(set(map(fingerprint, value))) != len(value)
        ):
            errors.append(path + ": size/uniqueness")
    if "enum" in spec and value not in spec["enum"]:
        errors.append(f"{path}: enum/const mismatch (got {value!r}, allowed={spec['enum']})")
    if "const" in spec and value != spec["const"]:
        errors.append(f"{path}: enum/const mismatch (got {value!r}, expected={spec['const']!r})")
    if isinstance(value, dict):
        props = spec.get("properties") or {}
        req = spec.get("required", [])
        if len(value) < bound("minProperties", 0) or len(value) > bound(
            "maxProperties", len(value)
        ):
            errors.append(path + ": properties count")
        for k in req if isinstance(req, list) else []:
            if k not in value:
                errors.append(f"{path}.{k}: missing")
        for k, v in value.items():
            if k in props:
                errors.extend(validate(v, props[k], notes, path + "." + k, seen))
            elif isinstance(spec.get("additionalProperties"), dict):
                errors.extend(validate(v, spec["additionalProperties"], notes, path + "." + k, seen))
            elif spec.get("additionalProperties") is False:
                errors.append(f"{path}.{k}: unexpected")
    if isinstance(value, list):
        if len(value) < bound("minItems", 0):
            errors.append(path + ": minItems")
        for i, v in enumerate(value):
            errors.extend(validate(v, spec.get("items", {}), notes, f"{path}[{i}]", seen))
    if isinstance(value, str) and len(value) < bound("minLength", 0):
        errors.append(path + ": minLength")
    if type(value) in (int, float) and math.isfinite(value):
        if not bound("minimum", value) <= value <= bound("maximum", value):
            errors.append(path + ": range")
        if "exclusiveMinimum" in spec and bound("exclusiveMinimum", value) >= value:
            errors.append(path + ": exclusiveMinimum")
        if "exclusiveMaximum" in spec and bound("exclusiveMaximum", value) <= value:
            errors.append(path + ": exclusiveMaximum")
        multiple = spec.get("multipleOf")
        if type(multiple) in (int, float) and math.isfinite(multiple) and multiple > 0:
            quotient = value / multiple
            if abs(quotient - round(quotient)) > 1e-9 * max(1.0, abs(quotient)):
                errors.append(path + ": multipleOf")
    return errors


import argparse


unwrap_contract = contract

PLACEHOLDER_FULL = re.compile(
    r"^\s*(?:todo|tbd|placeholder|pending|n/?a|none|待填|待填写|待补充|待完善|占位符"
    r"|\[Sxx:Pyy\]|\[Pxx\]|<[^>]*placeholder[^>]*>)\s*$",
    re.I,
)
PLACEHOLDER_INLINE = re.compile(
    r"\bTODO\b|\bTBD\b|(?i:\b(?:TODO|TBD)\s*[:：]|\bplaceholder\b)"
    r"|待填(?:写)?|待补充|待完善|这里填写|请填写|请替换|占位(?!性)|\{\{[A-Z0-9_]+\}\}"
)
PLACEHOLDER_RE = PLACEHOLDER_INLINE


VALUE_FIELD_KEYS = {
    "actual_run_value", "code_default_value", "paper_value",
    "baseline_value", "measured_value", "value",
}


def placeholder_hit(text, value_field=False):
    if not isinstance(text, str) or not text.strip():
        return None
    full = PLACEHOLDER_FULL.match(text)
    if full:
        hit = text.strip()[:80]
        if value_field and hit.lower() == "none":
            return None
        return hit
    inline = PLACEHOLDER_INLINE.search(text)
    return inline.group(0)[:80] if inline else None


def has_placeholder(value, skip_underscore=True, path="$", value_field=False):
    if isinstance(value, str):
        hit = placeholder_hit(value, value_field)
        return (True, path, hit) if hit else None
    if isinstance(value, dict):
        for k, v in value.items():
            if skip_underscore and isinstance(k, str) and k.startswith("_"):
                continue
            hit = has_placeholder(
                v, skip_underscore, path + "." + str(k),
                isinstance(k, str) and k in VALUE_FIELD_KEYS,
            )
            if hit:
                return hit
        return None
    if isinstance(value, list):
        for i, v in enumerate(value):
            hit = has_placeholder(v, skip_underscore, path + "[" + str(i) + "]", value_field)
            if hit:
                return hit
    return None


def strip_guide_keys(value):
    if isinstance(value, dict):
        return {
            k: strip_guide_keys(v)
            for k, v in value.items()
            if not (isinstance(k, str) and k.startswith("_"))
        }
    if isinstance(value, list):
        return [strip_guide_keys(v) for v in value]
    return copy.deepcopy(value)


def compact_json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"), default=str)


def bounded_json(data, max_chars=3500, trim_list_keys=()):
    if max_chars <= 0:
        return dump(data)
    out = compact_json(data)
    if len(out) <= max_chars:
        return out
    work = copy.deepcopy(data)

    def walk_lists(node, holder=None, key=None, path=()):
        if isinstance(node, dict):
            for k, v in node.items():
                yield from walk_lists(v, node, k, path + (str(k),))
        elif isinstance(node, list):
            yield holder, key, node, path
            for i, v in enumerate(node):
                yield from walk_lists(v, node, i, path + (i,))

    def walk_strings(node, holder=None, key=None):
        if isinstance(node, dict):
            for k, v in node.items():
                yield from walk_strings(v, node, k)
        elif isinstance(node, list):
            for i, v in enumerate(node):
                yield from walk_strings(v, node, i)
        elif isinstance(node, str):
            yield holder, key, node

    for _ in range(4096):
        out = compact_json(work)
        if len(out) <= max_chars:
            return out
        candidates = []
        for idx, (holder, key, node, path) in enumerate(walk_lists(work)):
            if len(node) > 1:
                preferred = isinstance(key, str) and key in trim_list_keys
                score = (int(preferred), len(compact_json(node)), len(node))
                candidates.append((score, idx, holder, key, node))
        if candidates:
            best = max(candidates, key=lambda item: (item[0], -item[1]))
            holder, key, node = best[2], best[3], best[4]
            keep = max(1, len(node) // 2)
            del node[keep:]
            if isinstance(holder, dict) and isinstance(key, str):
                holder[key + "_truncated"] = True
            continue
        strings = [
            (len(v), idx, holder, key, v)
            for idx, (holder, key, v) in enumerate(walk_strings(work))
            if len(v) > 48
        ]
        if strings:
            best = max(strings, key=lambda item: (item[0], -item[1]))
            holder, key, v = best[2], best[3], best[4]
            cut = max(24, len(v) // 2)
            trimmed = v[:cut].rsplit(" ", 1)[0] if " " in v[:cut] else v[:cut]
            holder[key] = trimmed + "... [truncated]"
            continue
        break
    summary = str(data)
    while True:
        fallback = compact_json({"truncated": True, "summary": summary})
        if len(fallback) <= max_chars:
            return fallback
        if not summary:
            return compact_json({"truncated": True})[:max_chars] if max_chars >= 18 else "{}"
        summary = summary[: max(0, len(summary) - max(16, len(fallback) - max_chars))]


def bounded_print(data, max_chars=3500, trim_list_keys=()):
    if max_chars <= 0:
        sys.stdout.write(dump(data))
        return
    sys.stdout.write(bounded_json(data, max_chars - 1, trim_list_keys) + "\n")


def paginate_text(text, offset=0, max_chars=3500):
    offset = max(0, min(offset, len(text)))
    budget = max(120, max_chars - 180)
    rest = text[offset:]
    if len(rest) <= budget:
        return dict(text=rest, offset=offset, next_offset=None, has_more=False, consumed=len(rest))
    chunk = rest[:budget]
    cut = chunk.rfind("\n")
    if cut >= 64:
        chunk = chunk[: cut + 1]
    if not chunk:
        chunk = rest[:1]
    nxt = offset + len(chunk)
    return dict(text=chunk, offset=offset, next_offset=nxt, has_more=nxt < len(text), consumed=len(chunk))


def logical_parts(text, width=1000):
    parts = []
    for line in text.splitlines() or [""]:
        if len(line) <= width:
            parts.append(line)
        else:
            parts.extend(line[i : i + width] for i in range(0, len(line), width))
    return parts or [""]


def page_items(items, offset=0, limit=20, max_chars=3500):
    offset = max(0, min(offset, len(items)))
    limit = max(1, limit)
    budget = max(120, max_chars - 220)
    out = []
    used = 0
    idx = offset
    truncated_item = False
    while idx < len(items) and len(out) < limit:
        size = len(compact_json(items[idx])) + 1
        if out and used + size > budget:
            break
        if not out and size > budget:
            out.append(
                dict(
                    truncated_item_index=idx,
                    item_truncated=True,
                    preview=compact_json(items[idx])[: max(64, budget - 80)],
                )
            )
            idx += 1
            truncated_item = True
            break
        out.append(items[idx])
        used += size
        idx += 1
    has_more = idx < len(items)
    return out, (idx if has_more else None), has_more, truncated_item


paginate_items = page_items


def project_to_contract(schema, base, extra, projection):
    view = contract_view(schema)
    props = obj(view.get("properties"))
    combined = {**extra, **base}
    for key, path in projection.items():
        val = combined
        for bit in path.removeprefix("$.").split("."):
            val = val[int(bit)] if isinstance(val, list) else val[bit]
        combined[key] = val
    result = {}
    for k, v in combined.items():
        if view.get("additionalProperties") is False and k not in props:
            continue
        s = obj(props.get(k))
        types = s.get("type") if isinstance(s.get("type"), list) else (
            [s.get("type")] if s.get("type") else []
        )
        if k == "summary" and isinstance(v, str):
            if "array" in types:
                v = [v]
            if "object" in types:
                v = {"text": v}
        if k == "reproducibility_verdict" and "string" in types and isinstance(v, dict):
            v = v["overall_verdict"]
        if v is not None or k in (view.get("required") or []):
            result[k] = v
    if isinstance(schema, dict) and "_card_a_view" in schema:
        result = prune_closed(result, schema)
    set_status(result, schema)
    return result


def fallback_base(case_id, summary, uncertainty):
    return dict(
        case_id=case_id,
        summary=summary,
        reproducibility_verdict=dict(
            overall_verdict="indeterminate", method_verdicts={}, summary=summary
        ),
        synthetic_vs_original_boundary={},
        provenance_and_scope_boundary={},
        environment_snapshot={},
        inventory_summary=[],
        missing_declared_items=[],
        param_alignment=[],
        method_runs=[],
        metric_comparisons=[],
        attributions=[],
        claims=[],
        sources=[],
        uncertainty=list(uncertainty),
        change_records=["bootstrap fallback"],
    )


def fit_line(text, cap):
    text = str(text)
    if len(text) <= cap:
        return text
    cut = text[:cap]
    for sep in ("; ", ";", ", ", ",", " ", "、", "，"):
        pos = cut.rfind(sep)
        if pos >= cap // 2:
            return cut[:pos] + "…"
    return cut[: cap - 1] + "…"


BRIEF_BOUNDARY_RE = re.compile(
    r"原作者|原作复现|物理(?:实|试)验|PMLB|original.author|author.s (?:code|repo)"
    r"|physical (?:test|experiment)|(?:full|entire)\s*PMLB",
    re.I,
)
BRIEF_NEGATION_RE = re.compile(
    r"未提供|尚未|未验证|未开展|未实施|未做|未进行|未执行|未运行|未采用|不属于|不视为|不在[^，,。；;!\n]{0,12}范围内|不涉及|并未|不是|不代表|不构成|不等于|并非|不能|未能|无法|未复现|"
    r"不对|不作|不做|不宣称|不声称|不声明|未宣称|未声明|未取得|未获得|未获取|未拿到|未包含|不包含|不包括|不含有|不具备|不证明|不确认|不证实|不保证|不涵盖|无原始|无物理|无全量|无原|未见|未发现|不存在|未随包|无从|"
    r"缺少|缺失|没有|禁止|不得|仅限|非原作者|非物理|非全量|需另行获取|待补充|超出范围|是否|可能|尚待|仍待|"
    r"\b(?:no|not|never|cannot|missing|without|unavailable|absent|omitted|lacks|"
    r"limited to|only synthetic|cannot prove|not equivalent|"
    r"nor|neither|unable|whether|potential|may|might|remain|remains|unclear|unverified)\b|n['’]t\b",
    re.I,
)
CLAUSE_SPLIT = re.compile(
    r"[。；;!\n]|(?<!\d)(?<!\bFig)(?<!\bFigs)(?<!\bvs)(?<!\bal)(?<!\bDr)(?<!\bNo)"
    r"(?<!\be\.g)(?<!\bi\.e)\.(?!\d)(?=\s|$)"
    r"|但是?|然而|不过|(?<!冷|忘|退)却|反而"
    r"|(?<!cannot )(?<!not )(?<!never )\b(?:but|however|yet|nevertheless)\b",
    re.I,
)
BRIEF_CLAUSE_SPLIT = CLAUSE_SPLIT


def clauses(text):
    """Split into whole clauses only at sentence enders/adversatives; never at commas."""
    return [part for part in CLAUSE_SPLIT.split(string(text)) if part]


def brief_clause_unsafe(text):
    return any(
        BRIEF_BOUNDARY_RE.search(clause) and not BRIEF_NEGATION_RE.search(clause)
        for clause in BRIEF_CLAUSE_SPLIT.split(str(text))
    )


def safe_excerpt(text, cap):
    """Truncate by whole clauses so a negation tail is never severed from its claim."""
    text = str(text)
    if len(text) <= cap:
        return text
    clauses = re.findall(r"[^，,。；;!\n]+[，,。；;!\n]?", text)
    kept = ""
    for clause in clauses:
        if len(kept) + len(clause) > cap - 1:
            break
        kept += clause
    if kept:
        return kept + "…"
    tail = "…" + text[-(cap - 1):]
    if brief_clause_unsafe(tail):
        return "摘要过长已省略(见报告)"
    return tail


def make_brief(
    case_id,
    publish_status,
    strict_omitted_status=False,
    boundary=None,
    verdict=None,
    comparisons=(),
    attributions=(),
    gates=None,
    sandbox_backends=(),
    missing_items=(),
    uncertainty=(),
    artifacts=None,
    stage="final",
    partial_diag_hint=False,
):
    header = [
        "# 数值验算简报 · " + fit_line(case_id, 48),
        "发布状态: " + str(publish_status)
        + (" (result.json依封闭契约省略status)" if strict_omitted_status else ""),
        "阶段: " + str(stage) + " | 边界: " + str(obj(boundary).get("provenance_class") or "unknown"),
    ]
    v = obj(verdict)
    grading = ["总体结论: " + str(v.get("overall_verdict") or "pending")]
    mv = obj(v.get("method_verdicts"))
    if mv:
        grading.append(fit_line(" ".join(f"{m}: {s}" for m, s in mv.items()), 180))
    metric_bits = [
        f"{c.get('method_id')}.{c.get('metric_id')}={c.get('measured_value')} [{c.get('status')}]"
        for c in comparisons
    ]
    if metric_bits:
        grading.append(fit_line("; ".join(metric_bits), 240))
    gates = obj(gates)
    order = sorted(gates, key=lambda k: int(k) if str(k).isdigit() else 99)
    passed = sum(1 for k in order if not gates[k])
    first_fail = next(
        (f"Gate {k}: {str(arr(gates[k])[0] if arr(gates[k]) else gates[k])[:80]}"
         for k in order if gates[k]),
        None,
    )
    middle = []
    if first_fail:
        middle.append(first_fail)
    attr_bits = [
        f"{a.get('attr_id')}:{a.get('primary_category')}" for a in attributions
    ]
    middle.append(fit_line(f"归因({len(attributions)}): " + (", ".join(attr_bits) or "无"), 160))
    backends = unique([str(x) for x in sandbox_backends])
    sandbox_line = "沙箱: " + (", ".join(backends) or "n/a")
    if "subprocess_isolated" in backends:
        sandbox_line += " (bwrap不可用诚实降级)"
    middle.append(fit_line(sandbox_line, 120))
    middle.append(f"缺失资产: {len(missing_items)} 项")
    middle.append(
        (f"门禁: {passed}/{len(order)}" + (" [阻断]" if first_fail else ""))
        if order else "门禁: 待核验 (8 项)"
    )
    names = artifacts or [
        "result.json", "repro_report.md", "param_alignment_matrix.csv",
        "metric_comparison.csv", "tool_trace.json", "final_reply_brief.md",
    ]
    if partial_diag_hint or first_fail or str(publish_status) == "partial":
        names = list(names) + ["gate_report.json", "partial_diagnostics.json"]
    footer = ["产物: " + ", ".join(names)]
    reserved = "\n".join(header + grading + middle + footer)
    elastic = []
    budget = 1100 - len(reserved) - 1
    summary = string(v.get("summary"))
    candidates = ([summary] if summary else []) + [string(x) for x in uncertainty]
    for text in candidates:
        if not text or text.startswith("ignored "):
            continue
        line = safe_excerpt(text, 160)
        if len(line) + 1 <= budget:
            elastic.append(line)
            budget -= len(line) + 1
        if len(elastic) >= 3:
            break
    brief = "\n".join(header + grading + middle + elastic + footer)
    while (len(brief) > 1100 or estimate_tokens(brief) > 400) and elastic:
        elastic.pop()
        brief = "\n".join(header + grading + middle + elastic + footer)
    shrinkable = [(grading, i) for i in range(1, len(grading))] + [
        (middle, i) for i in range(len(middle)) if not middle[i].startswith(("门禁:", "Gate "))
    ]
    while (len(brief) > 1100 or estimate_tokens(brief) > 400) and shrinkable:
        seq_ref, idx = max(shrinkable, key=lambda pair: len(pair[0][pair[1]]))
        current = seq_ref[idx]
        if len(current) <= 24:
            shrinkable.remove((seq_ref, idx))
            continue
        over = len(brief) - 1100
        if over <= 0:
            over = max(24, len(current) // 4)
        seq_ref[idx] = safe_excerpt(current, max(24, len(current) - over - 1))
        brief = "\n".join(header + grading + middle + elastic + footer)
    if len(brief) > 1100 or estimate_tokens(brief) > 400:
        brief = compile_final_reply_brief(
            status=str(publish_status),
            deliverables=list(names),
            findings=[grading[0], *middle],
            warnings_or_gaps=[safe_excerpt(str(x), 120) for x in uncertainty][:3],
            max_tokens=400,
            max_chars=1100,
        )
    return brief


def write_partial_diagnostics(work, payload):
    write(Path(work) / "partial_diagnostics.json", payload)


def mode(path, bits):
    try:
        os.chmod(path, bits)
    except OSError:
        pass


def mkdir(path):
    if not path.exists():
        path.mkdir(parents=True, exist_ok=True)
        mode(path, 0o755)
    return path


def rows(x):
    return [v for v in arr(x) if isinstance(v, dict)]


def number(x):
    return type(x) in (float, int) and math.isfinite(x)


def safe(root, name, exists=True):
    p = Path(string(name))
    if not p.parts or p.is_absolute() or ".." in p.parts or "\\" in str(p):
        raise ValueError(f"unsafe path {name}")
    q = root
    for bit in p.parts:
        q = q / bit
        if q.is_symlink():
            raise ValueError("link " + str(q))
    if not q.resolve().is_relative_to(root.resolve()) or exists and not q.is_file():
        raise ValueError("missing or unsafe " + str(q))
    return q


def parser(release=False):
    p = argparse.ArgumentParser()
    p.add_argument("--work", type=Path, required=True)
    if release:
        for x in ("case", "output"):
            p.add_argument("--" + x, type=Path, required=True)
    return p


def replay():
    return shlex.join([sys.executable, "-B", *sys.argv])


class TraceLogger:
    def __init__(self, w):
        self.path = w / "tool_trace.jsonl"

    def read(self):
        return readlines(self.path) if self.path.exists() else []

    def log(self, tool, **kw):
        item = dict(tool=tool, time=time.time(), replay_cmd=replay(), status="ok")
        item.update(kw)
        write(self.path, lines(self.read() + [item]))


INV = "repro_inventory.json"
ENV = "param_env_audit.json"
RUN = "runs_summary.json"
DIFF = "diff_audit.json"
PLAN = "frozen_run_plan.json"
LOCK = "param_lock.json"
BOUND = "provenance_and_scope_boundary"
MISSING = "missing_declared_items"
BLOCK = "blocking_issues"
ADV = "advisory_issues"
TAX = load(ROOT / "config/attribution_taxonomy.yaml")
POL = load(ROOT / "config/sandbox_policy.yaml")


RESULT_HARD_MAX_BYTES = 72000
RESULT_COMPACT_TARGET_BYTES = 66000


def result_serialized_bytes(value):
    return len(dump(value).encode("utf-8"))


def _trim_str_val(text, cap):
    s = str(text)
    if len(s) <= cap:
        return s
    return s[: max(1, cap - 1)] + "…"


def _slim_dict_vals(d, str_cap):
    out = {}
    for k, v in d.items():
        if isinstance(v, str):
            out[k] = _trim_str_val(v, str_cap)
        elif isinstance(v, list):
            out[k] = [
                _trim_str_val(x, str_cap) if isinstance(x, str)
                else (_slim_dict_vals(x, str_cap) if isinstance(x, dict) else x)
                for x in v[:8]
            ]
        elif isinstance(v, dict):
            out[k] = _slim_dict_vals(v, str_cap)
        else:
            out[k] = v
    return out


def _slim_s8_item(item, key, str_cap=100, drop_heavy=True):
    if isinstance(item, str):
        return _trim_str_val(item, str_cap)
    if not isinstance(item, dict):
        return item
    out = dict(item)
    if drop_heavy:
        if key == "method_runs":
            for hk in ("environment", "command", "replay_cmd", "input_sha256", "artifacts", "stdout", "stderr", "stdout_sha256", "stderr_sha256"):
                out.pop(hk, None)
        elif key == "inventory_summary":
            for hk in ("preview", "defaults", "entrypoints", "issues", "metadata"):
                out.pop(hk, None)
        elif key == "sources":
            if isinstance(out.get("sha256"), str) and len(out["sha256"]) > 16:
                out["sha256"] = out["sha256"][:16]
    for k, v in list(out.items()):
        if isinstance(v, str):
            if k in ("method_id", "metric_id", "param_id", "attr_id", "claim_id", "item_id", "asset_id",
                     "status", "run_status", "category", "primary_category", "kind", "strength",
                     "conflict_status", "source_classification", "comparison_rule", "unit", "source"):
                continue
            out[k] = _trim_str_val(v, str_cap)
        elif isinstance(v, list):
            if k == "citations":
                out[k] = [
                    {ck: (_trim_str_val(cv, str_cap) if isinstance(cv, str) and ck != "anchor" else cv)
                     for ck, cv in obj(c).items()}
                    for c in v[:3]
                ]
            elif k in ("evidence_refs", "covers", "target_methods", "secondary_categories"):
                out[k] = v[:8]
            else:
                out[k] = [_slim_s8_item(x, k, str_cap, False) for x in v[:8]]
        elif isinstance(v, dict):
            out[k] = _slim_dict_vals(v, str_cap)
    return out


def _salience_key_s8(item, field_name):
    if not isinstance(item, dict):
        return (1, str(item)[:32])
    if field_name == "metric_comparisons":
        st = str(item.get("status") or "")
        prio = 0 if st not in ("pass", "") or item.get("within_tolerance") is False else 1
        return (prio, f"{item.get('method_id')}:{item.get('metric_id')}:{st}")
    if field_name == "method_runs":
        prio = 0 if (item.get("run_status") != "ok" or item.get("self_reported_vs_recomputed_mismatch")) else 1
        return (prio, f"{item.get('method_id')}:{item.get('run_status')}")
    if field_name == "param_alignment":
        cs = str(item.get("conflict_status") or "")
        prio = 0 if cs not in ("aligned", "") else 1
        return (prio, f"{cs}:{item.get('name')}")
    if field_name == "attributions":
        return (0, f"{item.get('primary_category')}:{len(arr(item.get('covers')))}")
    if field_name == "claims":
        return (0, f"{item.get('category')}")
    if field_name in ("inventory_summary", "sources"):
        prio = 0 if item.get("status") not in ("ok", None) else 1
        return (prio, f"{item.get('kind')}:{Path(str(item.get('path', ''))).suffix}")
    if field_name == "missing_declared_items":
        return (0, f"{item.get('item_type')}")
    if field_name == "method_a_vs_method_b_diff":
        prio = 0 if item.get("significant") else 1
        return (prio, f"{item.get('metric_id')}")
    return (1, str(item)[:24])


def _stratified_sample_s8(items, field_name, limit):
    if limit <= 0:
        limit = 1
    if len(items) <= limit:
        return list(items)
    indexed = list(enumerate(items))
    ranked = sorted(indexed, key=lambda pair: (_salience_key_s8(pair[1], field_name), pair[0]))
    buckets = {}
    for idx, item in ranked:
        prio, grp = _salience_key_s8(item, field_name)
        buckets.setdefault((prio, grp), []).append((idx, item))
    picked = []
    seen = set()
    # First round-robin across (prio, group) buckets prioritized by prio=0 first
    ordered_keys = sorted(buckets.keys())
    while len(picked) < limit:
        progressed = False
        for bk in ordered_keys:
            if buckets[bk]:
                idx, item = buckets[bk].pop(0)
                if idx not in seen:
                    seen.add(idx)
                    picked.append((idx, item))
                    progressed = True
                    if len(picked) >= limit:
                        break
        if not progressed:
            break
    picked.sort(key=lambda pair: pair[0])
    return [item for _, item in picked]


def compact_result_to_budget(result, schema, max_bytes=RESULT_HARD_MAX_BYTES, target_bytes=RESULT_COMPACT_TARGET_BYTES):
    """Tier-0 lossless bypass (<=max_bytes); Tier-1 stratified salience compaction (>max_bytes)."""
    if not isinstance(result, dict):
        return result, False
    if result_serialized_bytes(result) <= max_bytes:
        return result, False

    import copy
    cur = copy.deepcopy(result)
    view = contract_view(schema) if isinstance(schema, dict) else {}
    req_set = set(arr(view.get("required")))
    is_closed = view.get("additionalProperties") is False or (
        isinstance(schema, dict) and "_card_a_view" in schema and schema["_card_a_view"].get("closed")
    )
    baseline_errors = set(validate_against_contract(cur, schema, []))

    def _ok(cand):
        return set(validate_against_contract(cand, schema, [])) <= baseline_errors

    # Stage 1: Slim heavy dict/list sub-objects without dropping any array element yet
    for key in ("method_runs", "inventory_summary", "sources", "param_alignment", "metric_comparisons", "attributions", "claims"):
        if isinstance(cur.get(key), list) and cur[key]:
            trial = dict(cur)
            trial[key] = [_slim_s8_item(x, key, str_cap=160, drop_heavy=True) for x in cur[key]]
            if _ok(trial):
                cur = trial
    if isinstance(cur.get("environment_snapshot"), dict) and result_serialized_bytes(cur) > target_bytes:
        trial = dict(cur)
        snap = dict(cur["environment_snapshot"])
        for dk in ("packages", "env"):
            if isinstance(snap.get(dk), dict) and len(snap[dk]) > 12:
                keys = sorted(snap[dk])[:12]
                snap[dk] = {k: snap[dk][k] for k in keys}
        trial["environment_snapshot"] = snap
        if _ok(trial):
            cur = trial

    # Stage 2: Stratified salience sampling across list fields (NEVER zero a non-empty list)
    list_order = [
        "method_runs", "metric_comparisons", "method_a_vs_method_b_diff",
        "param_alignment", "attributions", "claims",
        "inventory_summary", "sources", "missing_declared_items",
        "env_comparison", "uncertainty", "change_records",
    ]
    for k_lim, str_cap in ((32, 110), (20, 88), (12, 68), (8, 52), (5, 40), (3, 28), (1, 20)):
        if result_serialized_bytes(cur) <= target_bytes:
            break
        other_lists = sorted(
            [k for k, v in cur.items() if isinstance(v, list) and v and k not in list_order],
            key=lambda k: result_serialized_bytes(cur[k]),
            reverse=True,
        )
        for key in list_order + other_lists:
            val = cur.get(key)
            if not isinstance(val, list) or not val:
                continue
            lim = max(1, k_lim)
            if key == "claims":
                lim = max(lim, min(len(val), 6))
            sampled = _stratified_sample_s8(val, key, lim)
            slimmed = [_slim_s8_item(x, key, str_cap=str_cap, drop_heavy=True) for x in sampled]
            trial = dict(cur)
            trial[key] = slimmed
            if _ok(trial):
                cur = trial
            elif len(sampled) < len(val):
                trial_raw = dict(cur)
                trial_raw[key] = sampled
                if _ok(trial_raw):
                    cur = trial_raw
        if isinstance(cur.get("aggregates"), dict) and result_serialized_bytes(cur) > target_bytes:
            kept_mids = {x.get("method_id") for x in arr(cur.get("metric_comparisons")) if isinstance(x, dict)} | {
                x.get("method_id") for x in arr(cur.get("method_runs")) if isinstance(x, dict)
            }
            if kept_mids and len(cur["aggregates"]) > len(kept_mids):
                trial = dict(cur)
                trial["aggregates"] = {k: v for k, v in cur["aggregates"].items() if k in kept_mids}
                if _ok(trial):
                    cur = trial

    # Stage 3: Trim optional large dict/non-required keys only if still above max_bytes
    if result_serialized_bytes(cur) > max_bytes:
        for k in sorted(
            [k for k in cur if k not in req_set and k not in ("case_id", "status", "summary", "reproducibility_verdict")],
            key=lambda x: result_serialized_bytes(cur[x]),
            reverse=True,
        ):
            if result_serialized_bytes(cur) <= max_bytes:
                break
            trial = dict(cur)
            trial.pop(k, None)
            if _ok(trial):
                cur = trial

    # Stage 4: Attach _index_refs for open schemas when budget permits
    if not is_closed:
        trial = dict(cur)
        trial["_index_refs"] = {"compacted": True, "result_full": "_index/result_full.json"}
        if _ok(trial) and result_serialized_bytes(trial) <= max_bytes:
            cur = trial

    return cur, True


def get_contract(case, notes):
    c = contract(obj(case).get("output_contract"), notes)
    return c or load(ROOT / "schemas/result_fallback.schema.json")


def validate_against_contract(result, c, notes=None, *, root=None, root_schema=None,
                              return_details=False, accumulator=None):
    if notes is None:
        notes = []
    if return_details or accumulator is not None or root is not None or root_schema is not None:
        return _core_validate(
            result, c, notes,
            root_schema=root if root is not None else root_schema,
            return_details=return_details, accumulator=accumulator,
        )
    return validate(result, c, notes)


def check_schema(data, name):
    return validate(data, load(ROOT / "schemas" / (name + ".schema.json")), [])


def spec_hash(plan):
    return signature(
        {
            k: plan.get(k)
            for k in (
                "parameters",
                "methods",
                "tolerance_contract",
                "declared_environment",
                "stdlib_only",
            )
        }
    )


def lock_errors(w):
    l = load(w / LOCK)
    h = l["param_spec_sha256"]
    errors = []
    if spec_hash(load(w / PLAN)) != h:
        errors.append("param_spec_sha256 drift " + str(w / PLAN))
    source = Path(l["plan_path"])
    if "source_plan_sha256" in l:
        if hashfile(source) != l["source_plan_sha256"]:
            errors.append("param_spec_sha256 drift " + str(source))
    elif spec_hash(load(source)) != h:
        errors.append("param_spec_sha256 drift " + str(source))
    if hashfile(w / ENV) != l["param_env_sha256"] or hashfile(w / INV) != l["inventory_sha256"]:
        errors.append("inventory or environment drift")
    if hashfile(w / "chunks.jsonl") != load(w / INV)["chunks_sha256"]:
        errors.append("chunks drift")
    return errors


def locate(chunks, anchor, quote, kinds=None):
    if not string(anchor) or not string(quote):
        return False
    for i, c in enumerate(chunks):
        if kinds and c["kind"] not in kinds or c["in_references"]:
            continue
        if anchor not in (c["anchor"], c["path"] + ":" + str(c["line"])):
            continue
        group = []
        for row in chunks[i : i + 15]:
            if row["path"] != c["path"] or row["in_references"]:
                break
            group.append(row["text"])
        # Match from the specified line, not merely somewhere on its page.
        text = "\n".join(group)
        if not quote_in_text(quote, text):
            continue
        for join in (True, False):
            head = normalize(c["text"], join)
            start = normalize(quote, join).split("...")[0].strip()
            pos = normalize(text, join).find(start)
            if start and 0 <= pos < len(head):
                return True
    return False


def run_cli(f, args):
    try:
        return f(args)
    except Exception as e:
        msg = f"{type(e).__name__}: {e}"
        print(msg, file=sys.stderr)
        TraceLogger(args.work).log(Path(sys.argv[0]).stem, status="error", error=msg)
        return 2
