"""Project a Git snapshot onto a bounded, lexical CMake target graph.

The command scanner, alias normalization and reverse reachability follow the
static query approach of bbtools-pub's cmake_deps.py. No configured graph is
produced here, and no CMake is evaluated.
"""

from __future__ import annotations

import posixpath
import re
from collections import defaultdict, deque
from collections.abc import Callable, Collection, Iterator
from dataclasses import dataclass, field

TARGET_NAME = re.compile(r"[A-Za-z0-9_.+:-]+")
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z_0-9]*\s*\(")
_BRACKET = re.compile(r"\[(=*)\[")
_ARGUMENT = re.compile(r'"(?:\\[\s\S]|[^"\\])*"|(?:\\[\s\S]|[^\s()#"\\])+')
_PATH_PREFIX = re.compile(
    r"\$\{(CMAKE_CURRENT_LIST_DIR|CMAKE_CURRENT_SOURCE_DIR|PROJECT_SOURCE_DIR)\}(?:/(.*))?"
)
_CONTROL_START = {"if", "foreach", "while", "block"}
_CONTROL_END = {"endif", "endforeach", "endwhile", "endblock"}
_MAX_SCRIPT_DEPTH = 128
_SCOPES = {"PUBLIC", "PRIVATE", "INTERFACE"}
_LINK_KEYWORDS = _SCOPES | {
    "LINK_PUBLIC", "LINK_PRIVATE", "LINK_INTERFACE_LIBRARIES", "debug", "optimized", "general",
}
_DECLARATION_OPTIONS = {
    "STATIC", "SHARED", "MODULE", "OBJECT", "INTERFACE", "UNKNOWN",
    "EXCLUDE_FROM_ALL", "WIN32", "MACOSX_BUNDLE",
}


@dataclass(frozen=True)
class _Argument:
    text: str
    expands: bool = True


def _commands(text: str) -> Iterator[tuple[str, int, list[_Argument]]]:
    """Split CMake invocations without expanding lists, variables or escapes."""
    pos = 0
    line = 1

    def skip(end: int) -> None:
        nonlocal pos, line
        line += text.count("\n", pos, end)
        pos = end

    def bracket(start: int) -> tuple[int, str] | None:
        match = _BRACKET.match(text, start)
        if not match:
            return None
        close = f"]{match[1]}]"
        end = text.find(close, match.end())
        if end < 0:
            raise ValueError(f"line {line}: unclosed bracket argument or comment")
        return end + len(close), text[match.end():end].removeprefix("\n")

    def skip_layout() -> None:
        nonlocal pos, line
        while pos < len(text):
            if text[pos].isspace():
                line += text[pos] == "\n"
                pos += 1
            elif text[pos] == "#":
                comment = bracket(pos + 1)
                if comment:
                    skip(comment[0])
                else:
                    end = text.find("\n", pos)
                    skip(len(text) if end < 0 else end + 1)
            else:
                break

    while True:
        skip_layout()
        if pos == len(text):
            return
        start = line
        command = _IDENTIFIER.match(text, pos)
        if not command:
            raise ValueError(f"line {line}: expected a CMake invocation")
        name = command[0][:-1].strip().lower()
        skip(command.end())
        args = []
        depth = 1
        while depth:
            skip_layout()
            if pos == len(text):
                raise ValueError(f"line {start}: unclosed {name} invocation")
            char = text[pos]
            if char in "()":
                depth += 1 if char == "(" else -1
                pos += 1
                if depth:
                    args.append(_Argument(char))
                continue
            value = bracket(pos)
            if value:
                end, arg = value
            else:
                token = _ARGUMENT.match(text, pos)
                if not token:
                    raise ValueError(f"line {line}: malformed argument in {name}")
                arg = token[0][1:-1] if char == '"' else token[0]
                end = token.end()
            args.append(_Argument(arg, expands=value is None))
            skip(end)
        yield name, start, args


def _literal_path(directory: str, token: str) -> str | None:
    if not token or token.startswith(("/", "~")) or any(c in token for c in "$;\\:\n\r\x00"):
        return None
    path = posixpath.normpath(posixpath.join(directory, token))
    return None if path == ".." or path.startswith("../") else path


def _script_path(
    arg: _Argument, path: str, directory: str, project_dir: str | None
) -> str | None:
    match = _PATH_PREFIX.fullmatch(arg.text) if arg.expands else None
    if not match:
        return _literal_path(directory, arg.text)
    anchor = {
        "CMAKE_CURRENT_LIST_DIR": posixpath.dirname(path) or ".",
        "CMAKE_CURRENT_SOURCE_DIR": directory,
        "PROJECT_SOURCE_DIR": project_dir,
    }[match[1]]
    return None if anchor is None else _literal_path(anchor, match[2] or ".")


def _local_commands(
    scripts: Collection[str],
    read_script: Callable[[str], bytes],
    gap: Callable[[str, str, str], None],
) -> list[tuple[str, str, str, list[str]]]:
    """Walk local scripts in call order, keeping project scope separate from file location."""
    active: set[tuple[str, str]] = set()
    observed: set[tuple[str, str]] = set()
    completed: dict[tuple[str, str, str | None], str | None] = {}
    commands: list[tuple[str, str, str, list[str]]] = []

    def visit(path: str, directory: str, project_dir: str | None) -> str | None:
        entry = (path, directory)
        state = (*entry, project_dir)
        if entry in active:
            gap("cmake_script_depth", path, "Recursive local script chain; not followed.")
            return None
        if state in completed:
            return completed[state]
        # Blob errors are fatal snapshot errors, not recoverable parser gaps.
        content = read_script(path)
        if len(active) >= _MAX_SCRIPT_DEPTH:
            gap("cmake_script_depth", path, f"Local script nesting exceeds {_MAX_SCRIPT_DEPTH}; not parsed.")
            return None
        try:
            text = content.decode("utf-8-sig").replace("\r\n", "\n")
            parsed = list(_commands(text))
        except (UnicodeError, ValueError) as exc:
            gap("cmake_parse", path, str(exc))
            completed[state] = None
            return None

        active.add(entry)
        # The same declarations can be reached through multiple option paths.
        collect = entry not in observed
        observed.add(entry)
        definition_depth = 0
        control_depth = 0
        for command, line, tokens in parsed:
            site = f"{path}:{line}"
            args = [token.text for token in tokens]
            if command in {"function", "macro"}:
                definition_depth += 1
            elif command in {"endfunction", "endmacro"}:
                definition_depth = max(0, definition_depth - 1)
            elif definition_depth:
                continue
            elif command in _CONTROL_START:
                control_depth += 1
            elif command in _CONTROL_END:
                control_depth = max(0, control_depth - 1)
            elif command == "project":
                # A conditional change cannot establish a unique project anchor.
                if not args or not TARGET_NAME.fullmatch(args[0]):
                    project_dir = None
                elif not control_depth or project_dir == directory:
                    project_dir = directory
                else:
                    project_dir = None
            elif command in {"set", "unset"} and args[:1] == ["PROJECT_SOURCE_DIR"]:
                project_dir = None
            elif command in {"add_subdirectory", "include"}:
                arg = tokens[0] if tokens else _Argument("")
                script = _script_path(arg, path, directory, project_dir)
                if script is not None and command == "add_subdirectory":
                    script = posixpath.normpath(posixpath.join(script, "CMakeLists.txt"))
                if script is None or script not in scripts:
                    gap("unresolved_script", site, f"Cannot follow {command} item {arg.text!r} to a tracked local script.")
                    continue
                if command == "add_subdirectory":
                    # A child inherits the project anchor, but cannot replace its parent's.
                    visit(script, posixpath.dirname(script) or ".", project_dir)
                else:
                    # An include runs in the caller's directory scope and may update it.
                    included_project = visit(script, directory, project_dir)
                    if included_project != project_dir:
                        project_dir = None if control_depth else included_project
            elif collect and command in {
                "add_library", "add_executable", "target_sources", "target_link_libraries",
            }:
                commands.append((site, directory, command, args))
        active.remove(entry)
        completed[state] = project_dir
        return project_dir

    visit("CMakeLists.txt", ".", None)
    return commands


@dataclass
class TargetGraph:
    targets: set[str] = field(default_factory=set)
    aliases: dict[str, str] = field(default_factory=dict)
    owners: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    consumers: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))

    def canonical(self, name: str) -> str:
        return self.aliases.get(name, name)

    def downstream(self, target: str) -> set[str]:
        seen = {target}
        pending = deque([target])
        while pending:
            for consumer in self.consumers.get(pending.popleft(), ()):
                if consumer not in seen:
                    seen.add(consumer)
                    pending.append(consumer)
        return seen - {target}


def read_graph(
    scripts: Collection[str],
    read_script: Callable[[str], bytes],
    tracked_sources: set[str],
    gap: Callable[[str, str, str], None],
) -> TargetGraph:
    """Follow local scripts from root and collect only supported literal evidence."""
    graph = TargetGraph()
    if "CMakeLists.txt" not in scripts:
        gap("no_cmake_root", "CMakeLists.txt", "No regular root CMakeLists.txt in this snapshot.")
        return graph

    declarations: dict[str, list[tuple[str, bool]]] = defaultdict(list)
    aliases: dict[str, set[str]] = defaultdict(set)
    commands: list[tuple[str, str, str, list[str]]] = []
    for site, directory, command, args in _local_commands(scripts, read_script, gap):
        if command in {"add_library", "add_executable"}:
            if not args or not TARGET_NAME.fullmatch(args[0]):
                gap("unresolved_target", site, f"Cannot resolve target declaration in {command}.")
                continue
            target, *options = args
            if options[:1] == ["ALIAS"]:
                if len(options) != 2 or not TARGET_NAME.fullmatch(options[1]):
                    gap("unresolved_alias", site, "Cannot resolve alias declaration.")
                else:
                    aliases[target].add(options[1])
            else:
                imported = "IMPORTED" in options[:2]
                declarations[target].append((directory, imported))
                if not imported:
                    sources = [token for token in options if token not in _DECLARATION_OPTIONS]
                    commands.append((site, directory, "sources", [target, *sources]))
        else:
            commands.append((site, directory, command, args))

    for target, definitions in declarations.items():
        if len(definitions) > 1 or target in aliases:
            gap("ambiguous_target", target, "Multiple lexical declarations; target omitted from the graph.")
        elif not definitions[0][1]:
            graph.targets.add(target)

    for name in aliases:
        candidate = name
        seen = set()
        while candidate in aliases and candidate not in seen:
            seen.add(candidate)
            destinations = aliases[candidate]
            if len(destinations) != 1 or candidate in declarations:
                break
            candidate = next(iter(destinations))
        if candidate in graph.targets:
            graph.aliases[name] = candidate
        elif candidate not in declarations or not all(d[1] for d in declarations[candidate]):
            gap("unresolved_alias", name, "Alias does not resolve uniquely to a declared target.")

    for site, directory, command, args in commands:
        target = graph.canonical(args[0]) if args else ""
        if target not in graph.targets:
            if not target or target not in declarations:
                gap("unresolved_target", site, f"Cannot resolve target in {command}.")
            continue
        operands = args[1:]
        if command == "target_link_libraries":
            for token in operands:
                if token in _LINK_KEYWORDS or token.startswith("-"):
                    continue
                dependency = graph.canonical(token)
                if dependency in graph.targets:
                    graph.consumers[dependency].add(target)
                else:
                    gap("unresolved_link", site, f"Link item {token!r} is not a known local target.")
            continue

        if command == "target_sources":
            declaration_dir = declarations[target][0][0]
            if args[0] != target or directory != declaration_dir or "FILE_SET" in operands:
                gap("unresolved_sources", site, "Alias, cross-directory or FILE_SET sources not attributed.")
                continue
            operands = [token for token in operands if token not in _SCOPES]
        for token in operands:
            path = _literal_path(directory, token)
            if path is not None and path in tracked_sources:
                graph.owners[path].add(target)
            else:
                gap("unresolved_sources", site, f"Source item {token!r} is not a tracked literal path.")
    return graph
