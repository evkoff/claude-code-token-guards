"""Check a skill folder against Anthropic's skill-authoring rules after each edit.

PostToolUse hook for Write|Edit. When the edited file sits inside
<root>/.claude/skills/<name>/, it checks that skill and tells Claude what breaks
the rules. It is silent when the skill is clean, and repeats only when the list
of problems changed, so a long edit batch is not nagged at every step.
It never blocks an edit and never runs tests or evals: our rule is one test run
per change, by whoever made it.

Rules come from Anthropic's page "Skill authoring best practices"
(https://platform.claude.com/docs/en/agents-and-tools/agent-skills/best-practices,
read 25 Nov 2026). The 5,000-token limit for SKILL.md is our own choice, taken from the
Agent Skills overview.

    python3 -I skill_lint.py <folder>         # print the problems; exit code 1 if any
    python3 -I skill_lint.py --self-test      # check the checker on made-up skills

<folder> is one skill (it holds SKILL.md), or a folder of skills: every direct
subfolder with a SKILL.md is checked, and so is every skills/<name>/ inside it.
This works in any agent, in CI or in a git pre-commit hook. Without arguments the
script runs as a Claude Code hook and reads the hook payload from stdin.
"""

import hashlib
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

BODY_LINE_LIMIT = 500
TOKEN_LIMIT = 5000           # our limit; tokens estimated as characters / 4
NAME_MAX = 64
DESCRIPTION_MAX = 1024
TOC_LINE_THRESHOLD = 100
TOC_SEARCH_LINES = 40        # "at the top": the contents heading must be this high
MIN_EVALS = 3
REFERENCE_DIRS = ("references", "reference")
STATE_DIR = Path.home() / ".claude" / "state"
# Skills in the user-level folder are skipped: they may be synced from another place
# at every session start, so an edit there can be lost anyway.
USER_SKILLS = Path.home() / ".claude" / "skills"
SKILL_PATH = re.compile(r"^(.*/\.claude/skills/[^/]+)/")
XML_TAG = re.compile(r"<[A-Za-z/][^>]*>")
FIRST_OR_SECOND_PERSON = re.compile(
    r"\b(I|I'm|I'll|I can|my|we|our)\b|\byou\b", re.IGNORECASE)
CONTENTS_HEADING = re.compile(
    r"^#+\s*(contents|table of contents)\b", re.IGNORECASE)
BACKSLASH_PATH = re.compile(r"\]\([^)]*\\[^)]*\)|\b(references|scripts|evals)\\")


def split_frontmatter(text):
    """Return (frontmatter lines, body lines) of a SKILL.md text."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return [], lines
    for index, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            return lines[1:index], lines[index + 1:]
    return [], lines


def frontmatter_fields(lines):
    """Read top-level YAML keys, joining folded or indented continuation lines.

    A small reader, so the hook needs no PyYAML. Returns {key: [values]}:
    a list, because a key written twice is itself a rule break.
    """
    fields, key = {}, None
    for line in lines:
        match = re.match(r"^([A-Za-z_][\w-]*):\s*(.*)$", line)
        if match:
            key = match.group(1)
            value = match.group(2).strip()
            fields.setdefault(key, []).append("" if value in (">", "|", ">-", "|-") else value)
        elif key and line.startswith((" ", "\t")):
            fields[key][-1] = (fields[key][-1] + " " + line.strip()).strip()
    return {k: [v.strip().strip("\"'") for v in vs] for k, vs in fields.items()}


def count_evals(skill):
    """Count eval cases: entries of evals/evals.json, else case folders in evals/."""
    evals = skill / "evals"
    data_file = evals / "evals.json"
    if data_file.exists():
        try:
            data = json.loads(data_file.read_text())
            return len(data.get("evals", data) if isinstance(data, dict) else data)
        except (ValueError, AttributeError):
            return 0
    if not evals.is_dir():
        return 0
    return sum(1 for p in evals.iterdir() if p.is_dir() and not p.name.startswith(("_", ".")))


def check_frontmatter(skill, front):
    """Problems with the name and description fields."""
    problems = []
    fields = frontmatter_fields(front)
    names, descriptions = fields.get("name", []), fields.get("description", [])
    name = names[0] if names else ""
    if not re.fullmatch(r"[a-z0-9-]+", name) or len(name) > NAME_MAX:
        problems.append(f'name "{name}": only lowercase letters, numbers and hyphens, at most {NAME_MAX}')
    if name and name != skill.name:
        problems.append(f'name "{name}" differs from the folder name "{skill.name}"')
    if re.search(r"anthropic|claude", name, re.IGNORECASE):
        problems.append(f'name "{name}" holds a reserved word (anthropic, claude)')
    if len(descriptions) != 1:
        problems.append(f"{len(descriptions)} description fields; exactly one is required")
    description = descriptions[0] if descriptions else ""
    if not description:
        problems.append("description is empty")
    if len(description) > DESCRIPTION_MAX:
        problems.append(f"description is {len(description)} characters; the limit is {DESCRIPTION_MAX}")
    if XML_TAG.search(name) or XML_TAG.search(description):
        problems.append("name or description holds an XML tag")
    person = FIRST_OR_SECOND_PERSON.search(description)
    if person:
        problems.append(f'description uses "{person.group(0)}"; write it in the third person')
    return problems


def check_references(skill, skill_text):
    """Problems with reference files: not linked from SKILL.md, or long without contents."""
    problems = []
    for folder in REFERENCE_DIRS:
        for ref in sorted((skill / folder).rglob("*.md")):
            relative = ref.relative_to(skill).as_posix()
            short = relative.split("/", 1)[1]
            if relative not in skill_text and short not in skill_text:
                problems.append(f"{relative} is not linked from SKILL.md (keep references one level deep)")
            lines = ref.read_text(errors="replace").splitlines()
            if len(lines) > TOC_LINE_THRESHOLD and not any(
                    CONTENTS_HEADING.match(line) for line in lines[:TOC_SEARCH_LINES]):
                problems.append(f"{relative} has {len(lines)} lines and no contents list at the top")
    return problems


def lint(skill):
    """Return the list of rule breaks of one skill folder, empty when clean."""
    skill = Path(skill)
    text = (skill / "SKILL.md").read_text(errors="replace")
    front, body = split_frontmatter(text)
    problems = check_frontmatter(skill, front)
    if len(body) > BODY_LINE_LIMIT:
        problems.append(f"SKILL.md body has {len(body)} lines; the limit is {BODY_LINE_LIMIT}")
    if len(text) // 4 > TOKEN_LIMIT:
        problems.append(f"SKILL.md is about {len(text) // 4} tokens; our limit is {TOKEN_LIMIT}: move detail to references/")
    if BACKSLASH_PATH.search(text):
        problems.append("SKILL.md has a path with backslashes; use forward slashes")
    problems += check_references(skill, text)
    evals = count_evals(skill)
    if evals < MIN_EVALS:
        problems.append(f"{evals} eval cases; at least {MIN_EVALS} are required")
    return problems


def skill_folder(file_path):
    """Return the skill folder an edited file belongs to, or None when it is not ours to check."""
    match = SKILL_PATH.match(file_path or "")
    if not match:
        return None
    skill = Path(match.group(1))
    if skill.parent.resolve() == USER_SKILLS.resolve():
        return None
    if not (skill / "SKILL.md").exists() or (skill / "VERSION").exists():
        return None  # a VERSION file marks a third-party skill we do not edit
    return skill


def changed_since_last_report(session_id, skill, problems):
    """True when this problem list differs from the one last shown in this session."""
    digest = hashlib.sha1("\n".join(problems).encode()).hexdigest()
    key = hashlib.sha1(str(skill).encode()).hexdigest()[:12]
    state = STATE_DIR / f"skill-lint-{session_id}-{key}"
    if state.exists() and state.read_text() == digest:
        return False
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    state.write_text(digest)
    return True


def hook():
    """Run as a PostToolUse hook: report problems of the edited skill, if any."""
    try:
        data = json.load(sys.stdin)
        skill = skill_folder(data.get("tool_input", {}).get("file_path", ""))
        if not skill:
            return
        problems = lint(skill)
        if not changed_since_last_report(data.get("session_id", "none"), skill, problems):
            return
        if not problems:
            return  # fixed: the state now holds the empty list, nothing to say
        message = (f"Skill {skill.name} breaks Anthropic's skill-authoring rules. "
                   "Fix these in this edit batch; do not rerun tests for this message:\n- "
                   + "\n- ".join(problems))
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PostToolUse", "additionalContext": message}}))
    except Exception:
        return  # a broken check must never block an edit


def find_skills(folder):
    """Return the skill folders under <folder>: itself, or its subfolders with a SKILL.md."""
    folder = Path(folder)
    if (folder / "SKILL.md").is_file():
        return [folder]
    found = []
    for parent in (folder, folder / "skills"):
        if parent.is_dir():
            found += [p for p in sorted(parent.iterdir()) if (p / "SKILL.md").is_file()]
    return found


def cli(folder):
    """Print the problems of every skill found in folder; return the exit code (1 = problems)."""
    skills = find_skills(folder)
    if not skills:
        print(f"no SKILL.md found in {folder} or in its subfolders")
        return 1
    failed = False
    for skill in skills:
        problems = lint(skill)
        failed = failed or bool(problems)
        for problem in problems or ["clean"]:
            print(problem if len(skills) == 1 else f"{skill.name}: {problem}")
    return 1 if failed else 0


def make_skill(root, name, skill_md, files=None):
    """Create a made-up skill folder for the self-test."""
    skill = Path(root) / ".claude" / "skills" / name
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(skill_md)
    for relative, content in (files or {}).items():
        path = skill / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    return skill


def self_test():
    """Check that a clean skill passes and each kind of break is found."""
    good = ("---\nname: good-skill\ndescription: >\n  Builds the report. Use when the user asks for it.\n---\n"
            "Read [references/a.md](references/a.md).\n")
    evals = json.dumps({"evals": [{}, {}, {}]})
    long_ref = "# A\n" + "line\n" * 120
    with tempfile.TemporaryDirectory() as root:
        clean = make_skill(root, "good-skill", good, {
            "references/a.md": "## Contents\n" + "line\n" * 120, "evals/evals.json": evals})
        assert lint(clean) == [], lint(clean)
        bad = make_skill(root, "bad-skill",
                         "---\nname: Bad_Claude\ndescription: I can help you <b>x</b>\n---\n"
                         + "x\n" * 501 + "see [r](references\\b.md)\n" + "y" * 20000,
                         {"references/a.md": long_ref, "evals/one/prompt.md": "x"})
        found = "\n".join(lint(bad))
        for expected in ("lowercase", "differs from the folder", "reserved word", "XML tag",
                         "third person", "body has", "tokens", "backslashes",
                         "not linked", "no contents list", "1 eval cases"):
            assert expected in found, (expected, found)
        vendored = make_skill(root, "vendored", good, {"VERSION": "abc"})
        assert skill_folder(str(vendored / "SKILL.md")) is None
        assert skill_folder(str(clean / "references" / "a.md")) == clean
        assert skill_folder("/tmp/other/file.md") is None
    with tempfile.TemporaryDirectory() as root:
        good_files = {"references/a.md": "## Contents\n" + "line\n" * 120, "evals/evals.json": evals}
        make_skill(root, "good-skill", good, good_files)
        folder = Path(root) / ".claude" / "skills"
        assert [p.name for p in find_skills(folder)] == ["good-skill"]
        assert [p.name for p in find_skills(Path(root) / ".claude")] == ["good-skill"]  # skills/ inside
        assert subprocess.run([sys.executable, "-I", __file__, str(folder)],
                              capture_output=True, text=True).returncode == 0
        make_skill(root, "bad-skill", "---\nname: bad-skill\ndescription: x\n---\nbody\n")
        done = subprocess.run([sys.executable, "-I", __file__, str(folder)],
                              capture_output=True, text=True)
        assert done.returncode == 1 and "bad-skill: " in done.stdout, done.stdout
        assert "good-skill: clean" in done.stdout, done.stdout
        assert cli(Path(root) / "empty-none") == 1
    print("self-test passed")


if __name__ == "__main__":
    if sys.argv[1:] == ["--self-test"]:
        self_test()
    elif sys.argv[1:]:
        sys.exit(cli(sys.argv[1]))
    else:
        hook()
