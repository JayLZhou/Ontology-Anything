"""MCP server (stdio, JSON-RPC 2.0): the agent loop as tools.

``go`` / ``answer`` / ``approve`` / ``gate`` / ``selftest`` do exactly what the
CLI commands of the same name do; ``answer`` saves an agent from writing the
answer file itself.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import IO, Any

from . import __version__, workflow
from .review import ReviewError

SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")

_OUT = {"type": "string", "description": "Output folder of the build (default: onto-out)"}
TOOLS: list[dict[str, Any]] = [
    {
        "name": "go",
        "description": "One turn of the build loop. The first call names the inputs (documents, tables, tool "
                       "definitions); later calls only need `out`. Returns the stage: `waiting_for_answers` with the "
                       "tasks to answer (you are the model), `review` with the failing gate checks, or `done`.",
        "inputSchema": {"type": "object", "properties": {
            "out": _OUT,
            "inputs": {"type": "array", "items": {"type": "string"}, "description": "Files and folders; first call only"},
            "name": {"type": "string", "description": "Name of the ontology"},
            "workers": {"type": "integer", "description": "Extraction tasks issued per turn (default 1)"},
            "chunk_size": {"type": "integer", "description": "Characters per document chunk (default 6000)"},
            "skip_irrelevant": {"type": "boolean", "description": "Leave out chunks without rule-like wording"},
            "today": {"type": "string", "description": "YYYY-MM-DD used to judge effective dates"},
        }},
    },
    {
        "name": "answer",
        "description": "Save your answer to one task of `go`. `answer` is the JSON object the task file asks for. "
                       "Call `go` again afterwards.",
        "inputSchema": {"type": "object", "required": ["key", "answer"], "properties": {
            "out": _OUT,
            "key": {"type": "string", "description": "Task key as listed by `go`, e.g. extract:policy.md#0"},
            "answer": {"type": "object", "description": "The answer object"},
        }},
    },
    {
        "name": "approve",
        "description": "Record decisions and write ontology.yaml and seed.json. Decisions add to earlier ones. "
                       "Conflicts are business decisions: ask the user when the documents do not settle them.",
        "inputSchema": {"type": "object", "properties": {
            "out": _OUT,
            "resolve": {"type": "object", "additionalProperties": {"type": "string"},
                        "description": "Conflict id -> keep:<rule id> | schedule | suggested"},
            "accept_suggestions": {"type": "boolean"},
            "drop": {"type": "array", "items": {"type": "string"}, "description": "Item ids to leave out on purpose"},
            "include_unverified": {"type": "boolean"},
            "reset": {"type": "boolean", "description": "Forget earlier decisions first"},
        }},
    },
    {
        "name": "gate",
        "description": "The definition of done: every check with its findings. The work is finished only when "
                       "`passed` is true.",
        "inputSchema": {"type": "object", "properties": {"out": _OUT}},
    },
    {
        "name": "selftest",
        "description": "Plant broken ontologies in a scratch folder and check that each is refused. Not part of a build.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def call_tool(name: str, args: dict[str, Any]) -> tuple[Any, bool]:
    out = Path(str(args.get("out") or "onto-out"))
    try:
        if name == "go":
            options = {k: args[k] for k in ("name", "workers", "chunk_size", "skip_irrelevant", "today") if k in args}
            inputs = args.get("inputs")
            if inputs is not None and not (isinstance(inputs, list) and all(isinstance(i, str) for i in inputs)):
                return {"error": "inputs must be a list of paths"}, True
            return workflow.go(out, inputs or None, **options), False
        if name == "answer":
            key, answer = args.get("key"), args.get("answer")
            if not isinstance(key, str) or not isinstance(answer, dict):
                return {"error": "`key` must be a string and `answer` an object"}, True
            if not (out / "tasks" / f"{workflow.slug(key)}.md").is_file():
                return {"error": f"no task {key!r} in {out}; call `go` to see the open tasks"}, True
            path = out / "answers" / f"{workflow.slug(key)}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(answer, ensure_ascii=False, indent=2), encoding="utf-8")
            return {"saved": str(path), "next": "call `go` again"}, False
        if name == "approve":
            resolve = args.get("resolve") or {}
            if not isinstance(resolve, dict):
                return {"error": "`resolve` must map conflict ids to choices"}, True
            onto, _seed, log = workflow.approve_project(
                out, resolve={str(k): str(v) for k, v in resolve.items()},
                accept_suggestions=bool(args.get("accept_suggestions")), drop=list(args.get("drop") or []),
                include_unverified=True if args.get("include_unverified") else None, reset=bool(args.get("reset")))
            return {"approved": True, "log": log, "actions": len(onto["action_types"]),
                    "rules": sum(len(a["rules"]) for a in onto["action_types"].values()),
                    "next": "call `gate`"}, False
        if name == "gate":
            return workflow.run_gate(out), False
        if name == "selftest":
            cases = workflow.selftest()
            return {"ok": all(c["ok"] for c in cases), "cases": cases}, not all(c["ok"] for c in cases)
    except (ReviewError, FileNotFoundError) as exc:
        return {"error": str(exc)}, True
    return {"error": f"unknown tool {name!r}"}, True


def handle(message: Any) -> dict[str, Any] | None:
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
        return _error(None, -32600, "invalid request")
    msg_id = message.get("id")
    if "id" not in message:  # notification
        return None
    params = message.get("params", {})
    if not isinstance(params, dict):
        return _error(msg_id, -32602, "params must be an object")
    method = message["method"]
    try:
        if method == "initialize":
            requested = params.get("protocolVersion")
            result: Any = {
                "protocolVersion": requested if requested in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0],
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "ontology-anything", "version": __version__},
                "instructions": "Build an ontology layer from documents, tables and tool definitions. Call `go`, "
                                "answer the tasks it returns with `answer`, repeat, then `approve` and `gate`. "
                                "You are the model; the work is done only when `gate` passes.",
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            arguments = params.get("arguments", {})
            if not isinstance(arguments, dict):
                return _error(msg_id, -32602, "arguments must be an object")
            payload, is_error = call_tool(str(params.get("name", "")), arguments)
            text = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
            result = {"content": [{"type": "text", "text": text}], "isError": is_error, "structuredContent": payload}
        else:
            return _error(msg_id, -32601, f"method not found: {method}")
    except Exception as exc:  # noqa: BLE001 - never crash the stdio loop
        return _error(msg_id, -32603, f"internal error: {type(exc).__name__}: {exc}")
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _error(msg_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def serve(stdin: IO[str] | None = None, stdout: IO[str] | None = None) -> None:
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except (ValueError, RecursionError):
            response: Any = _error(None, -32700, "parse error")
        else:
            if isinstance(message, list):  # batch
                response = [r for r in (handle(m) for m in message) if r] or (
                    _error(None, -32600, "invalid request") if not message else None)
            else:
                response = handle(message)
        if response:
            stdout.write(json.dumps(response, ensure_ascii=False, default=str) + "\n")
            stdout.flush()
