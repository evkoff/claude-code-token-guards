"""Block a repeat pytest run of a skill when no file of that skill changed.

PreToolUse and PostToolUse hook on Bash. After a pytest run of a skill
(.claude/skills/<name>), PostToolUse stores the newest change time of that
skill's files. Before the next pytest run, PreToolUse compares: if nothing
changed since, the run is denied, because its result is already known.

Why: every repeat run costs tokens, and a note in the memory or in the prompt
did not stop the reruns. A hook cannot be forgotten.
"""

import json
import os
import re
import sys
from pathlib import Path

PYTEST = re.compile(r"\bpytest\b")
SKILL_PATH = re.compile(r"[\w./~-]*\.claude/skills/[\w.-]+")
SKIP_DIRS = {"__pycache__", ".pytest_cache", ".git"}
REASON = (
    "No file of skill {skill} changed since its last test run, so that "
    "run's result stands: report it, do not rerun. Only if that run did not "
    "finish (timeout, crash), delete {stamp} and run again."
)


def project_dir():
    """Return the project folder: the hook's env var, else the current folder."""
    env = os.environ.get("CLAUDE_PROJECT_DIR")
    return Path(env) if env else Path.cwd()


def skill_dir(command, cwd):
    """Return the skill folder the pytest command runs in, or None."""
    for match in SKILL_PATH.findall(command):
        path = Path(os.path.expanduser(match))
        for base in (Path(cwd), project_dir()):
            full = path if path.is_absolute() else base / path
            if full.is_dir():
                return full.resolve()
    parts = Path(cwd).resolve().parts
    for i in range(len(parts) - 2):
        if parts[i] == ".claude" and parts[i + 1] == "skills":
            return Path(*parts[: i + 3])
    return None


def newest_change(folder):
    """Return the newest change time of the skill's files and folders.

    Caches are skipped: pytest rewrites them on every run.
    Folder times are included, so a deleted file counts as a change.
    """
    newest = 0.0
    for root, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        newest = max(newest, os.stat(root).st_mtime)
        for name in files:
            if not name.endswith(".pyc"):
                newest = max(newest, os.stat(os.path.join(root, name)).st_mtime)
    return newest


def main():
    """Record the skill state after a pytest run; deny a rerun with no change."""
    try:
        data = json.load(sys.stdin)
        command = data.get("tool_input", {}).get("command", "")
        if data.get("tool_name") != "Bash" or not PYTEST.search(command):
            return
        folder = skill_dir(command, data.get("cwd") or os.getcwd())
        if folder is None:
            return
        stamp = project_dir() / ".claude" / "token-guards" / "test_stamps" / folder.name
        state = repr(newest_change(folder))
        if data.get("hook_event_name") == "PostToolUse":
            stamp.parent.mkdir(parents=True, exist_ok=True)
            stamp.write_text(state)
        elif stamp.exists() and stamp.read_text() == state:
            print(json.dumps({"hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": REASON.format(
                    skill=folder.name, stamp=stamp),
            }}))
    except Exception:
        return  # a broken guard must never block other work


if __name__ == "__main__":
    main()
