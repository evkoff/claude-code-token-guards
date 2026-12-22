# claude-code-token-guards

Five small Claude Code hooks and one report command that stop wasted tokens. The hooks block repeat test and eval runs, keep Jira reads small, keep a task file in context after compaction, and check edited skills against Anthropic's authoring rules. The command shows token spend per session.

Each script uses only the Python standard library. None of them changes your code.

## Requirements

- Python 3 with only the standard library. Written and run with Python 3.13.9; other versions are not tested.
- Claude Code with hooks. The plugin install needs plugin support.

## Install

As a plugin, inside Claude Code. This registers all five hooks:

```
/plugin marketplace add evkoff/claude-code-token-guards
/plugin install token-guards@token-guards
```

To use only one hook, copy its file and add it to `.claude/settings.json` by hand. This example registers only `test_repeat_guard.py`:

```
git clone https://github.com/evkoff/claude-code-token-guards
mkdir -p .claude/hooks
cp claude-code-token-guards/hooks/test_repeat_guard.py .claude/hooks/
```

```json
{
  "hooks": {
    "PreToolUse": [
      { "matcher": "Bash",
        "hooks": [{ "type": "command",
                    "command": "python3 -I \"$CLAUDE_PROJECT_DIR/.claude/hooks/test_repeat_guard.py\"",
                    "timeout": 10 }] }
    ],
    "PostToolUse": [
      { "matcher": "Bash",
        "hooks": [{ "type": "command",
                    "command": "python3 -I \"$CLAUDE_PROJECT_DIR/.claude/hooks/test_repeat_guard.py\"",
                    "timeout": 10 }] }
    ]
  }
}
```

The event and matcher of each hook are in `hooks/hooks.json`. Copy them from there.

## The tools

| Script | Event and matcher |
|---|---|
| `hooks/test_repeat_guard.py` | PreToolUse and PostToolUse, `Bash` |
| `hooks/eval_guard.py` | PreToolUse, `Bash\|Write\|Agent` |
| `hooks/skill_lint.py` | PostToolUse, `Write\|Edit` |
| `hooks/task_file_hook.py` | UserPromptSubmit; PostToolUse `Write\|Edit`; SessionStart `compact` |
| `hooks/atlassian_read_guard.py` | PreToolUse, tools ending in `jira_search` or `jira_get_issue` |
| `tools/usage_report.py` | a command, not a hook |

### test_repeat_guard.py

**Waste it stops:** running pytest again on a skill when no file of the skill changed. The result is already known.

**When it fires:** after a Bash call that runs `pytest` in a skill folder, it stores the newest change time of the skill's files. Before the next `pytest` run, it denies the call if nothing changed. The deny message tells Claude to report the earlier result.

**Assumes:**
- A skill is a folder `.claude/skills/<name>/`. The command must name that path or run inside it.
- The stamp is written to `.claude/token-guards/test_stamps/<name>` in the project folder. Delete the stamp to allow a rerun after a crash.
- A rerun after a failed or crashed run is not detected. Only the file times are compared.

### eval_guard.py

**Waste it stops:** running an eval case again on a skill text that did not change. Its header says one eval run costs about 70,000 tokens.

**When it fires:** on a Bash, Write or Agent call that names `<skill>-workspace/iteration-<N>`. It denies a new iteration when no file of the skill changed since the last one. It denies a new case run when no part the case covers changed. It also asks for `baseline-reason.txt` before a run of `old_skill`.

**Assumes:**
- Skills in `.claude/skills/<skill>/`, with cases in `evals/<case>/` (a `case.yaml`, or a `prompt.md`), or in `evals/evals.json`.
- A `covers` field in each case, as a list in `case.yaml` or in the `evals.json` entry:

```yaml
name: merge-true-duplicate
covers:
  - SKILL.md#Step 3
  - references/rules.md
  - scripts/
  - root:templates/report.md
```

- `covers` takes a skill file or folder, a heading of a Markdown file (`file.md#Heading`), or a file of the project root (`root:<path>`). A case without `covers` covers the whole skill.
- Runs write their stamps (`skill-hash.txt`, `case-hash.txt`) into `<skill>-workspace/iteration-<N>/`.
- The full rules are in the docstring at the top of the script.

### skill_lint.py

**Waste it stops:** skills that break Anthropic's authoring rules and cost a review round later.

**When it fires:** after a Write or Edit of a file inside `.claude/skills/<name>/`. It prints the problems of that skill, and prints again only when the list changes. It never blocks an edit.

**Checks:** name format and reserved words; description length, tags and person; `SKILL.md` body lines (500) and size (about 5,000 tokens, my own limit); backslash paths; reference files not linked from `SKILL.md`; long reference files with no contents list; fewer than 3 eval cases.

**Assumes:**
- `.claude/skills/<name>/SKILL.md` with a frontmatter.
- Eval cases counted in `evals/evals.json`, or as folders in `evals/`.
- Skills in `~/.claude/skills` and skills that hold a `VERSION` file are skipped.
- `python3 hooks/skill_lint.py <skill folder>` prints the problems of one skill. `--self-test` checks the checker.

### task_file_hook.py

**Waste it stops:** losing exact facts and IDs when Claude Code compacts a long session.

**When it fires:** when a prompt, or a Write or Edit, names `tasks/<name>.md`, it remembers that file for the session. After compaction, it adds the file's text to the context.

**Assumes:**
- Long work is kept in task files `tasks/<name>.md` in the project folder.
- The pointer is stored in `tasks/.active/<session id>`. Pointers older than 30 days are removed.
- Nothing happens when the project has no `tasks/` folder.

### atlassian_read_guard.py

**Waste it stops:** Jira reads that return every field or too many items.

**When it fires:** before a tool whose name ends in `jira_search` or `jira_get_issue`. It denies:
- a search with no `fields`, or with `fields=*all`;
- a search with `limit` above 20;
- an issue read with `fields=*all`, or with `comment_limit` above 20.

The deny message says which parameter to add. Claude then retries.

**Assumes:**
- Jira MCP tools named like those of the `mcp-atlassian` server, with the parameters `fields`, `limit` and `comment_limit`. The matcher in `hooks.json` is `mcp__.*jira_(search|get_issue)$`.
- Confluence tools are not checked.

### usage_report.py

**What it does:** prints token spend of the sessions of one project, weighted by API prices (input 1, cache write 1.25, cache read 0.1, output 5). It counts subagents, and each request once.

```
python3 -I tools/usage_report.py --since 2026-12-01 --until 2026-12-15 --breakdown
python3 -I tools/usage_report.py --project-dir ~/.claude/projects/<folder>
```

**Assumes:**
- Transcripts in `~/.claude/projects/<folder>/`. The default folder is the current folder with every character that is not a letter, a digit or `-` replaced by `-`. Use `--project-dir` to name another.
- Claude Code deletes old transcripts (`cleanupPeriodDays`, default 30). An older window is undercounted. The report prints the oldest transcript it still has.
- `--stop-reasons` lists answers that a Stop hook sent back.

## Tests

```
python3 hooks/skill_lint.py --self-test
```

Only `skill_lint.py` has a self-test. The other scripts have none in this repo.

## License

MIT
