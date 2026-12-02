"""The agent-driven workflow: ``go`` until ``gate`` passes.

``go`` runs the pipeline with *your coding agent as the model*. Each model call
becomes a task file with the full prompt; the agent writes the answer as a JSON
file and runs ``go`` again. No API key is involved, and everything the agent
writes goes through the same checks as any other model's output.

``gate`` is the definition of done. It passes only when

* no model answer is missing and the inputs have not changed since the build,
* every conflict has a decision and the result compiles,
* nothing was left out silently: every invalid or unverified item was either
  fixed or dropped on purpose,
* the approved files on disk are exactly what those decisions produce,
* every scenario in ``scenarios.yaml`` behaves as it says, and every approved
  rule fires in at least one of them.

``selftest`` plants broken ontologies in a scratch folder and checks that each
one is refused.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Callable

import yaml

from . import llm as llm_mod
from .documents import load_corpus
from .llm import LLMError, PendingAnswer
from .pipeline import Draft, _compile_errors, build, save
from .review import ReviewError, approve, render_review

STATUS_NAMES = {"allowed": "executed", "needs_approval": "pending_approval", "denied": "denied"}
_FRIENDLY = {v: k for k, v in STATUS_NAMES.items()}

BUILD_OPTIONS = ("name", "llm", "model", "parser", "chunk_size", "doc_tables", "workers", "skip_irrelevant", "today")
DEFAULTS: dict[str, Any] = {
    "name": "ontology", "llm": "agent", "model": None, "parser": "builtin", "chunk_size": 6000,
    "doc_tables": "auto", "workers": 1, "skip_irrelevant": False, "today": None,
}


# ------------------------------------------------------------ agent as model


def slug(key: str) -> str:
    """``extract:docs/policy.md#0`` -> ``extract__docs_policy.md__0`` (a safe file name)."""
    return re.sub(r"[^\w.\-]+", "_", key.replace(":", "__").replace("#", "__"), flags=re.UNICODE).strip("_")


class AgentLLM:
    """Answers come from files the coding agent writes into ``<out>/answers``."""

    identity = "agent"

    def __init__(self, out: str | Path):
        self.out = Path(out)
        self.answers = self.out / "answers"
        self.tasks = self.out / "tasks"
        self.pending: list[dict[str, str]] = []
        self.stale: list[str] = []
        self._current: dict[str, str] = {}
        self._prompts_file = self.answers / ".prompts.json"
        try:
            self._prompts: dict[str, str] = json.loads(self._prompts_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self._prompts = {}

    def complete(self, key: str, system: str, user: str) -> str:
        answer = self.answers / f"{slug(key)}.json"
        task = self.tasks / f"{slug(key)}.md"
        digest = hashlib.sha256(f"{system}\x00{user}".encode("utf-8")).hexdigest()[:16]
        self._current[key] = digest
        if answer.is_file() and answer.read_text(encoding="utf-8-sig").strip():
            if self._prompts.setdefault(key, digest) != digest:
                self.stale.append(key)  # written for an earlier version of this prompt
            self._write_task(task, key, system, user, answer)
            return answer.read_text(encoding="utf-8-sig")
        self._write_task(task, key, system, user, answer)
        self._prompts.pop(key, None)
        self.pending.append({"key": key, "task": str(task), "answer": str(answer)})
        raise PendingAnswer(f"{key}: waiting for {answer}")

    def _write_task(self, task: Path, key: str, system: str, user: str, answer: Path) -> None:
        task.parent.mkdir(parents=True, exist_ok=True)
        task.write_text(
            f"# Task `{key}`\n\n"
            f"You are the model for this step. Read the instructions and the material below, then write\n"
            f"your answer -- **one JSON object, nothing else** -- to:\n\n"
            f"    {answer}\n\n"
            f"Every `quote` must be copied character for character from the document shown here; it is\n"
            f"checked against the source, and rules are compiled against the schema. Do not invent\n"
            f"property names: use only those listed under \"Schema\".\n\n"
            f"## Instructions\n\n{system}\n\n## Material\n\n{user}\n",
            encoding="utf-8",
        )

    def remember(self) -> None:
        self.answers.mkdir(parents=True, exist_ok=True)
        self._prompts_file.write_text(json.dumps(self._prompts, ensure_ascii=False, indent=2), encoding="utf-8")

    def accept(self, keys: list[str]) -> None:
        """Mark answers as reviewed against the current prompt."""
        for key in keys:
            if key in self._current:
                self._prompts[key] = self._current[key]


# ------------------------------------------------------------- project state


def load_project(out: str | Path) -> dict[str, Any]:
    try:
        return json.loads((Path(out) / "project.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def fingerprint(inputs: list[str], exclude: Path | None = None) -> dict[str, str]:
    """sha256 of every input file, so ``gate`` can tell when the sources moved on."""
    prints: dict[str, str] = {}
    exclude = exclude.resolve() if exclude else None
    for item in inputs:
        root = Path(item)
        files = sorted(x for x in root.rglob("*") if x.is_file()) if root.is_dir() else [root]
        for path in files:
            if any(part.startswith(".") for part in path.relative_to(root).parts if root.is_dir()):
                continue
            if exclude and (path.resolve() == exclude or exclude in path.resolve().parents):
                continue
            if path.is_file():
                prints[str(path.resolve())] = hashlib.sha256(path.read_bytes()).hexdigest()
    return prints


def write_outputs(draft: Draft, out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    save(draft, out / "draft.json")
    (out / "ontology.draft.yaml").write_text(
        yaml.safe_dump(draft.ontology, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    (out / "review.md").write_text(render_review(draft), encoding="utf-8")


def build_project(
    out: str | Path,
    inputs: list[str] | None = None,
    progress: Callable[[str], None] | None = None,
    cache_dir: str | Path | None = None,
    **options: Any,
) -> tuple[Draft, Any, dict[str, Any]]:
    """Build (or rebuild) the draft in ``out``; remembers inputs and options in ``project.json``."""
    out = Path(out)
    project = {**DEFAULTS, **load_project(out)}
    if inputs:
        missing = [i for i in inputs if not Path(i).exists()]
        if missing:
            raise FileNotFoundError(missing[0])
        project["inputs"] = [str(Path(i).resolve()) for i in inputs]
    if not project.get("inputs"):
        raise ReviewError(f"no inputs: run `ontology-anything go <files or folders> -o {out}` first")
    for key in BUILD_OPTIONS:
        if options.get(key) is not None:
            project[key] = options[key]

    corpus = load_corpus(project["inputs"], parser=project["parser"], window=project["chunk_size"],
                         doc_tables=project["doc_tables"], exclude=out)
    spec = project["llm"]
    if spec == "none":
        model: Any = None
    elif spec == "agent":
        model = AgentLLM(out)
    else:
        model = llm_mod.from_spec(spec, project["model"], cache_dir=cache_dir)
    draft = build(corpus, model, name=project["name"], progress=progress, today=project["today"],
                  workers=project["workers"], skip_irrelevant=project["skip_irrelevant"])
    write_outputs(draft, out)
    if isinstance(model, AgentLLM):
        model.remember()
    project["fingerprints"] = fingerprint(project["inputs"], exclude=out)
    project["loaded"] = {"documents": len(corpus.documents), "tables": len(corpus.tables),
                         "tools": len(corpus.tools), "skipped": list(corpus.skipped)}
    (out / "project.json").write_text(json.dumps(project, ensure_ascii=False, indent=2), encoding="utf-8")
    return draft, model, project


# ----------------------------------------------------------------- decisions


def load_decisions(out: str | Path) -> dict[str, Any]:
    try:
        data = json.loads((Path(out) / "decisions.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    return {"resolutions": dict(data.get("resolutions") or {}), "drop": list(data.get("drop") or []),
            "include_unverified": bool(data.get("include_unverified"))}


def _applicable(draft: Draft, decisions: dict[str, Any]) -> dict[str, Any]:
    """Stored decisions that still refer to this draft.

    Conflict ids are positional, so a stored choice is only reused when the
    conflict with that id still involves the same rules.
    """
    conflicts = {c["id"]: c for c in draft.conflicts}
    resolutions = {
        cid: entry["choice"] for cid, entry in decisions["resolutions"].items()
        if isinstance(entry, dict) and cid in conflicts and sorted(conflicts[cid]["rules"]) == sorted(entry.get("rules", []))
    }
    return {"resolutions": resolutions, "drop": [d for d in decisions["drop"] if d in draft.items],
            "include_unverified": decisions["include_unverified"]}


def approve_project(
    out: str | Path,
    resolve: dict[str, str] | None = None,
    accept_suggestions: bool = False,
    drop: list[str] | None = None,
    include_unverified: bool | None = None,
    reset: bool = False,
) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
    """Apply decisions (new ones on top of earlier ones), write the approved files and remember them."""
    out = Path(out)
    draft = load_draft(out)
    stored = {"resolutions": {}, "drop": [], "include_unverified": False} if reset else load_decisions(out)
    current = _applicable(draft, stored)
    log: list[str] = []
    if current["resolutions"] or current["drop"] or current["include_unverified"]:
        kept = [f"{c}={v}" for c, v in current["resolutions"].items()] + [f"drop {d}" for d in current["drop"]]
        kept += ["include unverified"] if current["include_unverified"] else []
        log.append("reusing earlier decisions: " + ", ".join(kept) + "  (--reset to start over)")
    conflicts = {c["id"]: c for c in draft.conflicts}
    resolutions = {**current["resolutions"], **(resolve or {})}
    for cid, choice in list(resolutions.items()):
        if choice == "suggested" and cid in conflicts:
            resolutions[cid] = conflicts[cid].get("suggestion") or "suggested"
    if accept_suggestions:
        for cid, conflict in conflicts.items():
            if cid not in resolutions and conflict.get("suggestion"):
                resolutions[cid] = conflict["suggestion"]
    drops = list(dict.fromkeys(current["drop"] + list(drop or [])))
    unverified = current["include_unverified"] if include_unverified is None else include_unverified

    onto, seed, approval_log = approve(draft, resolutions=resolutions, drop=drops, include_unverified=unverified)
    log += approval_log
    (out / "ontology.yaml").write_text(yaml.safe_dump(onto, allow_unicode=True, sort_keys=False), encoding="utf-8")
    (out / "seed.json").write_text(json.dumps(seed, ensure_ascii=False, indent=2), encoding="utf-8")
    (out / "approval.log").write_text("\n".join(log) + "\n", encoding="utf-8")
    decisions = {
        "resolutions": {cid: {"choice": choice, "rules": conflicts[cid]["rules"]}
                        for cid, choice in resolutions.items() if cid in conflicts},
        "drop": drops,
        "include_unverified": unverified,
    }
    (out / "decisions.json").write_text(json.dumps(decisions, ensure_ascii=False, indent=2), encoding="utf-8")
    return onto, seed, log


def load_draft(out: str | Path) -> Draft:
    path = Path(out) / "draft.json"
    if not path.is_file():
        raise ReviewError(f"no draft.json in {out}; run `ontology-anything go <inputs> -o {out}` first")
    return Draft.from_dict(json.loads(path.read_text(encoding="utf-8")))


# ----------------------------------------------------------------- scenarios


def load_scenarios(path: str | Path) -> list[dict[str, Any]]:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or []
    if isinstance(data, dict):
        data = data.get("scenarios") or []
    if not isinstance(data, list) or not all(isinstance(s, dict) for s in data):
        raise ReviewError(f"{path}: expected a list of scenarios")
    return data


def run_scenarios(onto: dict[str, Any], seed: dict[str, Any], scenarios: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Dry-run each scenario with nano-onto; returns one result per scenario with what differed."""
    from nano_onto import Actor, Engine, Ontology, Store

    engine = Engine(Ontology.from_dict(onto), Store())
    engine.load_seed(seed)
    results = []
    previous = os.environ.get("NANO_ONTO_TODAY")
    try:
        for index, scenario in enumerate(scenarios, 1):
            name = str(scenario.get("name") or f"scenario {index}")
            expect = scenario.get("expect") if isinstance(scenario.get("expect"), dict) else {}
            problems: list[str] = []
            fired: list[str] = []
            action = scenario.get("action")
            if not isinstance(action, str) or "status" not in expect:
                problems.append("needs `action` and `expect.status`")
            else:
                today = scenario.get("today")
                if today is not None:
                    os.environ["NANO_ONTO_TODAY"] = str(today)[:10]
                else:
                    os.environ.pop("NANO_ONTO_TODAY", None)
                    if previous is not None:
                        os.environ["NANO_ONTO_TODAY"] = previous
                actor = Actor(str(scenario.get("actor") or "someone"), str(scenario.get("role") or ""))
                params = scenario.get("params") if isinstance(scenario.get("params"), dict) else {}
                try:
                    result = engine.explain(action, params, actor)
                except Exception as exc:  # noqa: BLE001 - a scenario must never take the gate down
                    problems.append(f"could not run: {type(exc).__name__}: {exc}")
                else:
                    fired = [t["rule"] for t in result.trace if t.get("fired")]
                    wanted = STATUS_NAMES.get(str(expect["status"]), str(expect["status"]))
                    if result.status != wanted:
                        why = "; ".join(result.messages)
                        problems.append(f"expected {expect['status']}, got {_FRIENDLY.get(result.status, result.status)}"
                                        + (f" ({why})" if why else ""))
                    if "approvals" in expect and sorted(expect["approvals"] or []) != sorted(result.required_approvals):
                        problems.append(f"expected approvals {sorted(expect['approvals'] or [])}, "
                                        f"got {sorted(result.required_approvals)}")
                    for rule in expect.get("rules") or []:
                        if rule not in fired:
                            problems.append(f"expected rule {rule} to fire; fired: {fired or 'none'}")
            results.append({"name": name, "action": action, "ok": not problems, "problems": problems, "fired": fired})
    finally:
        os.environ.pop("NANO_ONTO_TODAY", None)
        if previous is not None:
            os.environ["NANO_ONTO_TODAY"] = previous
    return results


# ---------------------------------------------------------------------- gate


def run_gate(out: str | Path) -> dict[str, Any]:
    """Every check with its findings; ``passed`` only when all of them hold."""
    out = Path(out)
    checks: list[dict[str, Any]] = []

    def check(name: str, problems: list[str], skipped: str | None = None) -> bool:
        checks.append({"name": name, "ok": not problems and not skipped, "problems": problems,
                       **({"skipped": skipped} if skipped else {})})
        return not problems and not skipped

    def finish() -> dict[str, Any]:
        report = {"passed": all(c["ok"] for c in checks), "checks": checks}
        if out.is_dir():
            (out / "gate.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        return report

    def finish_with_task(draft: Draft) -> dict[str, Any]:
        """Also bring TASK.md up to date, unless tasks are still open (then `go` owns that file)."""
        report = finish()
        if not draft.pending:
            state = {"out": str(out), "stage": "done" if report["passed"] else "review", "tasks": [], "stale": [],
                     "gate": report, "next": _next_step(out, report["passed"])}
            (out / "TASK.md").write_text(render_task(state, draft), encoding="utf-8")
        return report

    try:
        draft = load_draft(out)
    except ReviewError as exc:
        check("draft", [str(exc)])
        return finish()

    check("answers", [f"no answer yet for {key}" for key in draft.pending])

    project = load_project(out)
    recorded = project.get("fingerprints")
    if recorded is None:
        check("inputs", ["no record of the inputs; rebuild with `ontology-anything go`"])
    else:
        now = fingerprint(project.get("inputs") or [], exclude=out) if all(
            Path(i).exists() for i in project.get("inputs") or []) else {}
        changed = [f"changed since the build: {p}" for p in sorted(set(recorded) & set(now)) if recorded[p] != now[p]]
        changed += [f"removed since the build: {p}" for p in sorted(set(recorded) - set(now))]
        changed += [f"added since the build: {p}" for p in sorted(set(now) - set(recorded))]
        check("inputs", changed)

    decisions = _applicable(draft, load_decisions(out))
    dropped = set(decisions["drop"])
    silent = []
    for item_id, item in draft.items.items():
        if item["status"] == "proposed" or item_id in dropped:
            continue
        if item["status"] == "unverified" and decisions["include_unverified"]:
            continue
        if item["kind"] == "rule" and any(e.startswith("its action ") for e in item["errors"]):
            action = next((a for a, spec in draft.ontology["action_types"].items()
                           if any(r["id"] == item_id.split(":", 1)[1] for r in spec.get("rules", []))), None)
            if f"action:{action}" in dropped:
                continue
        silent.append(f"{item_id} is {item['status']} ({'; '.join(item['errors'])[:200]}): fix the answer it came "
                      f"from, or drop it on purpose with `approve --drop {item_id}`")
    check("nothing left out silently", silent)

    onto = seed = None
    if draft.pending:
        check("decisions", [], skipped="the draft is incomplete")
    else:
        try:
            onto, seed, _ = approve(draft, resolutions=decisions["resolutions"], drop=decisions["drop"],
                                    include_unverified=decisions["include_unverified"])
            check("decisions", [])
        except ReviewError as exc:
            check("decisions", str(exc).splitlines())

    if onto is None:
        check("approved files", [], skipped="no approved ontology yet")
        check("scenarios", [], skipped="no approved ontology yet")
        check("rule coverage", [], skipped="no approved ontology yet")
        return finish_with_task(draft)

    stale = []
    try:
        if yaml.safe_load((out / "ontology.yaml").read_text(encoding="utf-8")) != json.loads(json.dumps(onto)):
            stale.append("ontology.yaml differs from what the recorded decisions produce; run `approve` again")
        if json.loads((out / "seed.json").read_text(encoding="utf-8")) != json.loads(json.dumps(seed)):
            stale.append("seed.json differs from what the recorded decisions produce; run `approve` again")
    except (OSError, ValueError, yaml.YAMLError) as exc:
        stale.append(f"cannot read the approved files ({exc}); run `ontology-anything approve {out}`")
    check("approved files", stale)

    scenario_file = out / "scenarios.yaml"
    all_rules = [(a, r["id"], r["when"]) for a, spec in onto["action_types"].items() for r in spec.get("rules", [])]
    if not scenario_file.is_file():
        needed = "there is nothing to test" if not onto["action_types"] else None
        if needed:
            check("scenarios", [])
            check("rule coverage", [])
        else:
            check("scenarios", [f"{scenario_file} does not exist: write at least one scenario per rule"])
            check("rule coverage", [], skipped="no scenarios")
        return finish_with_task(draft)
    try:
        scenarios = load_scenarios(scenario_file)
    except (ReviewError, yaml.YAMLError) as exc:
        check("scenarios", [str(exc)])
        check("rule coverage", [], skipped="scenarios could not be read")
        return finish_with_task(draft)
    results = run_scenarios(onto, seed, scenarios)
    check("scenarios", [f"{r['name']}: {p}" for r in results for p in r["problems"]])
    fired = {(r["action"], rule) for r in results for rule in r["fired"]}
    tested_actions = {r["action"] for r in results}
    uncovered = [f"rule {rule} of {action} never fires in any scenario (when: {when})"
                 for action, rule, when in all_rules if (action, rule) not in fired]
    uncovered += [f"action {action} has no scenario" for action in onto["action_types"] if action not in tested_actions]
    check("rule coverage", uncovered)
    report = finish_with_task(draft)
    report["scenarios"] = results
    return report


# ------------------------------------------------------------------------ go


def go(
    out: str | Path,
    inputs: list[str] | None = None,
    progress: Callable[[str], None] | None = None,
    **options: Any,
) -> dict[str, Any]:
    """One turn of the loop: build as far as the answers allow, say what is needed next."""
    out = Path(out)
    accept_stale = bool(options.pop("accept_stale", False))
    draft, model, project = build_project(out, inputs, progress=progress, **options)
    tasks = list(getattr(model, "pending", None) or [])
    stale = list(getattr(model, "stale", None) or [])
    if accept_stale and stale and isinstance(model, AgentLLM):
        model.accept(stale)  # the answers were re-read against the new material and still hold
        model.remember()
        stale = []
    counts = {kind: sum(1 for i in draft.items.values() if i["kind"] == kind)
              for kind in ("object_type", "role", "action", "rule", "fact")}
    state: dict[str, Any] = {
        "out": str(out), "loaded": project["loaded"], "counts": counts, "conflicts": len(draft.conflicts),
        "tasks": tasks, "stale": stale,
    }
    if tasks:
        state["stage"] = "waiting_for_answers"
        state["next"] = (f"answer the {len(tasks)} task(s) in {out / 'tasks'} "
                         f"(one JSON file each in {out / 'answers'}), then run `ontology-anything go -o {out}` again")
    else:
        gate = run_gate(out)
        state["gate"] = gate
        state["stage"] = "done" if gate["passed"] else "review"
        state["next"] = _next_step(out, gate["passed"])
    (out / "TASK.md").write_text(render_task(state, draft), encoding="utf-8")
    return state


def _next_step(out: Path, passed: bool) -> str:
    if passed:
        return (f"nano-onto init --schema {out / 'ontology.yaml'} --db {out / 'nano_onto.db'} "
                f"--seed {out / 'seed.json'}")
    return f"work through {out / 'TASK.md'}, then run `ontology-anything gate {out}`"


def render_task(state: dict[str, Any], draft: Draft) -> str:
    out = Path(state["out"])
    lines = [f"# What is left to do in `{out}`", "", f"Stage: **{state['stage']}**", ""]
    if state["stage"] == "waiting_for_answers":
        lines += ["You are the model. For each task below, read the task file and write your answer -- one JSON",
                  "object -- to the answer file. Then run the same `go` command again; later tasks depend on",
                  "these answers, so more may follow.", ""]
        lines += [f"- [ ] `{t['key']}`: read `{t['task']}`, write `{t['answer']}`" for t in state["tasks"]]
        lines += ["", f"Then: `ontology-anything go -o {out}`", ""]
        return "\n".join(lines)
    if state["stage"] == "done":
        lines += ["`gate` passes: every check below holds.", ""]
    else:
        lines += [f"All model answers are in. `ontology-anything gate {out}` does not pass yet; each failing check",
                  "below says what to do. Read `review.md` first: it shows every rule next to its source sentence.", ""]
    for check in state["gate"]["checks"]:
        mark = "x" if check["ok"] else " "
        lines.append(f"- [{mark}] **{check['name']}**" + (f" -- skipped: {check['skipped']}" if check.get("skipped") else ""))
        lines += [f"  - {p}" for p in check["problems"]]
    if state["stale"]:
        lines += ["", "These answers were written before the material they were based on changed (the schema, the",
                  "roles or the actions known at that point). Re-read their task files. Correct the answer, or",
                  f"delete it to be asked again; when they still hold, run `ontology-anything go -o {out} --accept-stale`:", ""]
        lines += [f"- `{key}`" for key in state["stale"]]
    if state["stage"] == "review":
        lines += ["", "## How to fix each kind of finding", "",
                  f"- **invalid / unverified item**: correct the answer file it came from (`{out / 'answers'}`) so the",
                  "  quote is verbatim and the expression uses real property names, and run `go` again. If the",
                  "  documents really do not support it, drop it: `ontology-anything approve "
                  f"{out} --drop rule:<id>`.",
                  f"- **conflict**: `ontology-anything approve {out} --resolve C1=schedule` (or `keep:<rule id>`). Ask the",
                  "  person you are working for when the documents do not say which rule wins.",
                  f"- **scenarios**: write `{out / 'scenarios.yaml'}` -- concrete requests and what must happen. Take the",
                  "  expected outcome from the documents, never from the ontology you just built.", "",
                  "```yaml",
                  "- name: a small purchase needs no approval",
                  "  action: <action name>",
                  "  actor: alice",
                  "  role: <role id>",
                  "  today: 2026-01-15          # optional",
                  "  params: {amount: 500}",
                  "  expect:",
                  "    status: allowed          # allowed | needs_approval | denied",
                  "    approvals: []            # optional: exactly these roles",
                  "    rules: []                # optional: rules that must fire",
                  "```", ""]
        actions = draft.ontology.get("action_types", {})
        if actions:
            lines += ["Actions and their parameters:", ""]
            for name, spec in actions.items():
                params = ", ".join(f"{p}: {s.get('object_type') or s.get('type', 'string')}"
                                   for p, s in (spec.get("parameters") or {}).items() if isinstance(s, dict))
                lines.append(f"- `{name}`({params}) -- roles: {', '.join(spec.get('allowed_roles') or ['any'])}")
            lines.append("")
    lines += ["", f"Next: {state['next']}", ""]
    return "\n".join(lines)


# ------------------------------------------------------------------ selftest

_POLICY = """# Expense policy

This policy is effective from 2025-01-01.

Employees and managers may submit expense claims stating the amount and the vendor.

An expense claim over 1000 must be approved by a manager.

Claims may not be paid to a blocked vendor.
"""
_NOTICE = """# Notice on expense approvals

Effective from 2099-01-01, an expense claim over 500 must be approved by a manager.
"""
_VENDORS = "vendor_id,name,blocked\nV-1,Acme,false\nV-2,Bolt,true\nV-3,Core,false\n"
_ANSWERS: dict[str, Any] = {
    "enrich": {"roles": [
        {"id": "employee", "label": "Employee", "doc": "policy.md",
         "quote": "Employees and managers may submit expense claims stating the amount and the vendor."},
        {"id": "manager", "label": "Manager", "doc": "policy.md",
         "quote": "An expense claim over 1000 must be approved by a manager."}]},
    "extract:notice.md#0": {"rules": [
        {"id": "manager_over_500", "action": "submit_expense_claim", "when": "params.amount > 500",
         "then": {"require_approval": "manager"}, "effective_date": "2099-01-01",
         "quote": "an expense claim over 500 must be approved by a manager."}]},
    "extract:policy.md#0": {
        "actions": [{"name": "submit_expense_claim", "allowed_roles": ["employee", "manager"],
                     "parameters": {"amount": {"type": "number"},
                                    "vendor": {"type": "object_ref", "object_type": "Vendor"}},
                     "quote": "Employees and managers may submit expense claims stating the amount and the vendor."}],
        "rules": [
            {"id": "manager_over_1000", "action": "submit_expense_claim", "when": "params.amount > 1000",
             "then": {"require_approval": "manager"},
             "quote": "An expense claim over 1000 must be approved by a manager."},
            {"id": "no_blocked_vendor", "action": "submit_expense_claim", "when": "params.vendor.blocked",
             "then": "deny", "quote": "Claims may not be paid to a blocked vendor."}]},
}
_SCENARIOS: list[dict[str, Any]] = [
    {"name": "small claim", "action": "submit_expense_claim", "role": "employee",
     "params": {"amount": 200, "vendor": "V-1"}, "expect": {"status": "allowed"}},
    {"name": "large claim", "action": "submit_expense_claim", "role": "employee", "today": "2026-01-01",
     "params": {"amount": 1500, "vendor": "V-1"}, "expect": {"status": "needs_approval", "approvals": ["manager"]}},
    {"name": "blocked vendor", "action": "submit_expense_claim", "role": "employee",
     "params": {"amount": 100, "vendor": "V-2"}, "expect": {"status": "denied", "rules": ["no_blocked_vendor"]}},
    {"name": "lower threshold once in force", "action": "submit_expense_claim", "role": "employee",
     "today": "2099-06-01", "params": {"amount": 700, "vendor": "V-1"},
     "expect": {"status": "needs_approval", "rules": ["manager_over_500"]}},
]


def _scratch(root: Path, answers: dict[str, Any] | None = None, scenarios: list[dict[str, Any]] | None = None,
             decide: bool = True) -> Path:
    """A small project taken as far as it will go; returns its output folder."""
    src, out = root / "src", root / "out"
    src.mkdir(parents=True)
    (src / "policy.md").write_text(_POLICY, encoding="utf-8")
    (src / "notice.md").write_text(_NOTICE, encoding="utf-8")
    (src / "vendors.csv").write_text(_VENDORS, encoding="utf-8")
    answers = _ANSWERS if answers is None else answers
    state = go(out, [str(src)], llm="agent", today="2026-01-01")
    for _ in range(10):  # the loop an agent runs: answer what is asked, go again
        if state["stage"] != "waiting_for_answers":
            break
        wrote = False
        for task in state["tasks"]:
            if task["key"] in answers:
                Path(task["answer"]).parent.mkdir(parents=True, exist_ok=True)
                Path(task["answer"]).write_text(json.dumps(answers[task["key"]]), encoding="utf-8")
                wrote = True
        if not wrote:
            break
        state = go(out)
    if scenarios is not False:
        (out / "scenarios.yaml").write_text(
            yaml.safe_dump(_SCENARIOS if scenarios is None else scenarios, sort_keys=False), encoding="utf-8")
    if decide:
        try:
            approve_project(out, accept_suggestions=True)
        except ReviewError:
            pass
    return out


def _edited(key: str, change: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    answers = json.loads(json.dumps(_ANSWERS))
    change(answers[key])
    return answers


def selftest() -> list[dict[str, Any]]:
    """Plant broken ontologies and check each is refused; the first case is a correct one that must pass."""
    cases: list[dict[str, Any]] = []

    def case(name: str, expect_pass: bool, check: str | None, prepare: Callable[[Path], Path]) -> None:
        with tempfile.TemporaryDirectory(prefix="ontology-anything-selftest-") as tmp:
            report = run_gate(prepare(Path(tmp)))
        failed = [c["name"] for c in report["checks"] if not c["ok"]]
        ok = report["passed"] if expect_pass else (not report["passed"] and (check is None or check in failed))
        cases.append({"name": name, "ok": ok, "expected": "passes" if expect_pass else f"refused by `{check}`",
                      "got": "passes" if report["passed"] else "refused by " + ", ".join(f"`{f}`" for f in failed)})

    case("a correct ontology", True, None, lambda t: _scratch(t))

    def invented(answer):
        answer["rules"].append({"id": "weekend_ban", "action": "submit_expense_claim", "when": "params.amount > 0",
                                "then": "deny", "quote": "Expense claims may not be submitted at weekends."})
    case("a rule whose quote is not in the document", False, "nothing left out silently",
         lambda t: _scratch(t, _edited("extract:policy.md#0", invented)))

    def bad_field(answer):
        answer["rules"][1]["when"] = "params.vendor.suspended"
    case("a rule on a property that does not exist", False, "nothing left out silently",
         lambda t: _scratch(t, _edited("extract:policy.md#0", bad_field)))

    case("a threshold conflict nobody decided", False, "decisions", lambda t: _scratch(t, decide=False))

    missing = {k: v for k, v in _ANSWERS.items() if k != "extract:policy.md#0"}
    case("a model answer that was never written", False, "answers", lambda t: _scratch(t, missing))

    wrong = json.loads(json.dumps(_SCENARIOS))
    wrong[2]["expect"] = {"status": "allowed"}
    case("a scenario that expects the wrong outcome", False, "scenarios", lambda t: _scratch(t, scenarios=wrong))

    case("a rule no scenario exercises", False, "rule coverage",
         lambda t: _scratch(t, scenarios=[s for s in _SCENARIOS if s["name"] != "blocked vendor"]))

    case("no scenarios at all", False, "scenarios", lambda t: _scratch(t, scenarios=False))

    def drifted(tmp: Path) -> Path:
        out = _scratch(tmp)
        policy = tmp / "src" / "policy.md"
        policy.write_text(policy.read_text(encoding="utf-8").replace("over 1000", "over 2000"), encoding="utf-8")
        return out
    case("a source document edited after the build", False, "inputs", drifted)

    def tampered(tmp: Path) -> Path:
        out = _scratch(tmp)
        path = out / "ontology.yaml"
        path.write_text(path.read_text(encoding="utf-8").replace("params.amount > 1000", "params.amount > 9000"),
                        encoding="utf-8")
        return out
    case("an approved file edited by hand", False, "approved files", tampered)

    return cases


__all__ = [
    "AgentLLM", "approve_project", "build_project", "fingerprint", "go", "load_decisions", "load_draft",
    "load_project", "load_scenarios", "run_gate", "run_scenarios", "selftest", "slug", "write_outputs",
    "LLMError", "_compile_errors",
]
