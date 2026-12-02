"""Install for coding agents (``setup``) and check the installation (``doctor``)."""

from __future__ import annotations

import importlib
import json
import os
import shutil
import sys
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent / "skill"
MCP_ENTRY = {"command": "ontology-anything", "args": ["mcp"]}


def mcp_entry() -> dict:
    """How an agent should start the server: by name when it is on PATH, else through this interpreter."""
    if shutil.which("ontology-anything"):
        return MCP_ENTRY
    return {"command": sys.executable, "args": ["-m", "ontology_anything", "mcp"]}
_START, _END = "<!-- ontology-anything:start -->", "<!-- ontology-anything:end -->"
AGENTS_BLOCK = f"""{_START}
## Ontology layer

Business rules for this project's agents are built with `ontology-anything` and enforced by
`nano-onto`. To build or update the ontology from documents, spreadsheets or tool definitions,
follow `.agents/skills/ontology-anything/SKILL.md`: run `ontology-anything go <inputs> -o onto-out`,
answer the tasks it lists, and call it done only when `ontology-anything gate onto-out` passes.
{_END}
"""


def _copy_skill(target: Path) -> str:
    target.mkdir(parents=True, exist_ok=True)
    for source in SKILL_DIR.glob("*.md"):
        shutil.copyfile(source, target / source.name)
    return f"skill -> {target}"


def _merge_mcp(path: Path) -> str:
    """Add our server to an ``mcpServers`` file without touching the other entries."""
    data: dict = {}
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            return f"left {path} alone: it is not valid JSON (add the server by hand, see docs/agents.md)"
        if not isinstance(data, dict):
            return f"left {path} alone: unexpected layout"
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        return f"left {path} alone: unexpected layout"
    entry = mcp_entry()
    if servers.get("ontology-anything") == entry:
        return f"MCP server already in {path}"
    servers["ontology-anything"] = entry
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return f"MCP server -> {path}"


def _agents_md(path: Path) -> str:
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    if _START in text and _END in text:
        head, rest = text.split(_START, 1)
        text = head + AGENTS_BLOCK.rstrip("\n") + rest.split(_END, 1)[1]
        verb = "updated the section in"
    else:
        text = (text.rstrip("\n") + "\n\n" if text.strip() else "") + AGENTS_BLOCK
        verb = "added a section to"
    path.write_text(text, encoding="utf-8")
    return f"{verb} {path}"


def setup(root: Path, global_: bool = False) -> list[str]:
    """Write the skill and the MCP entry; returns one line per thing done.

    Project scope (default): ``.claude/skills`` and ``.agents/skills`` for the
    skill, ``.mcp.json`` and ``.cursor/mcp.json`` for the server, and a short
    section in ``AGENTS.md``. ``global_`` installs only the skill, under the
    home folder, and changes no agent's configuration.
    """
    if global_:
        home = Path.home()
        return [_copy_skill(home / ".claude" / "skills" / "ontology-anything"),
                _copy_skill(home / ".agents" / "skills" / "ontology-anything"),
                "MCP server: not configured globally; run `ontology-anything setup` inside a project, "
                "or add {\"command\": \"ontology-anything\", \"args\": [\"mcp\"]} to your agent's MCP settings"]
    root = Path(root).resolve()
    done = [
        _copy_skill(root / ".claude" / "skills" / "ontology-anything"),
        _copy_skill(root / ".agents" / "skills" / "ontology-anything"),
        _merge_mcp(root / ".mcp.json"),
    ]
    if (root / ".cursor").is_dir():
        done.append(_merge_mcp(root / ".cursor" / "mcp.json"))
    done.append(_agents_md(root / "AGENTS.md"))
    if shutil.which("ontology-anything") is None:
        done.append(f"note: `ontology-anything` is not on PATH, so the MCP entry starts it as `{sys.executable} -m "
                    "ontology_anything mcp`; in the shell, use that form or activate this environment")
    return done


def doctor(root: Path) -> list[tuple[bool, str, str]]:
    """``(ok, name, detail)`` for everything a build can depend on."""
    root = Path(root).resolve()
    checks: list[tuple[bool, str, str]] = []
    ok = sys.version_info >= (3, 10)
    checks.append((ok, "python", sys.version.split()[0] + ("" if ok else " -- 3.10 or newer is required")))
    try:
        nano = importlib.import_module("nano_onto")
        checks.append((True, "nano-onto", getattr(nano, "__version__", "installed")))
    except ImportError:
        checks.append((False, "nano-onto", "missing: pip install git+https://github.com/JayLZhou/nano-ontology.git"))
    on_path = shutil.which("ontology-anything")
    checks.append((True, "command on PATH",
                   on_path or f"not found; use `{sys.executable} -m ontology_anything` or activate this environment"))
    for module, what, extra in (("openpyxl", ".xlsx tables", "office"), ("pypdf", ".pdf documents", "office"),
                                ("docx", ".docx documents", "office"),
                                ("docling", "layout-aware parsing (--parser docling)", "docling")):
        try:
            importlib.import_module(module)
            checks.append((True, what, "available"))
        except ImportError:
            checks.append((True, what, f"not installed (optional): pip install \"ontology-anything[{extra}]\""))
    key = bool(os.environ.get("OA_API_KEY") or os.environ.get("OPENAI_API_KEY"))
    checks.append((True, "model API key", "set" if key else
                   "not set -- only needed for `build --llm openai`; `go` uses your coding agent instead"))
    skills = [p for p in (root / ".claude" / "skills" / "ontology-anything" / "SKILL.md",
                          root / ".agents" / "skills" / "ontology-anything" / "SKILL.md",
                          Path.home() / ".claude" / "skills" / "ontology-anything" / "SKILL.md") if p.is_file()]
    if skills:
        current = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
        old = [str(p) for p in skills if p.read_text(encoding="utf-8") != current]
        checks.append((not old, "agent skill", "installed" if not old else
                       f"out of date in {', '.join(old)}: run `ontology-anything setup` again"))
    else:
        checks.append((False, "agent skill", f"not installed for {root}: run `ontology-anything setup`"))
    mcp = root / ".mcp.json"
    try:
        entry = json.loads(mcp.read_text(encoding="utf-8"))["mcpServers"]["ontology-anything"]
        configured = entry == MCP_ENTRY and bool(on_path) or (
            isinstance(entry, dict) and Path(str(entry.get("command"))).exists())
    except (OSError, ValueError, KeyError, TypeError):
        configured = False
    checks.append((bool(configured), "MCP server entry", str(mcp) if configured else
                   f"missing from {mcp} or pointing at a command that does not exist: run `ontology-anything setup` "
                   "(the CLI works without it)"))
    return checks
