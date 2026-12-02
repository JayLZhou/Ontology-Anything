"""``ontology-anything`` command line.

With a coding agent (no API key -- the agent is the model):

    ontology-anything go <files or folders> -o out     # repeat until no task is left
    ontology-anything approve out --resolve C1=schedule
    ontology-anything gate out                         # the definition of done

With a model API:

    ontology-anything build <files or folders> -o out --llm openai
    ontology-anything approve out --accept-suggestions

Also: ``demo``, ``selftest``, ``setup``, ``doctor``, ``mcp``.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

from . import __version__
from . import llm as llm_mod
from . import workflow
from .review import ReviewError

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "procurement"  # source checkout


def _build_options(args) -> dict:
    return {key: getattr(args, key, None) for key in workflow.BUILD_OPTIONS}


def _loaded(project: dict) -> str:
    loaded = project["loaded"]
    return (f"loaded {loaded['documents']} documents, {loaded['tables']} tables"
            + (f", {loaded['tools']} tools" if loaded["tools"] else "")
            + (f", skipped {len(loaded['skipped'])}" if loaded["skipped"] else ""))


def _nothing_loaded(project: dict) -> bool:
    loaded = project["loaded"]
    if loaded["documents"] or loaded["tables"] or loaded["tools"]:
        return False
    print("error: no supported documents, tables or tool definitions found in the inputs", file=sys.stderr)
    for line in loaded["skipped"]:
        print(f"  skipped {line}", file=sys.stderr)
    return True


def cmd_build(args) -> int:
    out = Path(args.out)
    cache_dir = None if args.no_cache else Path(args.cache_dir or out / ".llm-cache")
    # `build` is stateless: options not given fall back to the defaults, not to an earlier run's
    options = {k: (workflow.DEFAULTS[k] if v is None else v) for k, v in _build_options(args).items()}
    try:
        draft, model, project = workflow.build_project(
            out, args.inputs, progress=lambda m: print(f"  {m}"), cache_dir=cache_dir, **options)
    except FileNotFoundError as exc:
        print(f"error: no such file or folder: {exc}", file=sys.stderr)
        return 1
    if _nothing_loaded(project):
        return 1
    print(_loaded(project))
    cache = model if isinstance(model, llm_mod.CachedLLM) else getattr(model, "inner", None)
    if isinstance(cache, llm_mod.CachedLLM):
        print(f"  model calls: {cache.misses} new, {cache.hits} answered from {cache.cache_dir}")
    print(f"wrote {out / 'review.md'}, {out / 'ontology.draft.yaml'}, {out / 'draft.json'}")
    if draft.pending:
        print(f"{len(draft.pending)} model answer(s) are missing -- run `ontology-anything go -o {out}`")
    if draft.conflicts:
        print(f"{len(draft.conflicts)} conflict(s) need a decision -- see review.md")
    return 0


def cmd_go(args) -> int:
    out = Path(args.out)
    try:
        state = workflow.go(out, args.inputs or None, accept_stale=args.accept_stale,
                            progress=None if args.json else (lambda m: print(f"  {m}")), **_build_options(args))
    except FileNotFoundError as exc:
        print(f"error: no such file or folder: {exc}", file=sys.stderr)
        return 1
    except ReviewError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(state, ensure_ascii=False, indent=2))
        return 0
    counts = state["counts"]
    print(f"draft: {counts['object_type']} object types, {counts['role']} roles, {counts['action']} actions, "
          f"{counts['rule']} rules, {counts['fact']} facts, {state['conflicts']} conflicts")
    print(f"stage: {state['stage']}")
    for task in state["tasks"]:
        print(f"  task {task['key']}\n    read  {task['task']}\n    write {task['answer']}")
    for key in state["stale"]:
        print(f"  stale: the material for {key} changed after it was answered")
    if "gate" in state:
        _print_gate(state["gate"])
    print(f"next: {state['next']}")
    return 0


def _print_gate(report: dict) -> None:
    for check in report["checks"]:
        mark = "pass" if check["ok"] else ("skip" if check.get("skipped") else "FAIL")
        print(f"  [{mark}] {check['name']}" + (f" ({check['skipped']})" if check.get("skipped") else ""))
        for problem in check["problems"]:
            print(f"         {problem}")


def cmd_gate(args) -> int:
    report = workflow.run_gate(args.out)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _print_gate(report)
        print("gate: " + ("PASSED" if report["passed"] else "not passed"))
    return 0 if report["passed"] else 2


def _parse_resolutions(pairs: list[str] | None) -> dict[str, str]:
    out = {}
    for pair in pairs or []:
        if "=" not in pair:
            raise SystemExit(f"--resolve expects ID=choice, got {pair!r}")
        key, value = pair.split("=", 1)
        out[key.strip()] = value.strip()
    return out


def cmd_approve(args) -> int:
    out = Path(args.out)
    try:
        onto, _seed, log = workflow.approve_project(
            out,
            resolve=_parse_resolutions(args.resolve),
            accept_suggestions=args.accept_suggestions,
            drop=args.drop,
            include_unverified=True if args.include_unverified else None,
            reset=getattr(args, "reset", False),
        )
    except ReviewError as exc:
        missing = "no draft.json" in str(exc)
        print(f"error: {exc}" if missing else f"not approved: {exc}", file=sys.stderr)
        return 1 if missing else 2
    for line in log:
        print(f"  {line}")
    rules = sum(len(a["rules"]) for a in onto["action_types"].values())
    print(f"approved: {len(onto['object_types'])} object types, {len(onto['action_types'])} actions, {rules} rules")
    print(f"next: ontology-anything gate {out}")
    return 0


def cmd_selftest(args) -> int:
    cases = workflow.selftest()
    for case in cases:
        print(f"  [{'ok' if case['ok'] else 'FAIL'}] {case['name']}: {case['got']}"
              + ("" if case["ok"] else f" -- expected: {case['expected']}"))
    bad = sum(1 for c in cases if not c["ok"])
    print(f"selftest: {len(cases) - bad} of {len(cases)} behaved as they must")
    return 1 if bad else 0


def cmd_setup(args) -> int:
    from . import agents

    for line in agents.setup(Path(args.dir), global_=args.global_):
        print(f"  {line}")
    print("restart your agent, then ask it to: build an ontology from <your folder> with ontology-anything")
    return 0


def cmd_doctor(args) -> int:
    from . import agents

    problems = 0
    for ok, name, detail in agents.doctor(Path(args.dir)):
        print(f"  [{'ok' if ok else ' ! '}] {name}: {detail}")
        problems += 0 if ok else 1
    print("doctor: everything needed is in place" if not problems else f"doctor: {problems} item(s) to look at")
    return 0


def cmd_mcp(args) -> int:
    from .mcp_server import serve

    serve()
    return 0


def cmd_demo(args) -> int:
    from nano_onto import Actor, Engine, Ontology, Store

    if not (EXAMPLE / "cassette.json").exists():
        print(f"error: the demo needs the examples/ folder of a source checkout (looked in {EXAMPLE});\n"
              "       git clone the repository and `pip install -e .` there", file=sys.stderr)
        return 1
    work = Path(args.out or tempfile.mkdtemp(prefix="ontology-anything-demo-"))
    approve_args = dict(out=str(work), resolve=None, accept_suggestions=False, drop=None,
                        include_unverified=False, reset=False)
    print(f"== 1. build from {EXAMPLE / 'docs'} and {EXAMPLE / 'data'} (recorded LLM answers)")
    rc = cmd_build(argparse.Namespace(
        inputs=[str(EXAMPLE / "docs"), str(EXAMPLE / "data")], out=str(work), parser="builtin",
        chunk_size=6000, doc_tables="auto", workers=1, skip_irrelevant=False, cache_dir=None, no_cache=True,
        llm=f"replay:{EXAMPLE / 'cassette.json'}", model=None, name="procurement", today=args.today,
    ))
    if rc:
        return rc
    print("\n== 2. approve without resolving conflicts (expected to stop)")
    sys.stdout.flush()
    cmd_approve(argparse.Namespace(**{**approve_args, "reset": True}))
    sys.stderr.flush()
    print("\n== 3. approve with the suggested resolutions")
    rc = cmd_approve(argparse.Namespace(**{**approve_args, "accept_suggestions": True}))
    if rc:
        return rc
    print("\n== 4. run the result with nano-onto")
    engine = Engine(Ontology.load(work / "ontology.yaml"), Store())
    engine.load_seed(json.loads((work / "seed.json").read_text(encoding="utf-8")))
    alice = Actor("alice", "employee")
    for today in ("2026-11-24", "2026-12-02"):
        os.environ["NANO_ONTO_TODAY"] = today
        res = engine.explain("submit_purchase_order",
                             {"title": "服务器", "amount": 40000, "supplier": "S-002"}, alice)
        print(f"  {today}: 40000 元采购 -> {res.status} {res.required_approvals}")
    os.environ.pop("NANO_ONTO_TODAY", None)
    res = engine.explain("submit_purchase_order", {"title": "电容", "amount": 3000, "supplier": "S-003"}, alice)
    print(f"  向 S-003（通知里拉黑的供应商）采购 -> {'; '.join(res.messages) or res.status}")

    print("\n== 5. gate: is it done? (expected to refuse: two items were left out without a decision)")
    shutil.copyfile(EXAMPLE / "scenarios.yaml", work / "scenarios.yaml")
    cmd_gate(argparse.Namespace(out=str(work), json=False))
    print("\n== 6. drop the two bad rules on purpose, then gate again")
    rc = cmd_approve(argparse.Namespace(**{**approve_args, "drop": ["rule:warn_rating_c",
                                                                    "rule:no_purchase_from_suspended"]}))
    rc = rc or cmd_gate(argparse.Namespace(out=str(work), json=False))
    print(f"\noutputs in {work}: review.md, ontology.yaml, seed.json, scenarios.yaml, gate.json")
    return rc


def load_dotenv(path: str | Path = ".env") -> list[str]:
    """Read KEY=VALUE lines from ``path`` into the environment; real environment variables win."""
    path = Path(path)
    if not path.is_file():
        return []
    loaded = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.removeprefix("export ").split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        if key and key not in os.environ:
            os.environ[key] = value
            loaded.append(key)
    return loaded


def _add_build_options(p: argparse.ArgumentParser, llm_default: str | None, llm_help: str) -> None:
    p.add_argument("--llm", default=llm_default, help=llm_help)
    p.add_argument("--model", help="model name (default $OA_MODEL)")
    p.add_argument("--parser", choices=["builtin", "docling"], help="how PDF/DOCX/PPTX are read (default builtin)")
    p.add_argument("--name", help="name of the ontology (default: ontology)")
    p.add_argument("--today", help="YYYY-MM-DD used to judge effective dates (default: today)")
    p.add_argument("--workers", type=int, help="extraction calls (or agent tasks) issued at a time (default 1, or $OA_WORKERS)")
    p.add_argument("--chunk-size", type=int, help="characters per document chunk (default 6000)")
    p.add_argument("--skip-irrelevant", action="store_true", default=None,
                   help="do not send chunks without any rule-like wording to the model")
    p.add_argument("--doc-tables", choices=["auto", "all", "off"],
                   help="tables inside documents that also become data: those with an id column (auto), all, or none")


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    parser = argparse.ArgumentParser(prog="ontology-anything",
                                     description="Documents, tables and tool definitions -> executable ontology")
    parser.add_argument("--version", action="version", version=f"ontology-anything {__version__}")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("go", help="one turn of the agent loop: build as far as the answers allow, say what is next")
    p.add_argument("inputs", nargs="*", help="files and folders (only needed the first time)")
    p.add_argument("-o", "--out", default="onto-out")
    _add_build_options(p, None, "agent (default: your coding agent answers) | openai | replay:<file> | record:<file> | none")
    p.add_argument("--json", action="store_true", help="print the state as JSON")
    p.add_argument("--accept-stale", action="store_true",
                   help="you re-read the answers listed as stale and they still hold")
    p.set_defaults(func=cmd_go)

    p = sub.add_parser("gate", help="the definition of done; exit code 0 only when every check passes")
    p.add_argument("out", nargs="?", default="onto-out")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_gate)

    p = sub.add_parser("build", help="build a draft with a model API (or a recording) in one pass")
    p.add_argument("inputs", nargs="+")
    p.add_argument("-o", "--out", default="onto-out")
    _add_build_options(p, None, "openai | replay:<cassette.json> | record:<cassette.json> | none | agent")
    p.add_argument("--cache-dir", help="where model answers are cached (default <out>/.llm-cache)")
    p.add_argument("--no-cache", action="store_true", help="always call the model, even for prompts seen before")
    p.set_defaults(func=cmd_build)

    p = sub.add_parser("approve", help="record decisions and write ontology.yaml + seed.json")
    p.add_argument("out", nargs="?", default="onto-out")
    p.add_argument("--resolve", action="append", help="CONFLICT=keep:<rule id> | schedule | suggested")
    p.add_argument("--accept-suggestions", action="store_true")
    p.add_argument("--drop", action="append", help="item id to leave out, e.g. rule:foo or fact:2")
    p.add_argument("--include-unverified", action="store_true")
    p.add_argument("--reset", action="store_true", help="forget decisions made by earlier `approve` runs")
    p.set_defaults(func=cmd_approve)

    p = sub.add_parser("selftest", help="plant broken ontologies in a scratch folder and check each is refused")
    p.set_defaults(func=cmd_selftest)

    p = sub.add_parser("setup", help="install the skill and the MCP server entry for coding agents")
    p.add_argument("dir", nargs="?", default=".", help="project folder (default: here)")
    p.add_argument("--global", dest="global_", action="store_true", help="install the skill in your home folder instead")
    p.set_defaults(func=cmd_setup)

    p = sub.add_parser("doctor", help="check the installation and say how to fix what is missing")
    p.add_argument("dir", nargs="?", default=".")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("mcp", help="run the MCP server (stdio)")
    p.set_defaults(func=cmd_mcp)

    p = sub.add_parser("demo", help="run the bundled procurement example end to end")
    p.add_argument("--out", help="output folder (default: a temp folder)")
    p.add_argument("--today", default="2026-11-24")
    p.set_defaults(func=cmd_demo)

    args = parser.parse_args(argv)
    if args.cmd in ("build", "go"):
        if args.cmd == "build" and args.llm is None:
            args.llm = os.environ.get("OA_LLM", "openai")
        if args.workers is None and os.environ.get("OA_WORKERS"):
            args.workers = int(os.environ["OA_WORKERS"])
    try:
        return args.func(args)
    except llm_mod.LLMError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
