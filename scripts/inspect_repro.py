"""Bounded, monotonic inspection over the frozen inventory. Never loops, never skips."""

import re
import sys
from pathlib import Path

from common import (
    INV,
    MISSING,
    TraceLogger,
    arr,
    bounded_json,
    compact_json,
    decode_text,
    hashfile,
    load,
    logical_parts,
    parser,
    readlines,
    run_cli,
    signature,
)

FRAGMENT_WIDTH = 1000


def explode(item):
    """Split oversized string fields into <=FRAGMENT_WIDTH logical parts so one integer offset suffices."""
    pending = [item]
    while pending:
        current = pending.pop(0)
        if not isinstance(current, dict):
            yield current
            continue
        big = [
            (k, v) for k, v in current.items()
            if isinstance(v, str) and len(v) > FRAGMENT_WIDTH
        ]
        if not big:
            yield current
            continue
        key, value = max(big, key=lambda kv: len(kv[1]))
        parts = logical_parts(value, FRAGMENT_WIDTH)
        for i, part in enumerate(parts):
            pending.append({**current, key: part, "part": f"{i + 1}/{len(parts)}"})


def normalize(found):
    out = []
    for item in found:
        out.extend(explode(item))
    return out


def inspect(a):
    w = a.work
    inv = load(w / INV)
    max_chars = a.max_chars if a.max_chars > 0 else 3500
    found = []
    if a.input_doc:
        path = Path(inv["case_path" if a.input_doc == "case" else "task_path"])
        text = decode_text(path.read_bytes())[0]
        found = [
            dict(doc=a.input_doc, path=str(path), line=i + 1, text=part)
            for i, part in enumerate(logical_parts(text, FRAGMENT_WIDTH))
        ]
    else:
        if a.missing:
            found += inv[MISSING]
        if a.params:
            found += [x for x in inv["assets"] if "defaults" in x]
        if not (a.params or a.missing) or a.tables or a.code or a.paper_search or a.paper_regex or a.paper:
            for c in readlines(w / "chunks.jsonl"):
                if c["in_references"] and not a.include_references:
                    continue
                if a.paper and c["kind"] != "paper_or_supplement":
                    continue
                if isinstance(a.paper, str) and a.paper not in ("__ALL__", "True", "1"):
                    if c["path"] != a.paper and not c["path"].endswith("/" + a.paper):
                        continue
                if a.code:
                    target_code = a.code.split("@")[0]
                    if c["path"] != target_code and not c["path"].endswith("/" + target_code):
                        continue
                elif a.tables:
                    if c["kind"] != "dataset_or_baseline_table" and not re.search(r"Table|表|\|", c["text"]):
                        continue
                elif c["kind"] not in ("paper_or_supplement", "task", "case"):
                    continue
                if a.page and c["page"] != a.page:
                    continue
                if a.paper_search and a.paper_search.lower() not in c["text"].lower():
                    continue
                if a.paper_regex and not re.search(a.paper_regex, c["text"], re.I):
                    continue
                found.append(c)
    items = normalize(found)
    offset = max(0, min(a.offset, len(items)))
    limit = max(1, a.limit)
    budget = max(120, max_chars - 260)
    page = []
    used = 0
    idx = offset
    item_truncated = False
    while idx < len(items) and len(page) < limit:
        size = len(compact_json(items[idx])) + 1
        if page and used + size > budget:
            break
        if not page and size > budget:
            page.append(
                dict(
                    truncated_item_index=idx,
                    item_truncated=True,
                    preview=compact_json(items[idx])[: max(64, budget - 80)],
                )
            )
            idx += 1
            item_truncated = True
            break
        page.append(items[idx])
        used += size
        idx += 1
    has_more = idx < len(items)
    next_offset = idx if has_more else None
    out = dict(
        total_items=len(items),
        offset=offset,
        limit=limit,
        items=page,
        next_offset=next_offset,
        has_more=has_more,
        item_truncated=item_truncated,
        next_cmd=(f"--offset {next_offset} --max-chars {max_chars}" if has_more else None),
    )
    if not items:
        out["retrieval_diagnostics"] = "no matches"
        out["suggested_relaxations"] = ["drop page", "shorten query", "inspect tables"]
    if a.summary:
        out["summary"] = dict(matched=len(items), returned=len(page), input_doc=a.input_doc)
    print(bounded_json(out, max_chars, trim_list_keys=("items",)))
    TraceLogger(w).log(
        "repro_inspect",
        params={k: v for k, v in vars(a).items() if k != "work"},
        input_sha256=hashfile(w / INV),
        sha256=signature(out),
    )


if __name__ == "__main__":
    p = parser()
    for flag in ["params", "missing", "tables", "include-references", "summary"]:
        p.add_argument("--" + flag, action="store_true")
    p.add_argument("--paper", nargs="?", const="__ALL__", default=None)
    p.add_argument("--paper-search")
    p.add_argument("--paper-regex", "--regex")
    p.add_argument("--page", type=int)
    p.add_argument("--code")
    p.add_argument("--input-doc", choices=["task", "case"])
    p.add_argument("--max-chars", type=int, default=3500)
    p.add_argument("--offset", type=int, default=0)
    p.add_argument("--limit", type=int, default=20)
    sys.exit(run_cli(inspect, p.parse_args()))
