"""PreToolUse hook: block an eval run whose result is already known.

An eval run costs about 70k tokens. Running a case again on the same skill text gives a
result that is already known, so the second run is waste.

The hook acts on a Bash, Write or Agent call that names `<skill>-workspace/iteration-<N>`.
Three checks:
1. Iteration. A call that names a new `iteration-<N>` folder is denied when no file of
   the skill folder changed since the latest earlier iteration (`skill-hash.txt`).
   A call that names a known case goes to check 2 instead.
2. Case. A new `iteration-<N>/<case>/` folder is denied when no part the case covers
   changed since its latest earlier run (`<case>/case-hash.txt`). The check runs even
   when the iteration folder exists: cases are started one by one. A case covers:
   - always: the SKILL.md frontmatter and the text before its first heading, and its
     own definition (its folder under evals/, or its evals.json entry and the files the
     entry lists);
   - the parts in its `covers` field: a skill file or folder (`references/a.md`,
     `scripts/`), a section of a Markdown file (`SKILL.md#Step 3: Score`), or a file of
     the project root (`root:templates/report.md`, `root:scripts/build.py`);
   - every file linked from a covered Markdown part, one level deep.
   A heading that is not found counts as its whole file. A case without `covers`, or
   with a path that does not exist, covers the whole skill folder except the other
   cases' definitions. A case with no earlier run always runs.
3. Baseline. A new `<case>/old_skill/` needs `<case>/baseline-reason.txt` first: which
   rewrite, at least 20 characters, and the path of the old skill's snapshot folder.
   A new `<case>/without_skill/` is denied while the case definition is the same as at
   its latest earlier run without the skill (that run does not depend on the skill).

Only a real start writes the stamps: a Write call, an Agent call, or a Bash call that
writes (mkdir, cp, mv, touch, tee, rsync, a redirect `>`). A Bash call that only reads
writes nothing. A failed run can run again after its stamp
`iteration-<M>/<case>/case-hash.txt` is deleted.

The skills folder is the first of these that holds the skill:
1. the folder in the call, when the call names the full path (`/...` or `~/...`);
2. the skills folder of CLAUDE_PROJECT_DIR (or of the current folder).
So a call that names the workspace by a relative path such as `../X/.claude/skills/`
is still checked. An unknown skill, case or covered part never blocks: the hook tells
Claude, so the gap gets fixed.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from pathlib import Path

# The optional prefix is an absolute or ~/ path that ends in /.claude/skills. It starts at
# the first "/" or "~/", so a JSON-escaped newline, a backtick or a bracket before it is left out.
ITERATION = re.compile(
    r"(?:((?:/|~/)[^\s\"'=`,()\\]*/\.claude/skills)/)?"
    r"([A-Za-z0-9_.-]+)-workspace/iteration-(\d+)"
    r"(?:/([A-Za-z0-9_-]+)(?![A-Za-z0-9_.-])"
    r"(?:/(old_skill|without_skill|with_skill)(?![A-Za-z0-9_.-]))?)?")
SKIP = {"__pycache__", ".DS_Store"}
HASH_FILE = "skill-hash.txt"
CASE_FILE = "case-hash.txt"
REASON_FILE = "baseline-reason.txt"
REASON_MIN = 20
# A Bash command writes when it runs one of these, or redirects into a file
# (not into /dev/null, not `2>&1`).
WRITES = re.compile(r"(^|[\s;&|(])(mkdir|cp|mv|touch|tee|rsync)\s|\d?>>?\s*(?!&|/dev/null)[^\s&]")
HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
# A Markdown link target, or a bare path into a folder that holds skill or root files.
LINK = re.compile(r"\]\(([^)\s#]+)|\b((?:references?|scripts|assets|templates)/[A-Za-z0-9_./-]*[A-Za-z0-9_-])")


def is_start(tool_name: str, text: str) -> bool:
    """True when the call can create the run: Write, Agent, or a Bash call that writes."""
    return tool_name != "Bash" or bool(WRITES.search(text))


def skill_hash(skill_dir: Path) -> str:
    """Fingerprint of every file in the skill folder: its relative path and its bytes."""
    h = hashlib.sha256()
    for p in sorted(skill_dir.rglob("*")):
        if p.is_file() and not SKIP.intersection(p.relative_to(skill_dir).parts):
            h.update(str(p.relative_to(skill_dir)).encode() + b"\0")
            h.update(p.read_bytes() + b"\0")
    return h.hexdigest()


def last_hash(workspace: Path, n: int) -> tuple[int, str] | None:
    """The latest iteration before n that recorded a skill hash, with that hash."""
    for m in range(n - 1, 0, -1):
        f = workspace / f"iteration-{m}" / HASH_FILE
        if f.is_file():
            return m, f.read_text().strip()
    return None


def folder_files(folder: Path, skip=lambda rel: False) -> dict:
    """Every file under a folder by its relative path, with its bytes."""
    out = {}
    for p in sorted(folder.rglob("*")):
        rel = p.relative_to(folder)
        if p.is_file() and not SKIP.intersection(rel.parts) and not skip(rel):
            out[rel.as_posix()] = p.read_bytes()
    return out


def digest(parts: dict) -> str:
    """Fingerprint of labelled parts, independent of their order."""
    h = hashlib.sha256()
    for label in sorted(parts):
        h.update(label.encode() + b"\0" + parts[label] + b"\0")
    return h.hexdigest()


def headings(lines: list) -> list:
    """(line index, level, title) of every Markdown heading outside code fences."""
    found, fence = [], False
    for i, line in enumerate(lines):
        if line.lstrip().startswith(("```", "~~~")):
            fence = not fence
            continue
        match = HEADING.match(line)
        if match and not fence:
            found.append((i, len(match.group(1)), match.group(2).strip()))
    return found


def section(text: str, heading: str) -> str | None:
    """The text from a heading to the next heading of the same or a higher level."""
    lines = text.splitlines()
    marks = headings(lines)
    for k, (i, level, title) in enumerate(marks):
        if title.lower() == heading.strip().lower():
            end = next((j for j, lv, _ in marks[k + 1:] if lv <= level), len(lines))
            return "\n".join(lines[i:end])
    return None


def preamble(text: str) -> str:
    """The frontmatter and the text before the first heading: every case depends on it."""
    lines = text.splitlines()
    marks = headings(lines)
    return "\n".join(lines[:marks[0][0] if marks else len(lines)])


def slug(text) -> str:
    """The run-folder name skill-creator makes from an eval name."""
    return re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-")


def yaml_item(raw: str) -> str:
    """One YAML list item: the text inside its quotes, or the plain text before a ` #` comment."""
    raw = raw.strip()
    quoted = re.match(r"^\"([^\"]*)\"|^'([^']*)'", raw)
    if quoted:
        return quoted.group(1) if quoted.group(1) is not None else quoted.group(2)
    return raw.split(" #", 1)[0].strip()


def yaml_covers(text: str) -> list | None:
    """The `covers` list of a case.yaml, read without PyYAML: a block list or [a, b]."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        match = re.match(r"^covers:\s*(.*)$", line)
        if not match:
            continue
        inline = match.group(1).strip()
        if inline.startswith("["):
            body = inline[1:inline.rfind("]")] if "]" in inline else inline[1:]
            return [yaml_item(x) for x in re.findall(r"\"[^\"]*\"|'[^']*'|[^,]+", body) if x.strip()]
        items = []
        for nxt in lines[i + 1:]:
            item = re.match(r"^\s*-\s+(.*)$", nxt)
            if item:
                items.append(yaml_item(item.group(1)))
            elif nxt.strip() and not nxt.startswith((" ", "\t")):
                break
        return items
    return None


def load_cases(skill_dir: Path) -> dict:
    """Every eval case of a skill by its run-folder name: definition, covers, case folder."""
    cases, evals = {}, skill_dir / "evals"
    if not evals.is_dir():
        return cases
    for folder in sorted(p for p in evals.iterdir() if p.is_dir()):
        yaml_file = folder / "case.yaml"
        if not yaml_file.is_file() and not (folder / "prompt.md").is_file():
            continue
        text = yaml_file.read_text(errors="replace") if yaml_file.is_file() else ""
        match = re.search(r"^name:\s*(.+)$", text, re.MULTILINE)
        case = {"definition": {f"evals/{folder.name}/{k}": v for k, v in folder_files(folder).items()},
                "covers": yaml_covers(text), "folder": folder.name}
        name = match.group(1).strip().strip("\"'") if match else folder.name
        for key in (name, folder.name, slug(name), f"eval-{slug(name)}"):
            cases.setdefault(key, case)
    data_file = evals / "evals.json"
    try:
        data = json.loads(data_file.read_text()) if data_file.is_file() else []
    except ValueError:
        data = []
    for entry in data.get("evals", []) if isinstance(data, dict) else data:
        if not isinstance(entry, dict):
            continue
        definition = {f"evals.json#{entry.get('id')}": json.dumps(entry, sort_keys=True).encode()}
        for name in entry.get("files") or []:
            for base in (skill_dir, evals):
                p = base / str(name)
                if p.is_file():
                    definition[f"file:{name}"] = p.read_bytes()
                    break
                if p.is_dir():
                    definition.update({f"file:{name}/{k}": v for k, v in folder_files(p).items()})
                    break
        covers = entry.get("covers")
        case = {"definition": definition, "folder": None,
                "covers": [covers] if isinstance(covers, str) else covers}
        name, eid = slug(entry.get("eval_name") or ""), entry.get("id")
        for key in (name, f"eval-{name}", f"eval-{eid}", f"eval-{eid}-{name}"):
            if key and key != "eval-":
                cases.setdefault(key, case)
    return cases


def rest_of_skill(skill_dir: Path, cases: dict) -> dict:
    """Every skill file except the case definitions: what a case without `covers` covers."""
    folders = {c["folder"] for c in cases.values() if c["folder"]}

    def skip(rel):
        parts = rel.parts
        return parts[:1] == ("evals",) and len(parts) > 1 and (parts[1] == "evals.json" or parts[1] in folders)
    return {f"skill:{k}": v for k, v in folder_files(skill_dir, skip).items()}


def covered_parts(skill_dir: Path, root: Path, case: dict, cases: dict) -> tuple[dict, list]:
    """The parts one case covers, by label, and notes on parts that did not resolve."""
    skill_md = skill_dir / "SKILL.md"
    parts = {"SKILL.md#preamble": preamble(skill_md.read_text(errors="replace")).encode()}
    parts.update(case["definition"])
    if case["covers"] is None:
        parts.update(rest_of_skill(skill_dir, cases))
        return parts, []
    notes, texts = [], []
    for item in (str(x).strip() for x in case["covers"]):
        base, rel = (root, item[len("root:"):]) if item.startswith("root:") else (skill_dir, item)
        path, _, heading = rel.partition("#")
        target = base / path
        if target.is_file() and heading:
            whole = target.read_text(errors="replace")
            text = section(whole, heading)
            if text is None:
                notes.append(f'heading "{heading}" is not in {path}: the whole file counts')
                text = whole
            parts[item] = text.encode()
            texts.append((target.parent, text))
        elif target.is_file():
            parts[item] = target.read_bytes()
            if target.suffix == ".md":
                texts.append((target.parent, target.read_text(errors="replace")))
        elif target.is_dir():
            parts.update({f"{item}/{k}": v for k, v in folder_files(target).items()})
        else:
            notes.append(f"{item} does not exist: the whole skill counts")
            parts.update(rest_of_skill(skill_dir, cases))
    for here, text in texts:
        for link in {a or b for a, b in LINK.findall(text)}:
            for base, label in ((here, ""), (skill_dir, ""), (root, "root:")):
                p = base / link
                if p.is_file():
                    parts.setdefault(f"link:{label}{p.relative_to(root) if label else link}", p.read_bytes())
                    break
    return parts, notes


def last_case_stamp(workspace: Path, n: int, names: list, arm: str = "") -> tuple[int, list, str] | None:
    """The latest run of a case before iteration n (with that arm folder, if named).

    A case can have several run-folder names (its name, slug, eval-<id>-<name>), so every name is
    searched. Returns (iteration, stamp lines, folder name)."""
    for m in range(n - 1, 0, -1):
        for name in names:
            f = workspace / f"iteration-{m}" / name / CASE_FILE
            if f.is_file() and (not arm or (f.parent / arm).is_dir()):
                return m, f.read_text().split(), name
    return None


def baseline_reason_ok(run: Path, workspace: Path) -> bool:
    """True when the case has a reason file that names the old skill's snapshot folder."""
    f = run / REASON_FILE
    text = f.read_text(errors="replace").strip() if f.is_file() else ""
    if len(text) < REASON_MIN:
        return False
    for token in re.findall(r"[A-Za-z0-9_./~-]+", text):
        folder = Path(token).expanduser() if token.startswith(("/", "~")) else workspace / token
        if token not in (".", "..") and folder.is_dir() and (
                (folder / "SKILL.md").is_file() or any(folder.glob("*/SKILL.md"))):
            return True
    return False


def skills_base(prefix: str, skill: str, skills_dirs: tuple) -> Path:
    """Pick the skills folder for one workspace: the first one that holds the skill.
    The path in the call comes first. A relative path such as `../X/.claude/skills/` reads
    as the false absolute path `/X/.claude/skills`; it holds no skill, so the folders follow.
    """
    named = (Path(prefix).expanduser(),) if prefix else ()
    for folder in (*named, *skills_dirs):
        if (folder / skill / "SKILL.md").is_file():
            return folder
    return (*named, *skills_dirs)[0]


def check(text: str, skills_dir: Path, tool_name: str = "Bash") -> tuple[str | None, list]:
    """Return (deny reason or None, notes for Claude) for one tool call."""
    start = is_start(tool_name, text)
    notes, writes = [], []
    for prefix, skill, num, case_name, arm in sorted(set(ITERATION.findall(text))):
        base = skills_base(prefix, skill, (skills_dir,))
        n, skill_dir, workspace = int(num), base / skill, base / f"{skill}-workspace"
        if not (skill_dir / "SKILL.md").is_file():
            notes.append(f"eval_guard: no skill folder {skill_dir}, so this call was not checked. "
                         "Name the workspace by its full path.")
            continue
        iteration = workspace / f"iteration-{n}"
        cases = load_cases(skill_dir) if case_name else {}
        case = cases.get(case_name)
        if not iteration.exists():
            current = skill_hash(skill_dir)
            prev = last_hash(workspace, n)
            # A call that names a known case is left to the finer case check: a case can
            # cover root files (templates, hooks) that the skill-folder hash does not see.
            if prev and prev[1] == current and case is None:
                return (f"Eval iteration-{n} of {skill} is blocked: no file of .claude/skills/{skill}/ "
                        f"changed since iteration-{prev[0]}, so its result is already known. "
                        "Change the skill or its eval cases first."), []
            writes.append((iteration / HASH_FILE, current + "\n"))
        if not case_name:
            continue
        if case is None:
            notes.append(f"eval_guard: {case_name} is not an eval case of {skill} (no evals/ folder or "
                         "evals.json eval_name of that name), so it was not checked.")
            continue
        parts, part_notes = covered_parts(skill_dir, base.parents[1], case, cases)
        covered, definition = digest(parts), digest(case["definition"])
        run = iteration / case_name
        what = "the whole skill" if case["covers"] is None else ", ".join(map(str, case["covers"])) or "nothing listed"
        names = [case_name] + sorted(k for k, v in cases.items() if v is case and k != case_name)
        if not run.exists():
            prev = last_case_stamp(workspace, n, names)
            if prev and prev[1][:1] == [covered]:
                return (f"Eval case {case_name} of {skill} is blocked in iteration-{n}: no part it covers "
                        f"({what}, plus the SKILL.md preamble and the case itself) changed since "
                        f"iteration-{prev[0]}, so its result is already known. To run it, change a covered "
                        "part, or add the changed part to its `covers`. If the run in "
                        f"iteration-{prev[0]} failed, delete iteration-{prev[0]}/{prev[2]}/{CASE_FILE}."), []
            writes.append((run / CASE_FILE, f"{covered}\n{definition}\n"))
            notes += [f"eval_guard, case {case_name}: {x}. Fix its `covers`." for x in part_notes]
        if arm == "old_skill" and not (run / arm).exists() and not baseline_reason_ok(run, workspace):
            return (f"Baseline run (old_skill) of case {case_name} of {skill} is blocked: a baseline runs "
                    "only for a new skill or after a big rewrite (the SKILL.md body or the case's covered "
                    f"parts rewritten by more than half). For a rewrite, first write "
                    f"iteration-{n}/{case_name}/{REASON_FILE}: which rewrite, and the path of the old "
                    "skill's snapshot folder."), []
        if arm == "without_skill" and not (run / arm).exists():
            prev = last_case_stamp(workspace, n, names, arm)
            if prev and prev[1][1:2] == [definition]:
                return (f"Run without the skill of case {case_name} of {skill} is blocked: its result is "
                        f"known from iteration-{prev[0]}, and the case itself did not change. A run "
                        "without the skill does not depend on the skill text."), []
    if not start:
        return None, []
    for path, content in writes:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    return None, list(dict.fromkeys(notes))


def decide(text: str, skills_dir: Path, tool_name: str = "Bash") -> str | None:
    """Return the deny reason for a tool call, or None to let it go on."""
    return check(text, skills_dir, tool_name)[0]


def main() -> int:
    """Read the hook event from stdin; print a deny decision, notes or nothing. Always exit 0."""
    try:
        event = json.loads(sys.stdin.buffer.read().decode("utf-8"))
        tool_input = event.get("tool_input", {})
        tool_name = event.get("tool_name", "")
        text = (tool_input.get("command", "") if tool_name == "Bash"
                else json.dumps(tool_input, ensure_ascii=False))
        root = Path(os.environ.get("CLAUDE_PROJECT_DIR") or Path.cwd())
        reason, notes = check(text, root / ".claude" / "skills", tool_name)
    except Exception:
        return 0
    if reason:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }}))
    elif notes:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "additionalContext": "\n".join(notes),
        }}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
