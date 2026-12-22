"""Block a repeat pytest run of a skill when no file of that skill changed.

PreToolUse and PostToolUse hook on the shell tool. After a pytest run of a skill
(.claude/skills/<name> or .agents/skills/<name>), PostToolUse stores the newest
change time of that skill's files. Before the next pytest run, PreToolUse
compares: if nothing changed since, the run is denied, because its result is
already known.

Works with Claude Code and Codex CLI (matcher Bash; Codex uses the Claude Code
payload format) and with Antigravity CLI (matcher run_command).
The payload format is detected, and the answer uses the same format.

Why: every repeat run costs tokens, and a note in the memory or in the prompt
did not stop the reruns. A hook cannot be forgotten.

    python3 -I test_repeat_guard.py --self-test
"""

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

PYTEST = re.compile(r"\bpytest\b")
SKILL_PATH = re.compile(r"[\w./~-]*\.(?:claude|agents)/skills/[\w.-]+")
SKIP_DIRS = {"__pycache__", ".pytest_cache", ".git"}
REASON = (
    "No file of skill {skill} changed since its last test run, so that "
    "run's result stands: report it, do not rerun. Only if that run did not "
    "finish (timeout, crash), delete {stamp} and run again."
)


def detect(data):
    """Read a hook payload of either agent into one plain dict, or None if unknown.

    Claude Code: tool_name, tool_input, hook_event_name.
    Antigravity: toolCall (name, args), hookEventName, error only when the tool failed.
    Keys of the result: agent, command, event, cwd, project, failed.
    """
    if "toolCall" in data:
        call = data.get("toolCall") or {}
        paths = data.get("workspacePaths") or [None]
        return {"agent": "antigravity",
                "command": ((call.get("args") or {}).get("CommandLine") or ""
                            if call.get("name") == "run_command" else ""),
                "event": data.get("hookEventName"), "cwd": data.get("cwd"),
                "project": data.get("cwd") or paths[0], "failed": bool(data.get("error"))}
    if data.get("tool_name") == "Bash":
        return {"agent": "claude",
                "command": (data.get("tool_input") or {}).get("command", ""),
                "event": data.get("hook_event_name"), "cwd": data.get("cwd"),
                "project": data.get("cwd"), "failed": False}
    return None


def answer(agent, reason=None):
    """Return the hook answer in the agent's own format, or None to print nothing.

    Claude Code: silence means no opinion. Antigravity: {} means no opinion.
    Never "allow": it would skip the user's permission prompts.
    """
    if agent == "claude":
        if not reason:
            return None
        return {"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason}}
    if agent == "antigravity":
        return {"decision": "deny", "reason": reason} if reason else {}
    return None


def project_dir(call):
    """Return the project folder: env var, else payload cwd, else first workspace, else cwd."""
    env = os.environ.get("CLAUDE_PROJECT_DIR")
    if env:
        return Path(env)
    return Path(call["project"]) if call.get("project") else Path.cwd()


def skill_dir(command, cwd, project):
    """Return the skill folder the pytest command runs in, or None."""
    for match in SKILL_PATH.findall(command):
        path = Path(os.path.expanduser(match))
        for base in (Path(cwd), project):
            full = path if path.is_absolute() else base / path
            if full.is_dir():
                return full.resolve()
    parts = Path(cwd).resolve().parts
    for i in range(len(parts) - 2):
        if parts[i] in (".claude", ".agents") and parts[i + 1] == "skills":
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


def decide(call):
    """Apply the rule. Record the state after a run; return a deny reason or None."""
    if not PYTEST.search(call["command"]):
        return None
    cwd = call["cwd"] or os.getcwd()
    project = project_dir(call)
    folder = skill_dir(call["command"], cwd, project)
    if folder is None:
        return None
    # The stamp sits next to the skills folder in use (.claude or .agents), so a
    # Codex or Antigravity project gets no .claude folder.
    base = folder.parent.parent.name
    if base not in (".claude", ".agents"):
        base = ".agents" if call["agent"] == "antigravity" else ".claude"
    stamp = project / base / "token-guards" / "test_stamps" / folder.name
    state = repr(newest_change(folder))
    if call["event"] == "PostToolUse":
        if not call["failed"]:  # a failed run is not a result worth keeping
            stamp.parent.mkdir(parents=True, exist_ok=True)
            stamp.write_text(state)
    elif stamp.exists() and stamp.read_text() == state:
        return REASON.format(skill=folder.name, stamp=stamp)
    return None


def main():
    """Read the payload, apply the rule, print the answer in the payload's format."""
    agent = None
    reason = None
    try:
        call = detect(json.load(sys.stdin))
        if call:
            agent = call["agent"]
            reason = decide(call)
    except Exception:
        reason = None  # a broken guard must never block other work
    out = answer(agent, reason)
    if out is not None:
        print(json.dumps(out))


def run_hook(payload, project, claude_env):
    """Run this script as a hook for the self-test; return its stdout."""
    env = {k: v for k, v in os.environ.items() if k != "CLAUDE_PROJECT_DIR"}
    if claude_env:
        env["CLAUDE_PROJECT_DIR"] = str(project)
    done = subprocess.run([sys.executable, "-I", __file__], input=json.dumps(payload),
                          capture_output=True, text=True, env=env, cwd=str(project))
    return done.stdout.strip()


def make_payload(agent, project, event, error=None):
    """Build a made-up payload of one agent for the self-test."""
    if agent in ("claude", "codex"):  # Codex uses the Claude Code payload format
        base = ".claude" if agent == "claude" else ".agents"
        return {"tool_name": "Bash", "hook_event_name": event, "cwd": str(project),
                "tool_input": {"command": f"pytest {base}/skills/demo"}}
    payload = {"hookEventName": event, "cwd": str(project), "workspacePaths": [str(project)],
               "toolCall": {"id": "t1", "name": "run_command",
                            "args": {"CommandLine": "pytest .agents/skills/demo"}}}
    if error:
        payload["error"] = error
    return payload


def self_test():
    """Check all payload formats: deny a rerun, allow after a change, no stamp after a failure."""
    for agent, base in (("claude", ".claude"), ("codex", ".agents"), ("antigravity", ".agents")):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp).resolve()
            skill = project / base / "skills" / "demo"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text("x")
            stamp = project / base / "token-guards" / "test_stamps" / "demo"
            claude = agent in ("claude", "codex")  # same payload and answer format
            env = agent == "claude"  # only Claude Code sets CLAUDE_PROJECT_DIR
            no_opinion = "" if claude else "{}"
            pre = lambda: run_hook(make_payload(agent, project, "PreToolUse"), project, env)
            post = lambda err=None: run_hook(
                make_payload(agent, project, "PostToolUse", err), project, env)
            assert pre() == no_opinion, (agent, "first run", pre())
            if not claude:  # Claude Code payloads carry no error field; its behaviour is unchanged
                assert post("exit status 1") == no_opinion and not stamp.exists(), "failed run wrote a stamp"
            assert post() == no_opinion and stamp.exists(), (agent, "stamp")
            denied = json.loads(pre())
            if claude:
                assert denied["hookSpecificOutput"]["permissionDecision"] == "deny", denied
            else:
                assert denied["decision"] == "deny" and "demo" in denied["reason"], denied
            later = os.stat(skill / "SKILL.md").st_mtime + 100
            os.utime(skill / "SKILL.md", (later, later))
            assert pre() == no_opinion, (agent, "rerun after a change")
            other = run_hook({"toolCall": {"name": "view_file", "args": {}}} if not claude
                             else {"tool_name": "Read", "tool_input": {}}, project, env)
            assert other == ("{}" if not claude else ""), (agent, "other tool", other)
    print("self-test passed")


if __name__ == "__main__":
    if sys.argv[1:] == ["--self-test"]:
        self_test()
    else:
        main()
