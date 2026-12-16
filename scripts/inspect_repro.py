import re
import sys

from common import (
    INV,
    MISSING,
    TraceLogger,
    dump,
    hashfile,
    load,
    parser,
    readlines,
    run_cli,
    signature,
)


def inspect(a):
    w = a.work
    inv = load(w / INV)
    found = []
    if a.missing:
        found += inv[MISSING]
    if a.params:
        found += [x for x in inv["assets"] if "defaults" in x]
    if not (a.params or a.missing) or a.tables or a.code or a.paper_search or a.paper_regex:
        for c in readlines(w / "chunks.jsonl"):
            if c["in_references"] and not a.include_references:
                continue
            if a.code:
                if c["path"] != a.code.split("@")[0]:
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
    out = found or dict(
        retrieval_diagnostics="no matches",
        suggested_relaxations=["drop page", "shorten query", "inspect tables"],
    )
    print(dump(out))
    TraceLogger(w).log(
        "repro_inspect",
        params={k: v for k, v in vars(a).items() if k != "work"},
        input_sha256=hashfile(w / INV),
        sha256=signature(out),
    )


if __name__ == "__main__":
    p = parser()
    for flag in ["params", "missing", "tables", "include-references"]:
        p.add_argument("--" + flag, action="store_true")
    p.add_argument("--paper-search")
    p.add_argument("--paper-regex", "--regex")
    p.add_argument("--page", type=int)
    p.add_argument("--code")
    sys.exit(run_cli(inspect, p.parse_args()))
