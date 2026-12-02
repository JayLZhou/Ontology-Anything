# Coding agents: the `go` loop, `gate`, setup

Ontology-Anything can be driven by a coding agent instead of a model API. The agent reads the documents and writes the answers; the tool builds the prompts, checks everything the agent writes, and decides when the work is done. Nothing about the checks changes -- an agent's answer is exactly as untrusted as any model's.

## The loop

```bash
ontology-anything go ./policies ./exports ./tools.json -o onto-out   # first turn names the inputs
ontology-anything go -o onto-out                                      # every later turn
```

Each turn runs the pipeline as far as the available answers allow and then stops with a **stage**:

| Stage | Meaning | What happens next |
|---|---|---|
| `waiting_for_answers` | one or more model calls have no answer yet | the agent reads each `onto-out/tasks/<task>.md` and writes `onto-out/answers/<task>.json`, then runs `go` again |
| `review` | every answer is in, `gate` does not pass | fix answers, decide conflicts, write scenarios (`onto-out/TASK.md` lists what fails) |
| `done` | `gate` passes | hand `ontology.yaml` and `seed.json` to nano-onto |

Tasks appear a few at a time because later prompts are built from earlier answers: the extraction prompt for the second chunk lists the actions found in the first. `--workers N` issues N extraction tasks per turn (they cannot see each other's actions).

`onto-out/TASK.md` is rewritten on every turn and after every `gate`, and always says what is left. `project.json` remembers the inputs and options, which is why later turns need only `-o`.

**Stale answers.** If an earlier answer is edited, the prompts of later tasks change. `go` lists the affected answers as stale. Re-read them; correct or delete the ones that no longer hold, and run `go --accept-stale` for the rest.

## What counts as done

`ontology-anything gate onto-out` exits with 0 only when all of these hold:

| Check | Fails when |
|---|---|
| answers | a model call has no answer |
| inputs | a source file changed, appeared or disappeared since the build |
| nothing left out silently | an INVALID or UNVERIFIED item was neither fixed nor dropped with `approve --drop` |
| decisions | a conflict has no decision, or the ontology does not compile |
| approved files | `ontology.yaml` or `seed.json` are not what the recorded decisions produce (edited by hand, or stale) |
| scenarios | a scenario in `scenarios.yaml` does not behave as it says |
| rule coverage | an approved rule never fires in any scenario, or an action has no scenario |

The first five are about *provenance*: everything in the ontology traces to a sentence and a decision. The last two are about *behavior*.

### Scenarios

`onto-out/scenarios.yaml` is a list of concrete requests with the outcome the documents require:

```yaml
- name: from 1 July, over 100 USD needs a team lead
  action: issue_refund
  actor: sam                 # optional
  role: support_agent
  today: 2026-07-01          # optional: pins today() for rules that depend on the date
  params: {order_id: O-5002, amount: 150, reason: late}
  expect:
    status: needs_approval   # allowed | needs_approval | denied
    approvals: [team_lead]   # optional: exactly these roles
    rules: [refund_over_100_needs_team_lead]   # optional: rules that must fire
```

Scenarios are dry runs against the approved ontology and seed data in nano-onto; nothing is stored. Write them from the documents, not from the generated ontology: a scenario derived from the ontology can only confirm what the ontology already says. Requiring every rule to fire at least once means every rule has been looked at by something other than the model that wrote it.

### Decisions are remembered

`approve` stores what you decided in `decisions.json`, and each run adds to it, so an agent can resolve a conflict in one step and drop an item in the next. `--reset` starts over. A stored conflict decision is reused only while that conflict still involves the same rules; if the draft changes underneath it, the conflict is undecided again.

### `selftest`

```bash
ontology-anything selftest
```

builds a small project in a scratch folder ten times -- once correctly, nine times with a planted fault (an invented quote, a rule on a missing property, an undecided conflict, a missing answer, a wrong scenario, an untested rule, no scenarios, an edited source, a hand-edited approved file) -- and checks that the correct one passes and each fault is refused by the check that should catch it.

## Tool definitions as input

A `.json` file among the inputs is read as tool definitions when it has that shape -- OpenAI (`{"type": "function", "function": {...}}`), Anthropic (`input_schema`) or MCP (`{"tools": [{"inputSchema": ...}]}`). Each tool becomes an action:

- the tool's argument names are kept, so a rule's `params.amount` is the tool's `amount`;
- JSON-schema types map to string / number / integer / boolean / date, string enums are kept, and arrays and objects are treated as text (noted in the report);
- an argument named like the primary key of an object type (`order_id` when orders have an `order_id` key) becomes a reference to that object, so rules can follow it: `params.order_id.customer.fraud_flag`;
- roles, labels and rules come from the documents and attach to the tool by name.

At run time the agent asks nano-onto before it calls the real tool: `explain` (or the action itself) returns allowed, denied with the reason, or the approvals required. Actions imported from tools have no effects of their own. [`examples/support_agent`](../examples/support_agent) is a complete example.

## Setup

```bash
ontology-anything setup          # in your project folder
```

writes, for this project only:

| File | For |
|---|---|
| `.claude/skills/ontology-anything/SKILL.md` | Claude Code |
| `.agents/skills/ontology-anything/SKILL.md` | agents that read the shared `.agents/skills` folder |
| `.mcp.json` (merged, other servers untouched) | Claude Code and other clients that read a project `.mcp.json` |
| `.cursor/mcp.json` (only if `.cursor/` exists) | Cursor |
| `AGENTS.md` (one marked section, replaced on re-run) | agents that read `AGENTS.md` |

`setup --global` copies only the skill into `~/.claude/skills` and `~/.agents/skills` and changes no configuration. If `ontology-anything` is not on `PATH`, the MCP entry starts the server through the Python interpreter that ran `setup`.

**As a Claude Code plugin.** The repository is a plugin marketplace (`.claude-plugin/marketplace.json`); the plugin in `plugin/` bundles the skill and the MCP entry:

```
/plugin marketplace add JayLZhou/Ontology-Anything
/plugin install ontology-anything@ontology-anything
```

**By hand.** Any MCP client can start the server with `ontology-anything mcp` (stdio). The skill is a single file: [`skills/ontology-anything/SKILL.md`](../skills/ontology-anything/SKILL.md). Agents without skills or MCP can read [`llms.txt`](../llms.txt) and use the CLI.

`ontology-anything doctor` checks Python, nano-onto, the optional parsers, the skill and the MCP entry, and prints the fix for each gap.

### What has been exercised

| Path | Status |
|---|---|
| `go` loop driven by an agent through the CLI | Run end to end: Claude wrote the answers and scenarios for `examples/support_agent` this way (9 rules, all verified and compiled on the first turn; 14 scenarios; gate passed) |
| `setup`, `doctor`, MCP server over stdio | Covered by this repository's tests (files written, JSON-RPC exchanged) |
| Skill and MCP tools loaded inside Claude Code, Cursor, Codex and others | Not exercised yet |
| Claude Code plugin install from the marketplace file | Not exercised yet |
