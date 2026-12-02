---
name: ontology-anything
description: Build the ontology layer for an agent -- object types, links, roles and rule-checked actions -- from policies, SOPs, contracts, spreadsheets and existing tool definitions, with the ontology-anything CLI or MCP tools. Use when the user wants an agent to follow business rules that live in documents, wants rules or approvals enforced on tools an agent calls, asks for an ontology, a schema or guardrails from a folder of files, or mentions ontology-anything or nano-onto. You read the documents and write the rules; the tool checks every quote, compiles every rule and decides when it is done.
---

# Building an ontology layer with ontology-anything

ontology-anything gives you ground truth; you write the ontology. You are the model: there is no
API key. Call the work done only when `gate` passes -- never because the draft looks right.

Tools: the `ontology-anything` CLI, or the same steps as MCP tools (`ontology-anything mcp`): `go`,
`answer`, `approve`, `gate`, `selftest`. If the command is missing, ask the user to install it
(`pip install git+https://github.com/JayLZhou/Ontology-Anything`) and run `ontology-anything setup`.
When something in the environment looks wrong, run `ontology-anything doctor`.

## The loop

```sh
ontology-anything go <folders or files> -o onto-out   # first turn: names the inputs
# answer the tasks it lists, then the same command without the inputs:
ontology-anything go -o onto-out                       # repeat until stage is not waiting_for_answers
ontology-anything approve onto-out --resolve C1=schedule --drop rule:<id>
ontology-anything gate onto-out                        # exit code 0 = done
```

Inputs can mix documents (.md .txt .pdf .docx .html), tables (.csv .tsv .xlsx) and tool
definitions (.json in the OpenAI, Anthropic or MCP layout). Tables become object types and seed
data without you. Tool definitions become actions, so the rules you find attach to the tools the
agent already has.

`go` prints a `stage` and writes `onto-out/TASK.md`, which always says what is left. Read it
whenever you are unsure.

### Stage `waiting_for_answers`

Each task is a file in `onto-out/tasks/` holding the full prompt: the schema, the roles and
actions known so far, and one piece of a document. Read it, then write **one JSON object** to the
answer path it names (`onto-out/answers/<task>.json`), in the layout the task shows. Then run `go`
again: later tasks are built from your earlier answers, so they appear a few at a time.

What makes an answer survive the checks:

- **Quotes are verbatim.** Copy the sentence character for character from the task's document
  text. A quote that is paraphrased, translated, stitched together from two sentences or tidied up
  is marked UNVERIFIED. If you cannot point at a sentence, the rule does not belong in the answer.
- **Only real names.** Expressions may use the properties and links listed under "Schema" and the
  parameters of the action. `params.supplier.suspended` is INVALID when suppliers have no
  `suspended`. Do not add a property to make a rule compile; report the gap instead.
- **Reuse action names.** When a task lists actions already found, attach rules to those names
  rather than declaring a near-duplicate.
- **One rule per sentence.** "Over 10,000 needs the manager; over 50,000 needs the CFO" is two
  rules with two quotes.
- **Dates.** Put a date the text gives for the rule in `effective_date` (YYYY-MM-DD). Do not
  encode it in `when`: scheduling is decided later, by a person.
- **Facts change records.** "Supplier S-003 is blacklisted" is a fact about one record, not a rule.
- **Nothing to extract is a valid answer.** For a chunk with no rules, write
  `{"actions": [], "rules": [], "facts": [], "roles": []}`.

`--workers 4` issues four extraction tasks per turn. Tasks of the same turn cannot see each
other's actions, so use it for long corpora, not short ones.

### Stage `review`

All answers are in and `gate` does not pass yet. `TASK.md` lists each failing check. Read
`onto-out/review.md` too: every rule next to its source sentence.

- **Invalid or unverified items.** First try to fix the answer file they came from (the item id
  names the rule; `review.md` shows the error) and run `go` again. Drop an item only when the
  documents really do not support it: `approve onto-out --drop rule:<id>`. Never drop to get past
  the gate, and never edit `ontology.yaml` by hand -- `gate` notices both.
- **Conflicts.** Two documents give different thresholds for the same rule. `review.md` shows both
  with their dates and a suggestion. `--resolve C1=schedule` keeps both and switches on the
  effective date; `--resolve C1=keep:<rule id>` keeps one. This is a business decision: when the
  documents do not settle it, ask the user and quote both sentences to them.
- **Scenarios.** Write `onto-out/scenarios.yaml`: concrete requests and what must happen. Take the
  expected outcome **from the documents**, not from the ontology you just built -- a scenario copied
  from the ontology proves nothing. `gate` requires every approved rule to fire in at least one
  scenario and every action to have one, so include a case just above and just below each
  threshold, and both sides of every date.

```yaml
- name: a 40,000 purchase needs the department manager
  action: submit_purchase_order
  actor: alice
  role: employee
  today: 2026-11-24            # optional: pins the date for rules that depend on it
  params: {title: servers, amount: 40000, supplier: S-002}
  expect:
    status: needs_approval     # allowed | needs_approval | denied
    approvals: [dept_manager]  # optional: exactly these roles
    rules: [dept_manager_over_10k]   # optional: rules that must fire
```

A failing scenario means either the scenario or the ontology is wrong. Go back to the sentence
before changing either; if the ontology is wrong, fix the answer, not the expectation.

### Stage `done`

`gate` passes. Tell the user what was built (counts), every decision you made (conflict
resolutions, dropped items and why) and anything you were unsure about. Then, if they want to run
it:

```sh
nano-onto init --schema onto-out/ontology.yaml --db onto-out/nano_onto.db --seed onto-out/seed.json
nano-onto serve-mcp --schema onto-out/ontology.yaml --db onto-out/nano_onto.db --actor <id> --role <role>
```

## What `gate` checks

| Check | Fails when |
|---|---|
| answers | a task has no answer |
| inputs | a source file changed, appeared or disappeared since the build: run `go` again |
| nothing left out silently | an invalid or unverified item was neither fixed nor dropped on purpose |
| decisions | a conflict has no decision, or the result does not compile |
| approved files | `ontology.yaml` / `seed.json` differ from what the recorded decisions produce |
| scenarios | a scenario does not behave as it says |
| rule coverage | an approved rule never fires in any scenario, or an action has none |

`ontology-anything selftest` plants broken ontologies and checks that each is refused. It is not
part of a build; run it when you doubt the checks themselves.

## Things that go wrong

- **The documents changed.** `gate` fails on `inputs`. Run `go -o onto-out` again; answers whose
  material changed are listed as stale in `TASK.md`. Delete a stale answer file to be asked again.
- **A rule needs a field the data does not have.** Say so to the user. The fix is in their data
  or their tools, not in the ontology.
- **Very long documents.** `--chunk-size 3000` gives smaller tasks; `--skip-irrelevant` leaves out
  chunks with no rule-like wording (listed in the notes of `review.md`).
- **A table inside a document.** A table with an identifier column becomes data automatically; a
  table without one (an approval matrix) is rule text -- extract one rule per row and quote the row.
- **The user has a model API and wants no agent in the loop.** `ontology-anything build ... --llm
  openai` does the same in one pass; `approve` and `gate` are unchanged.
