"""PreToolUse hook: keeps Jira reads small (Jira MCP tools whose names end in jira_search or jira_get_issue).

Denies a read that would pull far more than needed and says which parameter to add.
Claude retries with the parameter; nothing is blocked for good.
Only reads are checked. Writes go through the normal permission rules.

Reads the payload of Claude Code or Codex CLI (tool_name, tool_input) or of Antigravity CLI
(toolCall.name, toolCall.args) and answers in the same format. MCP tool names in
Antigravity are not documented, so the repo has no Antigravity sample entry for it.

    python3 -I atlassian_read_guard.py --self-test
"""
import json
import subprocess
import sys

MAX_SEARCH = 20
MAX_COMMENTS = 20


def problem(tool, args):
    fields = str(args.get("fields") or "").strip()
    if tool.endswith("jira_search"):
        if not fields or fields == "*all":
            return ("pass fields with only what you need, e.g. fields='summary,status,assignee'. "
                    "Without it every description comes back.")
        if int(args.get("limit") or 10) > MAX_SEARCH:
            return f"use limit <= {MAX_SEARCH} and page with start_at if more are needed."
    if tool.endswith("jira_get_issue"):
        if fields == "*all":
            return ("name the fields you need instead of '*all' "
                    "(for example 'summary,status,assignee').")
        if int(args.get("comment_limit") or 10) > MAX_COMMENTS:
            return f"use comment_limit <= {MAX_COMMENTS}."
    return None


def main():
    data = json.load(sys.stdin)
    call = data.get("toolCall")
    agent = "antigravity" if isinstance(call, dict) else "claude"
    try:
        if agent == "antigravity":
            reason = problem(call.get("name") or "", call.get("args") or {})
        else:
            reason = problem(data.get("tool_name") or "", data.get("tool_input") or {})
    except Exception as exc:  # a broken rule must never block the session
        print(f"atlassian_read_guard: {exc}", file=sys.stderr)
        reason = None
    message = f"Read less from Jira: {reason}" if reason else None
    if agent == "antigravity":
        # Never "allow": it would skip the user's permission prompts. {} = no opinion.
        print(json.dumps({"decision": "deny", "reason": message} if message else {}))
    elif message:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": message}}))


def self_test():
    """Check one deny and one no-opinion answer for each payload format."""
    tool = "mcp__x__jira_search"
    cases = {
        "claude": lambda args: {"tool_name": tool, "tool_input": args},
        "antigravity": lambda args: {"toolCall": {"id": "t", "name": tool, "args": args}},
    }
    for agent, build in cases.items():
        def run(args):
            done = subprocess.run([sys.executable, "-I", __file__], input=json.dumps(build(args)),
                                  capture_output=True, text=True)
            return done.stdout.strip()
        denied = json.loads(run({"jql": "x"}))
        if agent == "claude":
            assert denied["hookSpecificOutput"]["permissionDecision"] == "deny", denied
            assert run({"jql": "x", "fields": "summary"}) == ""
        else:
            assert denied["decision"] == "deny" and "fields" in denied["reason"], denied
            assert run({"jql": "x", "fields": "summary"}) == "{}"
    print("self-test passed")


if __name__ == "__main__":
    if sys.argv[1:] == ["--self-test"]:
        self_test()
    else:
        try:
            main()
        except Exception as exc:  # a broken hook must never block the session
            print(f"atlassian_read_guard: {exc}", file=sys.stderr)
