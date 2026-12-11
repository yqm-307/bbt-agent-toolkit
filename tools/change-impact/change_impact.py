#!/usr/bin/env python3
"""Build a QA or reviewer change-impact brief from two Git commit snapshots."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tomllib
from collections import defaultdict
from dataclasses import dataclass
from fnmatch import fnmatchcase
from functools import lru_cache
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True

from cmake_snapshot import TARGET_NAME, TargetGraph, read_graph

_OID = re.compile(rb"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_REVISION = re.compile(r"[A-Za-z0-9_./+-]+(?:[~^][0-9]*)*")
_REGULAR_MODES = {b"100644", b"100755"}
_GITLINK_MODE = b"160000"
_CMAKE_BLOB_LIMIT = 1024 * 1024
_RELATIONSHIP_LABELS = {
    "direct_consumers": "Direct consumers",
    "direct_tests": "Direct test targets",
    "downstream_tests": "Downstream test targets",
}


@dataclass(frozen=True)
class Rules:
    tests: tuple[str, ...]
    excludes: tuple[str, ...]
    owners: dict[str, str]

    @classmethod
    def load(cls, path: Path) -> Rules:
        with path.open("rb") as stream:
            data = tomllib.load(stream)
        if set(data) != {"targets", "owners"}:
            raise ValueError("rules must contain exactly [targets] and [owners]")
        targets, owners = data["targets"], data["owners"]
        if not isinstance(targets, dict) or set(targets) != {"test_globs", "exclude_globs"}:
            raise ValueError("[targets] must contain test_globs and exclude_globs")
        for key, globs in targets.items():
            if not isinstance(globs, list) or not all(
                isinstance(item, str) and item.strip() for item in globs
            ):
                raise ValueError(f"[targets].{key} must be an array of non-empty strings")
        if not isinstance(owners, dict) or not all(
            pattern.strip() and isinstance(target, str) and TARGET_NAME.fullmatch(target)
            for pattern, target in owners.items()
        ):
            raise ValueError("[owners] must map non-empty globs to single CMake target names")
        return cls(tuple(targets["test_globs"]), tuple(targets["exclude_globs"]), owners)


@dataclass(frozen=True)
class TreeEntry:
    mode: bytes
    oid: bytes


class Git:
    """Read named commit objects without using the index or project worktree files."""

    def __init__(self, root: Path):
        self.root = root.resolve(strict=True)
        if not self.root.is_dir():
            raise ValueError("--root must be a Git repository root directory")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_OPTIONAL_LOCKS="0",
            GIT_TERMINAL_PROMPT="0",
            GIT_NO_LAZY_FETCH="1",
            GIT_ALLOW_PROTOCOL="",
        )
        if self.run("rev-parse", "--is-bare-repository").strip() == b"true":
            git_dir = Path(os.fsdecode(self.run("rev-parse", "--absolute-git-dir")[:-1]))
            is_root = git_dir.resolve() == self.root
        else:
            is_root = self.run("rev-parse", "--is-inside-work-tree", "--show-prefix") == b"true\n\n"
        if not is_root:
            raise ValueError("--root must name the repository root, not a subdirectory")

    def run(self, *args: str, data: bytes | None = None) -> bytes:
        result = subprocess.run(
            ["git", "--no-replace-objects", "-C", str(self.root), *args],
            input=data,
            stdin=subprocess.DEVNULL if data is None else None,
            capture_output=True,
            env=self.env,
            timeout=60,
            check=False,
        )
        if result.returncode:
            reason = result.stderr.decode("utf-8", "replace").strip()
            raise ValueError(f"git {args[0]} failed ({result.returncode}): {reason}")
        return result.stdout

    def commit(self, rev: str) -> str:
        if (
            not _REVISION.fullmatch(rev)
            or rev.startswith(("-", "/"))
            or ".." in rev
        ):
            raise ValueError(f"unsafe or unsupported commit revision: {rev!r}")
        oid = self.run("rev-parse", "--verify", "--end-of-options", f"{rev}^{{commit}}").strip()
        if not _OID.fullmatch(oid):
            raise ValueError(f"revision did not resolve to a full commit ID: {rev!r}")
        return oid.decode("ascii")

    def paths(self, base: str, head: str) -> list[str]:
        diff = self.run(
            "diff-tree", "-r", "--no-commit-id", "--name-only", "-z", "--no-renames",
            "--no-ext-diff", "--no-textconv", "--no-color", "--ignore-submodules=none",
            base, head, "--",
        )
        return sorted({p.decode("utf-8", "surrogateescape") for p in diff.split(b"\0") if p})

    def tree(self, commit: str) -> dict[str, TreeEntry]:
        entries = {}
        for record in self.run("ls-tree", "-rz", "--full-tree", commit).split(b"\0"):
            if record:
                meta, path = record.split(b"\t", 1)
                mode, _, oid = meta.split()
                if not _OID.fullmatch(oid):
                    raise ValueError("invalid object ID in a snapshot tree")
                entries[path.decode("utf-8", "surrogateescape")] = TreeEntry(mode, oid)
        return entries

    def check_blobs(self, oids: set[bytes]) -> None:
        if not oids:
            return
        ordered = sorted(oids)
        result = self.run("cat-file", "--batch-check", data=b"\n".join(ordered) + b"\n")
        for oid, line in zip(ordered, result.splitlines(), strict=True):
            if not line.startswith(oid + b" blob "):
                raise ValueError(f"snapshot blob unavailable: {oid.decode('ascii')}")

    def read_cmake_blob(self, oid: bytes) -> bytes:
        info = self.run("cat-file", "--batch-check", data=oid + b"\n").split()
        name = oid.decode("ascii")
        if len(info) != 3 or info[:2] != [oid, b"blob"]:
            raise ValueError(f"snapshot blob unavailable: {name}")
        size = int(info[2])
        if not 0 <= size <= _CMAKE_BLOB_LIMIT:
            raise ValueError(f"CMake blob exceeds the 1 MiB read limit: {name}")
        content = self.run("cat-file", "blob", name)
        if len(content) != size:
            raise ValueError(f"incorrect snapshot blob size: {name}")
        return content


def _cmake_index(tree: dict[str, TreeEntry]) -> dict[str, bytes]:
    return {
        path: entry.oid for path, entry in tree.items()
        if entry.mode in _REGULAR_MODES
        and (path.rsplit("/", 1)[-1] == "CMakeLists.txt" or path.endswith(".cmake"))
    }


def _matches(name: str, globs: tuple[str, ...]) -> bool:
    return any(fnmatchcase(name, pattern) for pattern in globs)


def _classified(graph: TargetGraph, globs: tuple[str, ...]) -> set[str]:
    names = {name for name in graph.targets if _matches(name, globs)}
    names.update(target for alias, target in graph.aliases.items() if _matches(alias, globs))
    return names


def _relationships(
    graph: TargetGraph, target: str, tests: set[str], excluded: set[str]
) -> dict[str, set[str]]:
    if target not in graph.targets or target in excluded:
        return {key: set() for key in _RELATIONSHIP_LABELS}
    direct = graph.consumers.get(target, set()) - {target} - excluded
    return {
        "direct_consumers": direct - tests,
        "direct_tests": direct & tests,
        "downstream_tests": (graph.downstream(target) & tests) - direct - excluded,
    }


def _recommendations(mode: str, changed: bool, changed_tests: list[str]) -> list[dict[str, str]]:
    if not changed:
        return [{
            "action": "Confirm that these are the two intended commits.",
            "reason": "The endpoint trees have no changed paths.",
        }]
    if mode == "test":
        actions = [
            {
                "action": "In the head build, locate cases in direct test targets that exercise the changed behavior; verify their observable outcomes.",
                "reason": "Target names and link edges identify candidates, not registered cases or proof that a case must run.",
            },
            {
                "action": "If a public contract changed, check direct consumers and select relevant downstream contract or smoke cases.",
                "reason": "Reachability indicates where a contract may be used. Many consumers do not by themselves imply a defect or a full-suite requirement.",
            },
        ]
    else:
        actions = [
            {
                "action": "Trace changes to public contracts through direct consumers; ask for evidence on affected success and failure paths.",
                "reason": "Static link fan-in indicates possible review scope, not defect severity or proof of runtime use.",
            },
            {
                "action": "Check that candidate tests assert the changed behavior and that removed or renamed targets have an intentional migration.",
                "reason": "Base and head provide independent evidence; historical edges do not guarantee head coverage.",
            },
        ]
    if changed_tests:
        names = ", ".join(changed_tests)
        actions.append({
            "action": f"Check the changed test targets in the head configuration: {names}.",
            "reason": "A test target can own a changed path without a link edge to another changed target.",
        })
    actions.append({
        "action": "Resolve material gaps against the intended build configuration before narrowing scope.",
        "reason": "Unmapped changes, historical relationships and unobserved edges are not evidence of zero risk.",
    })
    return actions


def build_brief(root: Path, base: str, head: str, rules: Rules, mode: str) -> dict:
    git = Git(root)
    base, head = git.commit(base), git.commit(head)
    changed = git.paths(base, head)
    trees = {"base": git.tree(base), "head": git.tree(head)}
    git.check_blobs({
        entry.oid for tree in trees.values() for path in changed
        if (entry := tree.get(path)) and entry.mode != _GITLINK_MODE
    })
    read_blob = lru_cache(maxsize=32)(git.read_cmake_blob)

    gaps: set[tuple[str, str, str, str]] = set()

    def add_gap(code: str, side: str, location: str, message: str) -> None:
        gaps.add((code, side, location, message))

    add_gap(
        "static_cmake", "both", "",
        "Only lexical CMake evidence: options, conditions, scopes, macros, generated inputs and "
        "case registration are not evaluated. Empty lists do not establish zero impact.",
    )

    def graph_at(side: str, tree: dict[str, TreeEntry]) -> TargetGraph:
        scripts = _cmake_index(tree)

        def read_script(path: str) -> bytes:
            try:
                return read_blob(scripts[path])
            except ValueError as exc:
                raise ValueError(f"{side} CMake script {path!r}: {exc}") from exc

        return read_graph(
            scripts.keys(),
            read_script,
            {path for path, entry in tree.items() if entry.mode in _REGULAR_MODES},
            lambda code, location, message: add_gap(code, side, location, message),
        )

    graphs = {side: graph_at(side, tree) for side, tree in trees.items()}
    tests = {side: _classified(graph, rules.tests) for side, graph in graphs.items()}
    excluded = {side: _classified(graph, rules.excludes) for side, graph in graphs.items()}
    by_target: dict[str, set[str]] = defaultdict(set)
    for path in changed:
        if all(path not in tree for tree in trees.values()):
            raise ValueError("diff path absent from both snapshot trees")
        configured = {target for pattern, target in rules.owners.items() if fnmatchcase(path, pattern)}
        for side, tree in trees.items():
            entry = tree.get(path)
            if not entry:
                continue
            graph = graphs[side]
            if entry.mode == _GITLINK_MODE:
                add_gap("submodule", side, path, "Only the gitlink is visible; the submodule snapshot was not read.")
            owners = {graph.canonical(name) for name in configured} if configured else graph.owners.get(path, set())
            if configured and len(owners) > 1:
                add_gap("overlapping_owners", side, path, "Multiple configured owners match; confirm intended scope.")
            if not owners:
                add_gap("unmapped_file", side, path, "No configured owner or tracked literal source declaration was found.")
            for target in sorted(owners):
                if target in excluded[side] or _matches(target, rules.excludes):
                    add_gap("excluded_owner", side, path, f"Owner {target} is hidden by the preset.")
                    continue
                if target not in graph.targets:
                    add_gap("owner_not_observed", side, path, f"Configured owner {target} is not declared in the observed graph.")
                by_target[target].add(path)

    modules = []
    for target, paths in sorted(by_target.items()):
        prior = _relationships(graphs["base"], target, tests["base"], excluded["base"])
        current = _relationships(graphs["head"], target, tests["head"], excluded["head"])
        historical = {key: sorted(prior[key] - current[key]) for key in _RELATIONSHIP_LABELS}
        if any(historical.values()):
            detail = "; ".join(
                f"{label.lower()}: {', '.join(historical[key])}"
                for key, label in _RELATIONSHIP_LABELS.items() if historical[key]
            )
            add_gap(
                "base_only_relationship", "head", target,
                f"Observed in base but not in the same head category: {detail}.",
            )
        if target not in graphs["head"].targets:
            add_gap("target_not_observed_in_head", "head", target, "Confirm whether the target was removed, renamed or not resolved statically.")
        if not (current["direct_tests"] or current["downstream_tests"] or target in tests["head"]):
            add_gap("no_observed_tests", "head", target, "Check test registration and consumer coverage; no candidate test was observed.")
        modules.append({
            "target": target,
            "changed_files": sorted(paths),
            **{key: sorted(targets) for key, targets in current.items()},
            "base_only_relationship": historical,
        })
    return {
        "schema_version": 1,
        "mode": mode,
        "base": base,
        "head": head,
        "changed_files": changed,
        "modules": modules,
        "gaps": [
            {"code": code, "snapshot": side, "location": location, "message": message}
            for code, side, location, message in sorted(gaps)
        ],
        "recommendations": _recommendations(
            mode, bool(changed), sorted(by_target.keys() & (tests["head"] - excluded["head"])),
        ),
    }


def _inline(value: str) -> str:
    safe = "".join(c if c.isprintable() else ascii(c)[1:-1] for c in value)
    ticks = "`" * (1 + max((len(m[0]) for m in re.finditer(r"`+", safe)), default=0))
    return f"{ticks} {safe} {ticks}"


def render_markdown(brief: dict) -> str:
    def list_values(values: list[str]) -> str:
        return ", ".join(map(_inline, values)) or "none observed"

    role = "QA" if brief["mode"] == "test" else "Reviewer"
    lines = [
        f"# Change impact — {role}", "",
        f"Base: {_inline(brief['base'])}  ", f"Head: {_inline(brief['head'])}", "",
        "## Changed files", "",
        *([f"- {_inline(path)}" for path in brief["changed_files"]] or ["No changed paths."]),
        "", "## Modules and candidate test targets", "",
    ]
    if not brief["modules"]:
        lines.extend(["No target ownership reported.", ""])
    for module in brief["modules"]:
        lines.extend([
            f"### {_inline(module['target'])}", "",
            f"- Changed files: {list_values(module['changed_files'])}", "",
        ])
        lines.extend(
            f"- {label} (head): {list_values(module[key])}"
            for key, label in _RELATIONSHIP_LABELS.items()
        )
        lines.append("")
        historical = module["base_only_relationship"]
        if any(historical.values()):
            lines.extend(["**Base-only relationships by category**", ""])
            lines.extend(
                f"- {label}: {list_values(historical[key])}"
                for key, label in _RELATIONSHIP_LABELS.items() if historical[key]
            )
            lines.append("")
    lines.extend(["## Gaps", ""])
    for gap in brief["gaps"]:
        location = f" {_inline(gap['location'])}" if gap["location"] else ""
        message = re.sub(r"([\\`*_{}\[\]<>()!])", r"\\\1", gap["message"])
        lines.append(f"- **{gap['code']}** ({gap['snapshot']}){location}: {message}")
    lines.extend(["", "## Suggested actions", ""])
    for item in brief["recommendations"]:
        lines.append(f"- {item['action']} **Why:** {item['reason']}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True, help="Git repository root")
    parser.add_argument("--base", required=True, help="base commit revision")
    parser.add_argument("--head", required=True, help="head commit revision (not the working tree)")
    parser.add_argument("--rules", type=Path, required=True, help="consumer TOML preset")
    parser.add_argument("--mode", choices=("test", "review"), required=True)
    parser.add_argument("--format", choices=("json", "markdown"), required=True)
    args = parser.parse_args(argv)
    try:
        brief = build_brief(args.root, args.base, args.head, Rules.load(args.rules), args.mode)
        output = (
            json.dumps(brief, indent=2) + "\n" if args.format == "json"
            else render_markdown(brief)
        )
        sys.stdout.buffer.write(output.encode("utf-8"))
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print(f"change-impact: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
