"""The agent loop, the gate, tool definitions, setup/doctor and the MCP server."""

import io
import json
import shutil
from pathlib import Path

import pytest
import yaml

from ontology_anything import agents, build, load_corpus, mcp_server, workflow
from ontology_anything.cli import main
from ontology_anything.documents import chunk_text, load_tools
from ontology_anything.llm import ReplayLLM
from ontology_anything.review import ReviewError, approve

ROOT = Path(__file__).resolve().parents[1]
SUPPORT = ROOT / "examples" / "support_agent"
PROCUREMENT = ROOT / "examples" / "procurement"


def _answer_all(out, answers, rounds=10):
    """What an agent does: answer the tasks `go` lists, then go again."""
    state = workflow.go(out)
    for _ in range(rounds):
        if state["stage"] != "waiting_for_answers":
            break
        for task in state["tasks"]:
            Path(task["answer"]).parent.mkdir(parents=True, exist_ok=True)
            Path(task["answer"]).write_text(json.dumps(answers[task["key"]]), encoding="utf-8")
        state = workflow.go(out)
    return state


@pytest.fixture
def support(tmp_path):
    """The support-agent example, copied so tests can edit the sources."""
    src = tmp_path / "src"
    shutil.copytree(SUPPORT, src, ignore=shutil.ignore_patterns("cassette.json", "scenarios.yaml"))
    out = tmp_path / "out"
    first = workflow.go(out, [str(src)], name="support", today="2026-06-20")
    answers = json.loads((SUPPORT / "cassette.json").read_text(encoding="utf-8"))
    return src, out, first, answers


# ------------------------------------------------------------------ the loop

def test_tasks_are_issued_as_earlier_answers_arrive(support):
    src, out, first, answers = support
    assert first["stage"] == "waiting_for_answers" and [t["key"] for t in first["tasks"]] == ["enrich"]
    task = Path(first["tasks"][0]["task"]).read_text(encoding="utf-8")
    assert "refund_policy.md" in task and first["tasks"][0]["answer"] in task
    assert "- [ ] `enrich`" in (out / "TASK.md").read_text(encoding="utf-8")
    with pytest.raises(ReviewError, match="incomplete"):
        workflow.approve_project(out, accept_suggestions=True)

    Path(first["tasks"][0]["answer"]).parent.mkdir(parents=True, exist_ok=True)
    Path(first["tasks"][0]["answer"]).write_text(json.dumps(answers["enrich"]), encoding="utf-8")
    second = workflow.go(out)  # inputs and options are remembered
    assert [t["key"] for t in second["tasks"]] == ["extract:docs/notice_2026-07.md#0"]
    prompt = Path(second["tasks"][0]["task"]).read_text(encoding="utf-8")
    assert "support_agent (Support agent)" in prompt  # built from the answer just given
    assert '"issue_refund": {"order_id": "Order", "amount": "number", "reason": "string"}' in prompt

    state = _answer_all(out, answers)
    assert state["stage"] == "review" and state["counts"]["rule"] == 9 and state["conflicts"] == 1
    assert all(i["status"] == "proposed" for i in workflow.load_draft(out).items.values())


def test_workers_issue_several_tasks_per_turn(support):
    src, out, _first, answers = support
    Path(out / "answers").mkdir(exist_ok=True)
    (out / "answers" / "enrich.json").write_text(json.dumps(answers["enrich"]), encoding="utf-8")
    state = workflow.go(out, workers=4)
    assert len(state["tasks"]) == 2


def test_gate_passes_only_after_decisions_and_scenarios(support):
    src, out, _first, answers = support
    _answer_all(out, answers)
    failing = {c["name"] for c in workflow.run_gate(out)["checks"] if not c["ok"]}
    assert "decisions" in failing
    workflow.approve_project(out, resolve={"C1": "schedule"})
    report = workflow.run_gate(out)
    assert [c["name"] for c in report["checks"] if not c["ok"]] == ["scenarios", "rule coverage"]
    shutil.copyfile(SUPPORT / "scenarios.yaml", out / "scenarios.yaml")
    report = workflow.run_gate(out)
    assert report["passed"] and len(report["scenarios"]) == 14
    assert "Stage: **done**" in (out / "TASK.md").read_text(encoding="utf-8")
    assert workflow.go(out)["stage"] == "done"

    # the notice's fact reached the data, and the two limits switch on 1 July
    seed = json.loads((out / "seed.json").read_text(encoding="utf-8"))
    assert next(c for c in seed["objects"]["Customer"] if c["customer_id"] == "C-104")["fraud_flag"] is True
    rules = yaml.safe_load((out / "ontology.yaml").read_text(encoding="utf-8"))["action_types"]["issue_refund"]["rules"]
    assert any("today() >= '2026-07-01'" in r["when"] for r in rules)


def test_gate_notices_edited_sources_and_stale_answers(support):
    src, out, _first, answers = support
    _answer_all(out, answers)
    workflow.approve_project(out, resolve={"C1": "schedule"})
    shutil.copyfile(SUPPORT / "scenarios.yaml", out / "scenarios.yaml")
    assert workflow.run_gate(out)["passed"]

    policy = src / "docs" / "refund_policy.md"
    policy.write_text(policy.read_text(encoding="utf-8").replace("over 200 USD", "over 250 USD"), encoding="utf-8")
    report = workflow.run_gate(out)
    assert [c["name"] for c in report["checks"] if not c["ok"]] == ["inputs"]

    state = workflow.go(out)  # rebuild: the old quote is no longer in the document
    assert "extract:docs/refund_policy.md#0" in state["stale"]
    draft = workflow.load_draft(out)
    assert draft.items["rule:refund_over_200_needs_team_lead"]["status"] == "unverified"
    assert "--accept-stale" in (out / "TASK.md").read_text(encoding="utf-8")
    assert workflow.go(out, accept_stale=True)["stale"] == [] and workflow.go(out)["stale"] == []


def test_decisions_accumulate_and_do_not_outlive_their_conflict(support):
    src, out, _first, answers = support
    _answer_all(out, answers)
    workflow.approve_project(out, resolve={"C1": "schedule"})
    _onto, _seed, log = workflow.approve_project(out, drop=["fact:1"])  # a second step keeps the first
    assert log[0].startswith("reusing earlier decisions: C1=schedule")
    stored = workflow.load_decisions(out)
    assert stored["drop"] == ["fact:1"] and stored["resolutions"]["C1"]["choice"] == "schedule"
    with pytest.raises(ReviewError, match="unresolved"):
        workflow.approve_project(out, reset=True)

    # the same id now names a conflict between different rules: the old choice must not apply
    workflow.approve_project(out, resolve={"C1": "schedule"})
    decisions = json.loads((out / "decisions.json").read_text(encoding="utf-8"))
    decisions["resolutions"]["C1"]["rules"] = ["some_other_rule", "refund_over_100_needs_team_lead"]
    (out / "decisions.json").write_text(json.dumps(decisions), encoding="utf-8")
    with pytest.raises(ReviewError, match="unresolved"):
        workflow.approve_project(out)


def test_selftest_refuses_every_planted_fault():
    cases = workflow.selftest()
    assert len(cases) == 10 and cases[0]["got"] == "passes"
    assert all(c["ok"] for c in cases), [c for c in cases if not c["ok"]]
    assert all(c["got"].startswith("refused") for c in cases[1:])


def test_scenarios_report_what_differs():
    corpus = load_corpus([PROCUREMENT / "docs", PROCUREMENT / "data"])
    draft = build(corpus, ReplayLLM(PROCUREMENT / "cassette.json"), today="2026-11-24")
    onto, seed, _ = approve(draft, accept_suggestions=True)
    base = {"action": "submit_purchase_order", "role": "employee", "today": "2026-11-24",
            "params": {"title": "x", "amount": 40000, "supplier": "S-002"}}
    results = workflow.run_scenarios(onto, seed, [
        {**base, "expect": {"status": "needs_approval", "approvals": ["dept_manager"]}},
        {**base, "expect": {"status": "allowed"}},
        {**base, "expect": {"status": "needs_approval", "approvals": ["cfo"], "rules": ["cfo_over_50k"]}},
        {**base, "action": "no_such_action", "expect": {"status": "allowed"}},
        {"action": "submit_purchase_order"},
    ])
    assert [r["ok"] for r in results] == [True, False, False, False, False]
    assert "expected allowed, got needs_approval" in results[1]["problems"][0]
    assert any("expected rule cfo_over_50k to fire" in p for p in results[2]["problems"])
    assert results[0]["fired"] == ["dept_manager_over_10k"]


def test_demo_scenarios_cover_every_rule(tmp_path, capsys):
    assert main(["demo", "--out", str(tmp_path / "out")]) == 0
    text = capsys.readouterr().out
    assert "gate: not passed" in text and text.rstrip().splitlines()[-3].strip() == "gate: PASSED"
    assert json.loads((tmp_path / "out" / "gate.json").read_text(encoding="utf-8"))["passed"]


# ----------------------------------------------------------- tool definitions

def test_tool_definitions_in_three_layouts(tmp_path):
    schema = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}
    layouts = {
        "openai.json": [{"type": "function", "function": {"name": "a", "description": "d", "parameters": schema}}],
        "anthropic.json": [{"name": "b", "description": "d", "input_schema": schema}],
        "mcp.json": {"tools": [{"name": "c", "description": "d", "inputSchema": schema}]},
        "other.json": {"version": 3, "items": [1, 2]},
    }
    for name, content in layouts.items():
        (tmp_path / name).write_text(json.dumps(content), encoding="utf-8")
    assert [load_tools(tmp_path / n)[0].name for n in ("openai.json", "anthropic.json", "mcp.json")] == ["a", "b", "c"]
    corpus = load_corpus([tmp_path])
    assert sorted(t.name for t in corpus.tools) == ["a", "b", "c"]
    assert corpus.skipped == ["other.json: JSON file without tool definitions"]
    draft = build(corpus, None)
    assert draft.ontology["action_types"]["a"]["parameters"] == {"n": {"type": "integer", "required": True}}
    assert draft.items["action:a"]["status"] == "proposed"


def test_tools_become_actions_that_rules_attach_to():
    corpus = load_corpus([SUPPORT / "tools.json", SUPPORT / "docs", SUPPORT / "data"])
    draft = build(corpus, ReplayLLM(SUPPORT / "cassette.json"), today="2026-06-20")
    refund = draft.ontology["action_types"]["issue_refund"]
    assert refund["parameters"]["order_id"] == {"type": "object_ref", "object_type": "Order", "required": True,
                                                 "description": "The order to refund"}
    assert refund["parameters"]["reason"]["enum"] == ["damaged", "late", "not_as_described", "changed_mind"]
    assert refund["allowed_roles"] == ["support_agent", "team_lead"]  # filled in from the policy
    assert refund["effects"] == [] and len(refund["rules"]) == 6
    assert {"tools": "tools.json", "tool": "issue_refund"} in draft.items["action:issue_refund"]["sources"]
    assert draft.conflicts[0]["suggestion"] == "schedule"
    assert not any("different parameters" in n for n in draft.notes)


# --------------------------------------------------------------- regressions

def test_last_paragraph_is_not_dropped_when_the_file_ends_with_a_newline():
    for tail in ("", "\n", "\n\n", " \n"):
        text = "# Title\n\nFirst paragraph.\n\nLast paragraph\nsecond line" + tail
        chunks = chunk_text("d", text)
        assert "Last paragraph\nsecond line" in chunks[-1].text
        assert all(text[c.start:c.end] == c.text for c in chunks)


def test_output_folder_inside_the_inputs_is_not_read_back(tmp_path):
    (tmp_path / "policy.md").write_text("# P\n\nOrders over 500 must be approved by a manager.\n", encoding="utf-8")
    out = tmp_path / "out"
    assert main(["build", str(tmp_path), "-o", str(out), "--llm", "none"]) == 0
    assert main(["build", str(tmp_path), "-o", str(out), "--llm", "none"]) == 0
    assert json.loads((out / "project.json").read_text(encoding="utf-8"))["loaded"]["documents"] == 1


# ------------------------------------------------------------ setup / doctor

def test_setup_writes_skill_and_merges_configuration(tmp_path):
    (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}}), encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("# Project notes\n\nKeep me.\n", encoding="utf-8")
    (tmp_path / ".cursor").mkdir()
    agents.setup(tmp_path)
    second = agents.setup(tmp_path)  # running it again changes nothing
    packaged = (agents.SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
    for folder in (".claude", ".agents"):
        assert (tmp_path / folder / "skills" / "ontology-anything" / "SKILL.md").read_text(encoding="utf-8") == packaged
    servers = json.loads((tmp_path / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]
    assert servers["other"] == {"command": "x"} and servers["ontology-anything"]["args"][-1] == "mcp"
    assert "ontology-anything" in json.loads((tmp_path / ".cursor" / "mcp.json").read_text(encoding="utf-8"))["mcpServers"]
    notes = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
    assert notes.startswith("# Project notes\n\nKeep me.") and notes.count("ontology-anything:start") == 1
    assert any("already in" in line for line in second)
    checks = {name: ok for ok, name, _detail in agents.doctor(tmp_path)}
    assert checks["agent skill"] and checks["MCP server entry"] and checks["nano-onto"]


def test_setup_leaves_a_broken_config_alone(tmp_path):
    (tmp_path / ".mcp.json").write_text("{ not json", encoding="utf-8")
    assert any("left" in line and "alone" in line for line in agents.setup(tmp_path))
    assert (tmp_path / ".mcp.json").read_text(encoding="utf-8") == "{ not json"
    assert not {name: ok for ok, name, _d in agents.doctor(tmp_path)}["MCP server entry"]


def test_skill_copies_are_identical_and_well_formed():
    packaged = (agents.SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
    assert (ROOT / "skills" / "ontology-anything" / "SKILL.md").read_text(encoding="utf-8") == packaged
    assert (ROOT / "plugin" / "skills" / "ontology-anything" / "SKILL.md").read_text(encoding="utf-8") == packaged
    front = yaml.safe_load(packaged.split("---")[1])
    assert front["name"] == "ontology-anything" and len(front["description"]) < 1024
    plugin = json.loads((ROOT / "plugin" / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    market = json.loads((ROOT / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
    from ontology_anything import __version__
    assert plugin["version"] == __version__ and market["plugins"][0]["source"] == "./plugin"
    assert json.loads((ROOT / "plugin" / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]["ontology-anything"] == agents.MCP_ENTRY


# ----------------------------------------------------------------------- MCP

def _rpc(*messages):
    stdout = io.StringIO()
    mcp_server.serve(io.StringIO("\n".join(json.dumps(m) for m in messages) + "\n"), stdout)
    return [json.loads(line) for line in stdout.getvalue().splitlines()]


def _call(msg_id, name, **arguments):
    return {"jsonrpc": "2.0", "id": msg_id, "method": "tools/call", "params": {"name": name, "arguments": arguments}}


def test_mcp_handshake_and_errors():
    replies = _rpc(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "nope"},
        _call(4, "no_such_tool"),
    )
    assert [r["id"] for r in replies] == [1, 2, 3, 4]  # the notification gets no reply
    assert replies[0]["result"]["protocolVersion"] == "2025-06-18"
    assert [t["name"] for t in replies[1]["result"]["tools"]] == ["go", "answer", "approve", "gate", "selftest"]
    assert replies[2]["error"]["code"] == -32601 and replies[3]["result"]["isError"]
    stdout = io.StringIO()
    mcp_server.serve(io.StringIO("not json\n"), stdout)
    assert json.loads(stdout.getvalue())["error"]["code"] == -32700


def test_mcp_tools_run_the_whole_loop(tmp_path):
    out = str(tmp_path / "out")
    answers = json.loads((SUPPORT / "cassette.json").read_text(encoding="utf-8"))
    state = _rpc(_call(1, "go", out=out, inputs=[str(SUPPORT / "tools.json"), str(SUPPORT / "docs"), str(SUPPORT / "data")],
                       today="2026-06-20"))[0]["result"]["structuredContent"]
    for _ in range(5):
        if state["stage"] != "waiting_for_answers":
            break
        for task in state["tasks"]:
            assert not _rpc(_call(2, "answer", out=out, key=task["key"], answer=answers[task["key"]]))[0]["result"]["isError"]
        state = _rpc(_call(3, "go", out=out))[0]["result"]["structuredContent"]
    assert state["stage"] == "review"
    assert _rpc(_call(4, "answer", out=out, key="extract:nope#9", answer={}))[0]["result"]["isError"]
    assert _rpc(_call(5, "approve", out=out))[0]["result"]["isError"]  # the conflict is undecided
    assert not _rpc(_call(6, "approve", out=out, resolve={"C1": "schedule"}))[0]["result"]["isError"]
    shutil.copyfile(SUPPORT / "scenarios.yaml", Path(out) / "scenarios.yaml")
    assert _rpc(_call(7, "gate", out=out))[0]["result"]["structuredContent"]["passed"]


# ----------------------------------------------------------------------- CLI

def test_cli_go_approve_gate(tmp_path, capsys):
    out = tmp_path / "out"
    cassette = f"replay:{SUPPORT / 'cassette.json'}"
    assert main(["go", str(SUPPORT / "tools.json"), str(SUPPORT / "docs"), str(SUPPORT / "data"), "-o", str(out),
                 "--llm", cassette, "--today", "2026-06-20"]) == 0
    assert "stage: review" in capsys.readouterr().out
    assert main(["gate", str(out)]) == 2
    assert main(["approve", str(out), "--resolve", "C1=schedule"]) == 0
    shutil.copyfile(SUPPORT / "scenarios.yaml", out / "scenarios.yaml")
    capsys.readouterr()
    assert main(["gate", str(out), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["passed"]
    assert main(["go", "-o", str(out), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["stage"] == "done"
    assert main(["go", "-o", str(tmp_path / "empty")]) == 1
    assert main(["selftest"]) == 0
    assert main(["setup", str(tmp_path / "proj")]) == 0 and main(["doctor", str(tmp_path / "proj")]) == 0
