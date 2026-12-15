#!/usr/bin/env python3
"""Judges the Flyway schema migrations that a change adds or edits.

It compares a base snapshot with a head snapshot of one or more migration
folders. Versioned files (V<version>__<description>.sql) are judged; repeatable
files (R__<description>.sql) and anything else are ignored.

Rules, each reported with a GitHub ::error:: line and a line of the summary:
  applied-migration-changed   a versioned migration of the base is missing or differs at the head
  duplicate-version           two versioned migrations of a folder have one version at the head
  version-not-above-base      sequential: a new version is not above the highest of the base
  version-not-a-timestamp     timestamp: a new version is not a valid yyyyMMddHHmmss
  blocks-a-delete             a table the migration creates, or a column or constraint it adds to any
                              table, references another table (not the table itself) without ON DELETE
                              CASCADE or SET NULL; a line in the markers file lets it through, as it
                              does a contracting migration
  contracting-without-marker  a new contracting migration has no line in the markers file
  stale-marker                a markers line names a file that does not exist at the head
  invalid-marker              a markers line is not "<path> <release>" with a release like v1.2.3 or v2026.12.14.2
  unknown-release             in git mode, a marker's release is not an existing tag

Usage:
  check_migrations.py --directory DIR [--directory DIR ...] --versions sequential|timestamp
      (--base COMMIT | --base-directory DIR --head-directory DIR)
      [--markers FILE] [--report FILE] [--classify-only]

Git mode (--base): the base is read from the commit with git ls-tree and git show,
the head from the working tree; paths are relative to the current directory, the
repository root. Directory mode: two trees that each contain the --directory paths.
Every folder is normalised and must be relative and without ..; its migrations are
read recursively, as Flyway does, and versions and duplicates are judged per folder
across its subfolders. A folder that exists in neither snapshot is an error (exit 2).
The markers file (default .contracting-migrations) is read from the head.
--classify-only reports the classes and exits 0 whatever it finds; with the base
4b825dc642cb6eb9a060e54bf8d69288fbee4904 (Git's empty tree) it classifies every
migration of a repository.

The table of the new migrations goes to standard output and, when set, to
$GITHUB_STEP_SUMMARY; the JSON of it goes to --report and, when set, to the
output "report" of $GITHUB_OUTPUT. Exit code: 0 clean, 1 a violation, 2 a wrong command line or a folder that does not exist.

Tests: python3 -m unittest discover -s check-migrations/tests -t check-migrations
"""

import argparse
import datetime
import json
import os
import re
import subprocess
import sys

VERSIONED = re.compile(r"^V(\d+(?:[._]\d+)*)__(.+)\.sql$")
RELEASE = re.compile(r"^v\d+(?:\.\d+){2,3}$")
DOLLAR = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)?\$")

IDENT = r"\w+(?:\.\w+)*"
CREATE_TABLE = re.compile(
    r"\bcreate\s+(?:(?:global\s+|local\s+)?(?:temp|temporary)\s+|unlogged\s+)?table\s+"
    r"(if\s+not\s+exists\s+)?(" + IDENT + r")"
)
ALTER_TABLE = re.compile(
    r"\balter\s+table\s+(?:if\s+exists\s+)?(?:only\s+)?(" + IDENT + r")(?:\s*\*)?\s*(.*)$"
)
DROP_OBJECT = re.compile(
    r"\bdrop\s+(?:materialized\s+)?(table|schema|view|type|sequence|domain|extension)\s+(?:if\s+exists\s+)?(.*)$"
)
ALTER_TYPE = re.compile(r"^alter\s+(?:column\s+)?" + IDENT + r"\s+(?:set\s+data\s+)?type\b")
SET_NOT_NULL = re.compile(r"^alter\s+(?:column\s+)?" + IDENT + r"\s+set\s+not\s+null\b")
ADD_COLUMN = re.compile(
    r"^add\s+(?:column\s+)?(?:if\s+not\s+exists\s+)?"
    r"(?!constraint\b|primary\b|foreign\b|unique\b|check\b|exclude\b)(" + IDENT + r")\s+(.*)$"
)
DROP_ACTION = re.compile(
    r"^drop\s+(?:column\s+)?(?:if\s+exists\s+)?(?!constraint\b|default\b|not\b|identity\b|expression\b)("
    + IDENT
    + r")"
)
UPDATE = re.compile(
    r"(?<!\bon )(?<!\bdo )\bupdate\s+(?:only\s+)?(" + IDENT + r")(?:\s+(?:as\s+)?\w+)?\s+set\b"
)
DELETE = re.compile(r"\bdelete\s+from\s+(?:only\s+)?(" + IDENT + r")")
TRUNCATE = re.compile(r"\btruncate\s+(?:table\s+)?(.*)$")
DROP_ROUTINE = re.compile(r"\bdrop\s+(function|procedure)\s+(?:if\s+exists\s+)?(.*)$")
DROP_ON_TABLE = re.compile(r"\bdrop\s+(policy|trigger)\s+(?:if\s+exists\s+)?(" + IDENT + r")\s+on\s+(" + IDENT + r")")
DROP_ANY = re.compile(r"\bdrop\s+(?:materialized\s+)?(\w+)\s+(?:if\s+exists\s+)?(" + IDENT + r")")
CASCADE_END = re.compile(r"(?<!delete )(?<!update )\bcascade$")
CREATE_ROUTINE = re.compile(r"\bcreate\s+(?:or\s+replace\s+)?(function|procedure)\s+(" + IDENT + r")")
CREATE_POLICY = re.compile(r"\bcreate\s+policy\s+(" + IDENT + r")\s+on\s+(" + IDENT + r")")
CREATE_TRIGGER = re.compile(r"\bcreate\s+(?:or\s+replace\s+)?(?:constraint\s+)?trigger\s+(" + IDENT + r")\s.*?\bon\s+(" + IDENT + r")")
REFERENCES = re.compile(r"\breferences\s+(" + IDENT + r")")
ON_DELETE_SAFE = re.compile(r"\bon\s+delete\s+(?:cascade|set\s+null)\b")


def clean(sql):
    out = []
    i = 0
    n = len(sql)
    tags = []
    while i < n:
        c = sql[i]
        if sql.startswith("--", i):
            j = sql.find("\n", i)
            i = n if j < 0 else j
            out.append(" ")
        elif sql.startswith("/*", i):
            depth = 1
            i += 2
            while i < n and depth:
                if sql.startswith("/*", i):
                    depth += 1
                    i += 2
                elif sql.startswith("*/", i):
                    depth -= 1
                    i += 2
                else:
                    i += 1
            out.append(" ")
        elif c == "'":
            escaped = i > 0 and sql[i - 1] in "eE" and (i < 2 or not (sql[i - 2].isalnum() or sql[i - 2] == "_"))
            j = i + 1
            closer = "$" + tags[-1] + "$" if tags else None
            while j < n:
                if closer and sql.startswith(closer, j):
                    j -= 1
                    break
                if sql[j] == "'" and sql[j + 1 : j + 2] == "'":
                    j += 2
                elif escaped and sql[j] == "\\":
                    j += 2
                elif sql[j] == "'":
                    break
                else:
                    j += 1
            out.append("''")
            i = j + 1
        elif c == '"':
            j = i + 1
            name = []
            while j < n:
                if sql[j] == '"' and sql[j + 1 : j + 2] == '"':
                    name.append('"')
                    j += 2
                elif sql[j] == '"':
                    break
                else:
                    name.append(sql[j])
                    j += 1
            out.append(re.sub(r"\W", "_", "".join(name)))
            i = j + 1
        elif c == "$" and DOLLAR.match(sql, i) and (
            tags or i == 0 or not (sql[i - 1].isalnum() or sql[i - 1] == "_")
        ):
            m = DOLLAR.match(sql, i)
            tag = m.group(1) or ""
            attached = i > 0 and (sql[i - 1].isalnum() or sql[i - 1] == "_")
            if tags and tags[-1] == tag:
                tags.pop()
                out.append(" ")
                i = m.end()
            elif attached:
                out.append(c)
                i += 1
            else:
                tags.append(tag)
                out.append(" ")
                i = m.end()
        else:
            out.append(c)
            i += 1
    return "".join(out)


def statements(sql):
    text = clean(sql).lower()
    found = [re.sub(r"\s+", " ", part).strip() for part in text.split(";")]
    return [s for s in found if s]


def last(name):
    return name.rsplit(".", 1)[-1]


def top_level_split(text):
    parts = []
    depth = 0
    start = 0
    for index, ch in enumerate(text):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(text[start:index].strip())
            start = index + 1
    parts.append(text[start:].strip())
    return [p for p in parts if p]


def name_list(text):
    names = []
    for part in top_level_split(text):
        m = re.match(r"^(?:only\s+)?(" + IDENT + r")", part)
        if not m:
            break
        names.append(m.group(1))
    return names


def reference_tail(text, start):
    depth = 0
    for index in range(start, len(text)):
        ch = text[index]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                return text[start:index]
        elif ch == "," and depth == 0:
            return text[start:index]
    return text[start:]


def created_tables(stmts):
    found = set()
    for st in stmts:
        for m in CREATE_TABLE.finditer(st):
            if not m.group(1):
                found.add(last(m.group(2)))
    return found


def replacements(later):
    found = set()
    for st in later:
        for m in CREATE_ROUTINE.finditer(st):
            found.add((m.group(1), last(m.group(2)), None))
        for m in CREATE_POLICY.finditer(st):
            found.add(("policy", last(m.group(1)), last(m.group(2))))
        m = CREATE_TRIGGER.search(st)
        if m:
            found.add(("trigger", last(m.group(1)), last(m.group(2))))
    return found


def statement_reasons(st, created, later=()):
    reasons = []

    def contracting(reason, tables):
        if tables and all(last(t) in created for t in tables):
            return
        reasons.append(reason)

    alter = ALTER_TABLE.search(st)
    alter_table = alter.group(1) if alter else None
    if alter:
        for action in top_level_split(alter.group(2)):
            dropped = DROP_ACTION.match(action)
            if dropped:
                contracting("drop column " + alter_table + "." + dropped.group(1), [alter_table])
            if ALTER_TYPE.match(action):
                contracting("change a column's type on " + alter_table, [alter_table])
            if SET_NOT_NULL.match(action):
                contracting("set not null on " + alter_table, [alter_table])
            added = ADD_COLUMN.match(action)
            if added and re.search(r"\bnot\s+null\b", added.group(2)) and not re.search(r"\bdefault\b", added.group(2)):
                contracting("add a not null column without default to " + alter_table, [alter_table])
    if re.search(r"\balter\b.*\bset\s+schema\b", st):
        contracting("set schema" + (" on " + alter_table if alter_table else ""), [alter_table] if alter_table else [])
    if re.search(r"\balter\s+type\b.*\bdrop\s+attribute\b", st):
        contracting("drop attribute", [])
    if re.search(r"\balter\b.*\brename\b", st):
        contracting("rename" + (" on " + alter_table if alter_table else ""), [alter_table] if alter_table else [])
    for m in DROP_OBJECT.finditer(st):
        kind = m.group(1)
        names = name_list(m.group(2)) if kind == "table" else []
        label = "drop " + kind + (" " + ", ".join(names) if names else "")
        contracting(label, names if kind == "table" else [])
    cascade = CASCADE_END.search(st) is not None
    dropped_any = DROP_ANY.search(st)
    if cascade and dropped_any:
        kind, name = dropped_any.group(1), dropped_any.group(2)
        if alter_table:
            tables = [alter_table]
        elif kind == "table":
            tables = name_list(st[dropped_any.end() - len(name) :])
        else:
            on = re.search(r"\bon\s+(" + IDENT + r")", st[dropped_any.end() :])
            tables = [on.group(1)] if on else []
        contracting("drop " + kind + " " + name + " ... cascade", tables)
    if not cascade:
        later_created = replacements(later)
        for m in DROP_ROUTINE.finditer(st):
            for part in top_level_split(m.group(2)):
                name = re.match(r"(" + IDENT + r")", part)
                if name and (m.group(1), last(name.group(1)), None) not in later_created:
                    contracting("drop " + m.group(1) + " " + name.group(1), [])
        for m in DROP_ON_TABLE.finditer(st):
            key = (m.group(1), last(m.group(2)), last(m.group(3)))
            if key not in later_created:
                contracting("drop " + m.group(1) + " " + m.group(2) + " on " + m.group(3), [m.group(3)])
    for m in UPDATE.finditer(st):
        contracting("update " + m.group(1), [m.group(1)])
    for m in DELETE.finditer(st):
        contracting("delete from " + m.group(1), [m.group(1)])
    m = TRUNCATE.search(st)
    if m:
        names = name_list(m.group(1))
        contracting("truncate " + ", ".join(names), names)
    return reasons


def blocking_references(st, created):
    scopes = []
    own = set(created)
    create = CREATE_TABLE.search(st)
    if create:
        own.add(last(create.group(2)))
        scopes.append(st[create.end() :])
    else:
        alter = ALTER_TABLE.search(st)
        if alter:
            own.add(last(alter.group(1)))
            for action in top_level_split(alter.group(2)):
                if re.match(r"add\b", action):
                    scopes.append(action)
    blocked = []
    for scope in scopes:
        for m in REFERENCES.finditer(scope):
            target = m.group(1)
            if last(target) in own:
                continue
            if not ON_DELETE_SAFE.search(reference_tail(scope, m.end())):
                blocked.append(target)
    return blocked


def classify_sql(sql):
    stmts = statements(sql)
    created = created_tables(stmts)
    reasons = []
    blocked = []
    for index, st in enumerate(stmts):
        for reason in statement_reasons(st, created, stmts[index + 1 :]):
            if reason not in reasons:
                reasons.append(reason)
        for target in blocking_references(st, created):
            if target not in blocked:
                blocked.append(target)
    return {"class": "contracting" if reasons else "additive", "reasons": reasons, "blocks": blocked}


def version_key(version):
    parts = [int(p) for p in re.split(r"[._]", version)]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def valid_timestamp(version):
    if not re.fullmatch(r"\d{14}", version):
        return False
    try:
        datetime.datetime(
            int(version[0:4]), int(version[4:6]), int(version[6:8]),
            int(version[8:10]), int(version[10:12]), int(version[12:14]),
        )
    except ValueError:
        return False
    return True


def git(*args):
    return subprocess.run(["git"] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)


def snapshot_git(commit, directory):
    listing = git("ls-tree", "-r", "-z", "--name-only", commit, "--", directory)
    if listing.returncode != 0:
        raise SystemExit("git ls-tree failed for " + commit + ": " + listing.stderr.decode("utf-8", "replace"))
    files = {}
    for raw in listing.stdout.split(b"\0"):
        if not raw:
            continue
        path = raw.decode("utf-8")
        if not path.startswith(directory + "/"):
            continue
        shown = git("show", commit + ":" + path)
        if shown.returncode != 0:
            raise SystemExit("git show failed for " + path + ": " + shown.stderr.decode("utf-8", "replace"))
        files[path] = shown.stdout
    return files, bool(files)


def snapshot_tree(root, directory):
    files = {}
    folder = os.path.join(root, directory)
    if not os.path.isdir(folder):
        return files, False
    for current, subfolders, names in os.walk(folder):
        subfolders.sort()
        for name in sorted(names):
            full = os.path.join(current, name)
            if os.path.isfile(full):
                relative = os.path.relpath(full, root).replace(os.sep, "/")
                with open(full, "rb") as handle:
                    files[relative] = handle.read()
    return files, True


def versioned(files):
    found = {}
    for path, data in files.items():
        m = VERSIONED.match(os.path.basename(path))
        if m:
            found[path] = (m.group(1), data)
    return found


def read_markers(path):
    markers = {}
    problems = []
    if not os.path.isfile(path):
        return markers, problems
    with open(path, "r", encoding="utf-8") as handle:
        for number, line in enumerate(handle, 1):
            text = line.strip()
            if not text:
                continue
            parts = text.split()
            if len(parts) != 2 or not RELEASE.match(parts[1]):
                problems.append((number, text))
                continue
            markers[parts[0]] = parts[1]
    return markers, problems


def release_exists(release):
    return git("rev-parse", "-q", "--verify", "refs/tags/" + release).returncode == 0


class Findings:
    def __init__(self):
        self.items = []

    def add(self, rule, path, message):
        self.items.append((rule, path, message))


def judge(args):
    findings = Findings()
    rows = []
    blocked_by = {}
    git_mode = args.base is not None
    head_root = "." if git_mode else args.head_directory
    base_root = args.base_directory

    for directory in args.directory:
        if git_mode:
            base_files, base_exists = snapshot_git(args.base, directory)
        else:
            base_files, base_exists = snapshot_tree(base_root, directory)
        head_files, head_exists = snapshot_tree(head_root, directory)
        if not base_exists and not head_exists:
            raise SystemExit("::error::The folder " + directory + " exists neither in the base nor at the head")
        base_versioned = versioned(base_files)
        head_versioned = versioned(head_files)

        for path, (_, data) in sorted(base_versioned.items()):
            if path not in head_versioned:
                findings.add("applied-migration-changed", path, "an applied migration is missing at the head (a rename shows as missing)")
            elif head_versioned[path][1] != data:
                findings.add("applied-migration-changed", path, "an applied migration was edited")

        seen = {}
        for path, (version, _) in sorted(head_versioned.items()):
            seen.setdefault(version_key(version), []).append(path)
        for key, paths in sorted(seen.items()):
            if len(paths) > 1:
                for path in paths:
                    findings.add("duplicate-version", path, "version " + ".".join(map(str, key)) + " is also used by " + ", ".join(p for p in paths if p != path))

        highest = max((version_key(v) for v, _ in base_versioned.values()), default=None)
        for path, (version, data) in sorted(head_versioned.items()):
            if path in base_versioned:
                continue
            if args.versions == "sequential":
                if highest is not None and version_key(version) <= highest:
                    findings.add("version-not-above-base", path, "version " + version + " is not above the highest version of the base, " + ".".join(map(str, highest)))
            elif not valid_timestamp(version):
                findings.add("version-not-a-timestamp", path, "version " + version + " is not a valid yyyyMMddHHmmss timestamp")
            result = classify_sql(data.decode("utf-8", "replace"))
            blocked_by[path] = result["blocks"]
            rows.append({
                "path": path,
                "version": ".".join(map(str, version_key(version))),
                "class": result["class"],
                "reasons": result["reasons"],
                "marker": None,
            })

    markers_path = os.path.join(head_root, args.markers)
    markers, problems = read_markers(markers_path)
    for number, text in problems:
        findings.add("invalid-marker", args.markers, "line " + str(number) + " is not '<path> <release>' with a release like v1.2.3 or v2026.12.14.2: " + text)
    for path, release in sorted(markers.items()):
        if not os.path.isfile(os.path.join(head_root, path)):
            findings.add("stale-marker", args.markers, path + " does not exist at the head")
        elif git_mode and not release_exists(release):
            findings.add("unknown-release", args.markers, "the release " + release + " of " + path + " is not an existing tag")
    for row in rows:
        row["marker"] = markers.get(row["path"])
        if row["class"] == "contracting" and row["marker"] is None:
            findings.add("contracting-without-marker", row["path"], "it contracts the schema (" + "; ".join(row["reasons"]) + ") and " + args.markers + " has no line for it")
        if row["marker"] is None:
            for target in blocked_by[row["path"]]:
                findings.add("blocks-a-delete", row["path"], "it references " + target + " without ON DELETE CASCADE or ON DELETE SET NULL, so rows of " + target + " could no longer be deleted; a line in " + args.markers + " lets it through")
    return rows, findings


def table(rows):
    if not rows:
        return "No new versioned migration.\n"
    lines = ["| Migration | Class | Reasons | Marker |", "|---|---|---|---|"]
    for row in rows:
        reasons = "; ".join(row["reasons"]).replace("|", "\\|") or "-"
        lines.append("| `" + row["path"] + "` | " + row["class"] + " | " + reasons + " | " + (row["marker"] or "-") + " |")
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description="Judges the Flyway migrations that a change adds or edits.")
    parser.add_argument("--directory", action="append", required=True)
    parser.add_argument("--versions", choices=["sequential", "timestamp"], required=True)
    parser.add_argument("--base")
    parser.add_argument("--base-directory")
    parser.add_argument("--head-directory")
    parser.add_argument("--markers", default=".contracting-migrations")
    parser.add_argument("--report")
    parser.add_argument("--classify-only", action="store_true")
    args = parser.parse_args(argv)
    if args.base is None and not (args.base_directory and args.head_directory):
        parser.error("give --base, or --base-directory with --head-directory")
    if args.base is not None and (args.base_directory or args.head_directory):
        parser.error("--base excludes --base-directory and --head-directory")

    folders = []
    for directory in args.directory:
        if os.path.isabs(directory) or ".." in directory.replace("\\", "/").split("/"):
            parser.error("the folder " + directory + " must be relative and without ..")
        normal = os.path.normpath(directory).replace(os.sep, "/")
        if normal == ".":
            parser.error("the folder " + directory + " names the repository root, not a migration folder")
        folders.append(normal)
    args.directory = folders

    try:
        rows, findings = judge(args)
    except SystemExit as error:
        print(error.code, file=sys.stderr)
        return 2

    level = "warning" if args.classify_only else "error"
    for rule, path, message in findings.items:
        print("::" + level + " file=" + path + ",title=" + rule + "::" + rule + ": " + message)

    output = table(rows)
    if findings.items:
        output += "\nViolations:\n" + "".join("- `" + rule + "` `" + path + "`: " + message + "\n" for rule, path, message in findings.items)
    sys.stdout.write(output)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(output)

    report = json.dumps(rows)
    if args.report:
        with open(args.report, "w", encoding="utf-8") as handle:
            handle.write(report + "\n")
    github_output = os.environ.get("GITHUB_OUTPUT")
    if github_output:
        with open(github_output, "a", encoding="utf-8") as handle:
            handle.write("report=" + report + "\n")

    if findings.items and not args.classify_only:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
