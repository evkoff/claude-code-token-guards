"""PreToolUse hook: keeps Jira reads small (Jira MCP tools whose names end in jira_search or jira_get_issue).

Denies a read that would pull far more than needed and says which parameter to add.
Claude retries with the parameter; nothing is blocked for good.
Only reads are checked. Writes go through the normal permission rules.
"""
import json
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
    reason = problem(data.get("tool_name") or "", data.get("tool_input") or {})
    if reason:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": f"Read less from Jira: {reason}"}}))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # a broken hook must never block the session
        print(f"atlassian_read_guard: {exc}", file=sys.stderr)
