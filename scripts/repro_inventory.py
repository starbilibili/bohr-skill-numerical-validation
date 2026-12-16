"""Read-only inventory. Never import an input module."""

import ast
import json
import math
import operator
import os
import re
import sys
from pathlib import Path

from common import (
    BODY_HEADING,
    INV,
    TraceLogger,
    arr,
    decode_text,
    digest,
    dump,
    extract_pdf,
    get_contract,
    hashfile,
    lines,
    load,
    obj,
    parse_structured_doc,
    parser,
    run_cli,
    set_status,
    write,
)

SKIP = set("rubric criteria weights output_contract examples schema gold scoring evaluation".split())
PAPER = "paper_or_supplement"
DATA = "dataset_or_baseline_table"
METHOD = "candidate_method"


def facts(d, key="case"):
    if isinstance(d, dict):
        for k, v in d.items():
            if k.lower() not in SKIP:
                yield from facts(v, key + "." + k)
    elif isinstance(d, list):
        for i, v in enumerate(d):
            yield from facts(v, key + "." + str(i))
    elif isinstance(d, str):
        yield key, d


ARITHMETIC = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
    ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod, ast.Pow: operator.pow,
}


def arithmetic(node, depth=0):
    if depth > 32:
        raise ValueError("expression too deep")
    if isinstance(node, ast.Constant):
        value = node.value
    elif isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        operand = arithmetic(node.operand, depth + 1)
        value = -operand if isinstance(node.op, ast.USub) else operand
    elif isinstance(node, ast.BinOp) and type(node.op) in ARITHMETIC:
        left = arithmetic(node.left, depth + 1)
        right = arithmetic(node.right, depth + 1)
        if isinstance(node.op, ast.Pow) and abs(right) > 1024:
            raise ValueError("exponent too large")
        value = ARITHMETIC[type(node.op)](left, right)
    else:
        raise ValueError("not constant arithmetic")
    if type(value) is int and value.bit_length() <= 4096:
        return value
    if type(value) is float and math.isfinite(value):
        return value
    raise ValueError("unsupported numeric constant")


def defaults(text):
    tree = ast.parse(text)
    result = []
    entries = []
    constants = {}

    def add(name, n, kind):
        if not n:
            return
        try:
            val = arithmetic(n) if isinstance(n, (ast.BinOp, ast.UnaryOp)) else ast.literal_eval(n)
            dump(val)
        except Exception:
            val = constants.get(ast.unparse(n), ast.unparse(n))
        result.append(dict(name=name, value=val, line=n.lineno, kind=kind))
        if kind == "constant":
            constants[name] = val

    for node in tree.body:
        for x in node.body if isinstance(node, ast.ClassDef) else [node]:
            if isinstance(x, (ast.Assign, ast.AnnAssign)):
                for t in x.targets if isinstance(x, ast.Assign) else [x.target]:
                    add(ast.unparse(t), x.value, "constant" if x is node else "field")
    returns = {id(x.value) for x in ast.walk(tree) if isinstance(x, ast.Return)}
    for n in ast.walk(tree):
        if isinstance(n, ast.FunctionDef):
            a = n.args
            entries.append(dict(function=n.name, line=n.lineno, signature=ast.unparse(a)))
            for key, val in zip(reversed(a.posonlyargs + a.args), reversed(a.defaults)):
                add(key.arg, val, "signature")
            for key, val in zip(a.kwonlyargs, a.kw_defaults):
                add(key.arg, val, "signature")
        if isinstance(n, ast.Dict) and id(n) not in returns:
            for k, v in zip(n.keys, n.values):
                if isinstance(k, ast.Constant):
                    add(str(k.value), v, "dict")
        if isinstance(n, ast.Call) and n.args:
            f = ast.unparse(n.func).split(".")[-1]
            if f in ("seed", "manual_seed", "default_rng"):
                add("seed", n.args[0], "seed")
            if f == "add_argument":
                flag = next(
                    (
                        x.value
                        for x in n.args
                        if isinstance(x, ast.Constant) and str(x.value).startswith("--")
                    ),
                    ast.unparse(n.args[0]).strip("'"),
                )
                entries.append(dict(cli=flag, line=n.lineno))
                for kw in n.keywords:
                    if kw.arg == "default":
                        add(str(flag).lstrip("-").replace("-", "_"), kw.value, "cli")
    return dict(defaults=result, entrypoints=entries)


def chunks_for(rel, kind, pages):
    refs = Path(rel).suffix in (".ris", ".bib", ".nbib")
    section = "body"
    para = 0
    for page, ls in pages:
        blank = True
        for line, s in enumerate(ls, 1):
            t = s.strip().strip("#* ").rstrip(":：")
            if not t:
                blank = True
                continue
            if blank:
                para += 1
            blank = False
            if re.fullmatch(r"(?:[\d.IVX ]+)?(?:References|Bibliography|Works Cited|参考文献)", t, re.I):
                refs = True
                section = t
            elif (
                len(t) <= 80
                and not re.search(r"[.。]$|https?://|doi|10\.\d{4}|(?:19|20)\d{2}", t, re.I)
                and (
                    BODY_HEADING.fullmatch(t) or re.fullmatch(r"(?:Appendix [A-Z]|附录\w?)\s+[^.,]+", t)
                )
            ):
                refs = False
                section = t
            elif not refs and s.startswith("#"):
                section = t
            yield dict(
                path=rel,
                kind=kind,
                page=page,
                line=line,
                paragraph=para,
                section=section,
                text=s,
                in_references=refs,
                anchor=f"{rel}:p{page}:l{line}",
            )


def classify(p, rel, decl):
    ext = p.suffix.lower()
    if (
        rel in decl
        or ext == ".py"
        and not re.search(r"(^|/)(tests?/|test_|setup\.py|conftest\.py)|_test\.py$", rel)
    ):
        return METHOD
    if re.match(r"requirements|environment|pyproject|setup\.cfg|licen[sc]e|pipfile", p.name, re.I):
        return "env_or_license_manifest"
    if (
        ext in (".csv", ".tsv", ".json", ".jsonl", ".npy", ".npz", ".dat", ".parquet")
        or ext == ".txt"
        and re.search("data|baseline|grid", rel, re.I)
    ):
        return DATA
    if ext in ".md .markdown .txt .pdf .docx .tex .html .htm .xml .bib .ris .nbib .yaml .yml".split():
        return PAPER
    return "noise"


def scan(root, exclude, block, notes):
    def bad(e):
        block.append(str(e))

    for base, dirs, files in os.walk(root, onerror=bad, followlinks=False):
        for name in sorted(files + dirs):
            p = Path(base) / name
            rel = p.relative_to(root).as_posix()
            m = p.lstat().st_mode
            if rel in exclude or p.is_symlink() or not (m & 0o444) or name in dirs and not (m & 0o111):
                if name in dirs:
                    dirs.remove(name)
                (notes if rel in exclude else block).append("excluded or inaccessible " + rel)
            elif name in files and p.is_file():
                yield rel, p, m & 0o777
        dirs.sort()


def boundaries(source, assets):
    present = {a["path"] for a in assets}
    missing = {}
    synth = False
    for anchor, s in source:
        synth |= bool(re.search(r"synthetic|合成", s, re.I))
        for kind, pat in [
            (
                "repository",
                r"https?://(?:www\.)?(?:github|gitlab|bitbucket)\.[^\s,，)]+|(?:commit|revision)[:= ]+[0-9a-f]{7,40}|原作者仓库|original (?:author )?(?:repo|code)\w*",
            ),
            (
                "dataset",
                r"(?:原始|真实)(?:物理)?(?:实验|试验)?数据集?|(?:original|raw|physical)(?: physical)?(?: experiment(?:al)?)? data(?:set)?|(?:full\s*)?PMLB",
            ),
            ("evaluation", r"专有评[价测]脚本|proprietary evaluation script"),
            ("asset", r"[\w./-]+\.(?:py|csv|tsv|npz|npy|dat|zip|json|pdf)\b"),
        ]:
            for hit in re.findall(pat, s, re.I):
                if (
                    hit in present
                    or hit in ("case.json", "result.json", "task.md", "tool_trace.json")
                    or any(x.endswith("/" + hit) for x in present)
                ):
                    continue
                missing.setdefault(
                    hit,
                    dict(
                        item_id=f"D{len(missing) + 1:02}",
                        item_type=kind,
                        name_or_ref=hit,
                        declared_in_anchor=anchor,
                        declared_quote=s,
                        status="missing_in_input",
                        impact_on_reproducibility="Unverified original asset. Limit inference to supplied inputs.",
                    ),
                )
    boundary = dict(
        provenance_class="synthetic_package_trial" if synth else "partial_repo_plus_paper",
        is_original_author_code=False,
        is_physical_experiment=False,
        is_full_pmlb_benchmark=False,
        forbidden_overclaims=[
            "original_author_code_reproduction",
            "physical_experiment_reproduction",
            "full_pmlb_reproduction",
        ],
    )
    return list(missing.values()), boundary


def inventory(a):
    w = a.work
    root = a.input.resolve()
    if a.case.is_symlink() or not (a.case.stat().st_mode & 0o444):
        raise ValueError("inaccessible case")
    case = obj(load(a.case))
    task = a.task or root / "task.md"
    early = dict(case_id=case.get("case_id"), status="partial", uncertainty=["Inventory in progress"])
    write(a.output / "result.json", early)
    declared = list(facts(case))
    methods = {
        s
        for k, s in declared
        if re.search(r"\.(methods|candidate_methods|implementations|scripts|solvers|models)\.", k)
        and s.endswith(".py")
    }
    block = []
    notes = []
    assets = []
    chunks = []
    digest_rows = []

    def add(rel, kind, data):
        chunks.extend(chunks_for(rel, kind, data["pages"]))

    if task.is_symlink() or task.exists() and not (task.stat().st_mode & 0o444):
        block.append("inaccessible task")
    elif task.is_file():
        add("task.md", "task", parse_structured_doc(task, task.read_bytes()))
    add("case.json", "case", dict(pages=[(1, [k + " " + s for k, s in declared])]))
    for rel, p, bits in scan(root, arr(a.exclude), block, notes):
        if p.resolve() in (a.case.resolve(), task.resolve()):
            continue
        kind = classify(p, rel, methods)
        item = dict(
            asset_id=rel + "@" + digest(rel.encode())[:8],
            path=rel,
            kind=kind,
            declared_method=rel in methods,
            mode=bits,
            sha256=None,
            status="ok",
        )
        assets.append(item)
        if any(Path(x["path"]).name == p.name for x in assets[:-1]):
            notes.append("same name " + rel)
        try:
            item["sha256"] = hashfile(p)
            if kind == "noise":
                notes.append("ignored " + rel)
                item["status"] = "ignored"
            elif p.suffix.lower() in (".npz", ".npy", ".parquet", ".dat"):
                item["status"] = "hash_only"
            else:
                d = (
                    extract_pdf(p, a.stdlib_only)
                    if p.suffix.lower() == ".pdf"
                    else parse_structured_doc(p, p.read_bytes())
                )
                item.update(
                    status=d["status"],
                    encoding=d["extractor"],
                    metadata=d["metadata"],
                    issues=d["issues"],
                )
                if kind == METHOD:
                    item.update(defaults(decode_text(p.read_bytes())[0]))
                add(rel, kind, d)
                if kind == DATA:
                    item["preview"] = d["pages"][0][1][:5]
                if item["status"] != "ok":
                    block.append(rel + " " + item["status"])
                elif "partial_glyph_loss" in d["issues"]:
                    notes.append(rel + " partial_glyph_loss")
        except Exception as e:
            item.update(status="unreadable", error=str(e))
            block.append(rel + " " + str(e))
        digest_rows.append(
            "- "
            + item["asset_id"]
            + " "
            + kind
            + " "
            + json.dumps(
                {
                    k: v
                    for k, v in item.items()
                    if k in ("preview", "defaults", "entrypoints", "status", "metadata")
                },
                ensure_ascii=False,
            )[:1500]
        )
    source = [
        (c["anchor"], c["text"])
        for c in chunks
        if not c["in_references"] and c["kind"] in (PAPER, "case", "task")
    ]
    missing, boundary = boundaries(source, assets)
    for rel in sorted(methods - {a["path"] for a in assets}):
        block.append("missing candidate " + rel)
    write(w / "chunks.jsonl", lines(chunks))
    inv = dict(
        case_id=case.get("case_id"),
        case_path=str(a.case.resolve()),
        task_path=str(task.resolve()),
        input=str(root),
        case_sha256=hashfile(a.case),
        task_sha256=hashfile(task)
        if task.is_file() and not task.is_symlink() and task.stat().st_mode & 0o444
        else None,
        assets=assets,
        exclude=arr(a.exclude),
        chunks_sha256=hashfile(w / "chunks.jsonl"),
        missing_declared_items=missing,
        provenance_and_scope_boundary=boundary,
        blocking_issues=block,
        advisory_issues=notes,
    )
    write(w / INV, inv)
    write(
        w / "inventory_digest.md",
        "\n".join(["# Inventory", *digest_rows, dump(boundary), dump(missing), *block, *notes]),
    )
    early.update(
        inventory_summary=assets,
        missing_declared_items=missing,
        provenance_and_scope_boundary=boundary,
        uncertainty=["Pending verification", *block, *notes],
    )
    set_status(early, get_contract(case, notes), True)
    write(a.output / "result.json", early)
    TraceLogger(w).log("repro_inventory", input_sha256=inv["case_sha256"], sha256=hashfile(w / INV))
    print(len(assets), "assets", len(missing), "missing", block)


if __name__ == "__main__":
    p = parser(True)
    p.add_argument("--input", type=Path, required=True)
    p.add_argument("--task", type=Path)
    p.add_argument("--exclude", nargs="+")
    p.add_argument("--stdlib-only", action="store_true")
    sys.exit(run_cli(inventory, p.parse_args()))
