"""Описания инструментов и разбор вызовов из текста."""
from __future__ import annotations

import json
import re
import uuid
from typing import Any


# Разбор вызовов инструментов из текста (запасной путь и режим TOOL_MODE=text)
_TC_BLOCK = re.compile(r"<tool_call>\s*(.*?)\s*</tool_call>", re.S)

_TC_XML = re.compile(r"<function=([\w.\-]+)>(.*?)</function>", re.S)

_TC_PARAM = re.compile(r"<parameter=([\w.\-]+)>\n?(.*?)\n?</parameter>", re.S)

def _coerce(value: str, schema: dict) -> Any:
    t = schema.get("type")
    if t in (None, "string"):
        return value
    try:
        return json.loads(value)
    except Exception:
        return value

def parse_text_calls(content: str, schemas: dict[str, dict]) -> tuple[str, list[dict]]:
    """Достаёт <tool_call> из текста. Поддерживает JSON- и XML-форматы Qwen."""
    calls: list[dict] = []
    for m in _TC_BLOCK.finditer(content):
        body = m.group(1).strip()
        parsed = None
        if body.startswith("{"):
            try:
                obj = json.loads(body)
                args = obj.get("arguments", obj.get("parameters", {}))
                if isinstance(args, str):
                    args = json.loads(args)
                parsed = {"name": obj["name"], "arguments": args or {}}
            except Exception:
                parsed = None
        else:
            fm = _TC_XML.search(body)
            if fm:
                name = fm.group(1)
                props = schemas.get(name, {})
                args = {k: _coerce(v, props.get(k, {})) for k, v in _TC_PARAM.findall(fm.group(2))}
                parsed = {"name": name, "arguments": args}
        if parsed:
            parsed["id"] = "call_" + uuid.uuid4().hex[:8]
            calls.append(parsed)
    clean = _TC_BLOCK.sub("", content).strip()
    return clean, calls

def call_to_xml(name: str, args: dict) -> str:
    s = f"<tool_call>\n<function={name}>\n"
    for k, v in args.items():
        val = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
        s += f"<parameter={k}>\n{val}\n</parameter>\n"
    return s + "</function>\n</tool_call>"

# Описание инструментов
def fn(name: str, desc: str, props: dict, required: tuple = ()) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": desc,
        "parameters": {"type": "object", "properties": props, "required": list(required)}}}

S = {"type": "string"}

TOOLS = [
    fn("web_search", "Search the internet (built-in KoboldCpp search). Returns titles, links and snippets.",
       {"query": S}, ("query",)),
    fn("sandbox_exec", "Run a shell command in an isolated sandbox (Docker, Linux, Python 3, Node.js, git). "
       "Your private working directory /workspace persists (other users cannot see it). "
       "/shared is a folder shared by all users and the MCP servers.",
       {"command": S, "timeout": {"type": "integer", "description": "seconds, default 60, max 600"},
        "mcp": {"type": "boolean", "description": "run in the shared MCP sandbox instead (administrator only), "
                "e.g. to install an MCP server with pip install --user"}},
       ("command",)),
    fn("write_file", "Write a text file into /workspace or /shared (overwrites).",
       {"path": S, "content": S}, ("path", "content")),
    fn("read_file", "Read a text file from /workspace or /shared.",
       {"path": S, "max_chars": {"type": "integer"}}, ("path",)),
    fn("send_file", "Send a non-image file from /workspace or /shared to the user in Telegram. Images cannot be sent.",
       {"path": S, "caption": S}, ("path",)),
    fn("list_skills", "List available Agent Skills with their names, descriptions and scopes. Use this before selecting a skill.", {}),
    fn("read_skill", "Read a skill's SKILL.md or one of its text reference files. Load only the skill relevant to the current task. "
       "`file` defaults to SKILL.md; for a reference use e.g. references/checklist.md. Scope can be user, shared, or builtin.",
       {"name": S, "file": S, "scope": S}, ("name",)),
    fn("create_skill", "Create a reusable personal Agent Skill in /workspace/skills/<name>/SKILL.md. "
       "Provide a concise one-line description and actionable instructions in Markdown. "
       "Optional reference_files are saved under references/; this tool never overwrites an existing skill.",
       {"name": S, "description": S, "instructions": S,
        "reference_files": {"type": "array", "items": {"type": "object", "properties": {
            "path": S, "content": S}, "required": ["path", "content"]}}},
       ("name", "description", "instructions")),
    fn("memory_save", "Save a durable fact or user preference to long-term memory (one self-contained fact per call). "
       "Include other forms people may use when asking (e.g. full and short name, nickname) in the text itself. "
       "Set pinned=true only for a few basic facts about the user that matter in every chat: name, how to address them, "
       "language, city. Pinned facts are always visible to you.",
       {"text": S, "pinned": {"type": "boolean"}}, ("text",)),
    fn("memory_search", "Search long-term memory by meaning and keywords. Results have ids.", {"query": S}, ("query",)),
    fn("memory_delete", "Delete an outdated or wrong memory by id.", {"id": {"type": "integer"}}, ("id",)),
    fn("index_file", "Index a text, .docx or .pdf file from /workspace or /shared so that doc_search can search it. "
       "Use this when asked to index or remember a file you created or downloaded; do NOT read the whole file "
       "or copy it into memory. Files sent by the user are already indexed.",
       {"path": S}, ("path",)),
    fn("doc_search", "Search inside the files the user has sent (indexed automatically). Returns matching excerpts.",
       {"query": S}, ("query",)),
    fn("mcp_search", "Find tools of the connected MCP servers by task description. "
       "Returns ids like server.tool and their arguments. Call before mcp_execute.", {"query": S}, ("query",)),
    fn("mcp_execute", "Call an MCP server tool by the id returned from mcp_search.",
       {"tool": S, "arguments": {"type": "object", "description": "tool arguments"}}, ("tool",)),
    fn("schedule_task", "Schedule a task that the agent will run automatically later and send the result to the user. "
       "`when` is ONE of: a 5-field cron expression (minute hour day month weekday, e.g. '0 9 * * *' = every day at 09:00, "
       "'30 8 * * 1' = Mondays 08:30), or 'every 30 minutes' / 'every 2 hours', or a one-time local date-time like "
       "'2026-12-02 09:00'. Times are in the bot's local time zone (current time is in the [context] block). "
       "`prompt` is the instruction to run: write it as a complete, self-contained request with all details, because the task "
       "runs later without the user and without the conversation history.",
       {"when": S, "prompt": S}, ("when", "prompt")),
    fn("list_tasks", "List this user's scheduled tasks with ids and next run times.", {}),
    fn("cancel_task", "Cancel a scheduled task by id (see list_tasks).", {"id": {"type": "integer"}}, ("id",)),
]

SCHEMAS = {t["function"]["name"]: t["function"]["parameters"]["properties"] for t in TOOLS}

REQUIRED = {t["function"]["name"]: t["function"]["parameters"]["required"] for t in TOOLS}

def text_mode_tool_prompt() -> str:
    specs = "\n".join(json.dumps(t, ensure_ascii=False) for t in TOOLS)
    return (
        "\n\n# Tools\nYou have access to the following functions:\n<tools>\n" + specs + "\n</tools>\n\n"
        "To call a function, reply in exactly this format (values of non-string parameters are JSON):\n"
        "<tool_call>\n<function=function_name>\n<parameter=parameter_name>\nvalue\n</parameter>\n"
        "</function>\n</tool_call>\n"
        "After a call, stop and wait for the result in <tool_response>. You may make several calls in a row "
        "(one per reply). When the task is done, answer the user in Russian as plain text without <tool_call>."
    )
