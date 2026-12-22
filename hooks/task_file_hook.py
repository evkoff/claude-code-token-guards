"""Keeps a session's task file (tasks/<task>.md) in context after the history is compacted.

One script, three hook events (see hooks.json):
- UserPromptSubmit: the prompt names tasks/<name>.md  -> that file becomes the session's task file.
- PostToolUse (Write|Edit): Claude wrote tasks/<name>.md -> same.
- SessionStart (compact): the session's task file is added to context, so exact facts survive compaction.

The pointer is tasks/.active/<session_id>, holding the file's path relative to the project.
Prints nothing except on SessionStart, so it costs no context on the other events.
"""
import json
import os
import re
import sys
import time

TASK_FILE = re.compile(r"(?<![\w./-])tasks/[\w.-]+\.md\b")
POINTER_DAYS = 30


def set_pointer(project, session_id, rel):
    if not os.path.isfile(os.path.join(project, rel)):
        return
    folder = os.path.join(project, "tasks", ".active")
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, session_id), "w") as f:
        f.write(rel)
    for name in os.listdir(folder):
        path = os.path.join(folder, name)
        if time.time() - os.path.getmtime(path) > POINTER_DAYS * 86400:
            os.remove(path)


def main():
    data = json.load(sys.stdin)
    event, session_id = data.get("hook_event_name"), data.get("session_id")
    project = os.environ.get("CLAUDE_PROJECT_DIR") or data.get("cwd") or os.getcwd()
    if not session_id or not os.path.isdir(os.path.join(project, "tasks")):
        return

    if event == "UserPromptSubmit":
        found = TASK_FILE.findall(data.get("prompt") or "")
        if found:
            set_pointer(project, session_id, found[-1])

    elif event == "PostToolUse":
        path = (data.get("tool_input") or {}).get("file_path") or ""
        rel = os.path.relpath(path, project) if os.path.isabs(path) else path
        if TASK_FILE.fullmatch(rel):
            set_pointer(project, session_id, rel)

    elif event == "SessionStart":
        pointer = os.path.join(project, "tasks", ".active", session_id)
        if not os.path.isfile(pointer):
            return
        rel = open(pointer).read().strip()
        path = os.path.join(project, rel)
        if not os.path.isfile(path):
            return
        text = open(path, encoding="utf-8").read()
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": (
                f"The conversation was compacted. This session's task file is {rel}. "
                "Its exact facts, IDs and decisions win over the compacted summary. "
                f"Keep updating it as the work goes.\n\n{text}")}}))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # a broken hook must never block the session
        print(f"task_file_hook: {exc}", file=sys.stderr)
