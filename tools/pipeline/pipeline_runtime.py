"""Store pipeline events and project run state for the CLI and Hermes plugin."""

from collections import deque
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import time

try:
    import yaml
except ModuleNotFoundError as exc:
    if exc.name != "yaml":
        raise
    # ponytail: Hermes ships ruamel.yaml, not PyYAML. Only validate, start and
    # import-legacy parse YAML; everything else reads the frozen graph from the
    # database. Upgrade path: a ruamel loader with the same strict checks.
    yaml = None

YAML_ERRORS = (yaml.YAMLError,) if yaml else ()


IDENTIFIER = re.compile(r"[a-z][a-z0-9-]*")
PIPELINE_DIR = Path(__file__).resolve().parent
DEFINITION_FILE = "pipeline.yaml"
STATE_FILE = "state.json"
STATE_VERSION = 2
MAX_STEPS = 1000
SCOPE_MODES = {"whole-repo", "files"}


@dataclass
class Node:
    instruction: str
    final: bool
    transitions: dict[str, str]


@dataclass
class Pipeline:
    id: str
    initial: str
    max_steps: int
    nodes: dict[str, Node]


if yaml is not None:
    class DefinitionLoader(yaml.BaseLoader):
        # Scalars stay text until the schema interprets them (including event names like on).
        def compose_node(self, parent, index):
            event = self.peek_event()
            if (
                getattr(event, "anchor", None) is not None
                or getattr(event, "tag", None) is not None
            ):
                raise ValueError("YAML anchors, aliases and explicit tags are not supported")
            return super().compose_node(parent, index)

        def construct_mapping(self, node, deep=False):
            mapping = super().construct_mapping(node, deep=deep)
            if len(mapping) != len(node.value):
                raise ValueError(f"duplicate YAML key near line {node.start_mark.line + 1}")
            return mapping


def identifier(value: object, field: str) -> str:
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise ValueError(f"invalid {field}: {value!r}")
    return value


def normalize_scope(mode: object, files: object) -> dict | None:
    if mode is None:
        if files:
            raise ValueError("--file requires --scope files")
        return None
    if not isinstance(mode, str) or mode not in SCOPE_MODES:
        raise ValueError(f"scope must be one of: {', '.join(sorted(SCOPE_MODES))}")
    if not isinstance(files, list):
        raise ValueError("scope files must be a list")
    if mode == "whole-repo":
        if files:
            raise ValueError("--file cannot be used with --scope whole-repo")
        return {"mode": mode, "files": []}
    if not files:
        raise ValueError("--scope files requires at least one --file")

    normalized = []
    for value in files:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("scope file must be a non-empty relative path")
        path = Path(value)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError(f"scope file must be relative and stay inside the repository: {value!r}")
        normalized_path = path.as_posix()
        if normalized_path in {"", "."}:
            raise ValueError("scope file must name a file")
        normalized.append(normalized_path)
    if len(set(normalized)) != len(normalized):
        raise ValueError("scope files must not contain duplicates")
    return {"mode": mode, "files": normalized}


def layout_path(*parts: str) -> Path:
    path = PIPELINE_DIR
    for part in parts:
        path /= part
        if path.is_symlink():
            relative = path.relative_to(PIPELINE_DIR)
            raise ValueError(f"pipeline layout does not accept symlinks: {relative}")
    return path


def find_definition(name: str) -> Path:
    definitions = []
    for scope in ("pub", "pri"):
        path = layout_path(scope, name, DEFINITION_FILE)
        try:
            path.stat()
        except FileNotFoundError:
            continue
        definitions.append(path)
    if not definitions:
        raise ValueError(f"no pipeline definition for {name!r} under pub or pri")
    if len(definitions) != 1:
        raise ValueError(f"pipeline {name!r} has definitions in both pub and pri")
    return definitions[0]


def distances(start: list[str], edges: dict[str, list[str]]) -> dict[str, int]:
    result = dict.fromkeys(start, 0)
    queue = deque(start)
    while queue:
        source = queue.popleft()
        for target in edges[source]:
            if target not in result:
                result[target] = result[source] + 1
                queue.append(target)
    return result


def parse_definition(text: str) -> Pipeline:
    if yaml is None:
        raise ValueError("PyYAML is required to parse pipeline definitions; "
                         "run tools/pipeline/control.py with an interpreter that has it")
    try:
        root = yaml.load(text, Loader=DefinitionLoader)
    except RecursionError:
        raise ValueError("YAML definition is nested too deeply") from None
    fields = {"version", "id", "initial", "max_steps", "steps"}
    if not isinstance(root, dict) or root.keys() != fields:
        expected = ", ".join(sorted(fields))
        raise ValueError(f"YAML definition requires exactly these keys: {expected}")
    if root["version"] != "1":
        raise ValueError("unsupported YAML definition version")
    name = identifier(root["id"], "pipeline id")
    initial = identifier(root["initial"], "initial step")
    limit = root["max_steps"]
    if (
        not isinstance(limit, str)
        or not re.fullmatch(r"[1-9][0-9]{0,3}", limit)
        or int(limit) > MAX_STEPS
    ):
        raise ValueError(f"max_steps must be a decimal integer from 1 to {MAX_STEPS}")
    max_steps = int(limit)

    steps = root["steps"]
    if not isinstance(steps, dict):
        raise ValueError("steps must be a mapping")
    nodes = {}
    for key, body in steps.items():
        node_id = identifier(key, "step id")
        if not isinstance(body, dict):
            raise ValueError(f"{node_id}: step must be a mapping")
        final = "final" in body
        if final:
            if body["final"] != "true" or body.keys() - {"final", "instruction"}:
                raise ValueError(f"{node_id}: final step only accepts final: true and an optional instruction")
        elif body.keys() != {"instruction", "events"}:
            raise ValueError(f"{node_id}: step needs an instruction and events")
        instruction = body.get("instruction", "")
        if not isinstance(instruction, str) or ("instruction" in body and not instruction.strip()):
            raise ValueError(f"{node_id}: instruction must contain plain text")
        transitions = {}
        if not final:
            events = body["events"]
            if not isinstance(events, dict) or not events:
                raise ValueError(f"{node_id}: events must be a non-empty mapping")
            for event, target in events.items():
                event_name = identifier(event, f"{node_id} event")
                transitions[event_name] = identifier(target, f"{node_id} target")
        nodes[node_id] = Node(instruction.strip(), final, transitions)

    if initial not in nodes or nodes[initial].final:
        raise ValueError("initial must refer to a step")
    successors = {node_id: list(node.transitions.values()) for node_id, node in nodes.items()}
    predecessors = {node_id: [] for node_id in nodes}
    for source, targets in successors.items():
        for target in targets:
            if target not in nodes:
                raise ValueError(f"{source}: unknown target {target}")
            predecessors[target].append(source)
    missing = nodes.keys() - distances([initial], successors).keys()
    if missing:
        raise ValueError(f"unreachable nodes: {', '.join(sorted(missing))}")
    to_exit = distances([node_id for node_id in nodes if nodes[node_id].final], predecessors)
    trapped = nodes.keys() - to_exit.keys()
    if trapped:
        raise ValueError(f"no path to a final from: {', '.join(sorted(trapped))}")
    if to_exit[initial] > max_steps:
        raise ValueError("max_steps is too small to reach any final")
    return Pipeline(name, initial, max_steps, nodes)


def definition_info(pipeline: Pipeline, text: str) -> dict:
    return {
        "pipeline": pipeline.id,
        "definition_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "max_steps": pipeline.max_steps,
    }


def node_info(node_id: str, node: Node) -> dict:
    return {"id": node_id, "final": node.final, "instruction": node.instruction, "events": node.transitions}


def _read_stall_after():
    try:
        value = float(os.environ.get('BBT_PIPELINE_STALL_AFTER', '1800'))
    except ValueError:
        value = math.nan
    if not 0 <= value < math.inf:
        raise ValueError('BBT_PIPELINE_STALL_AFTER must be a finite non-negative number of seconds')
    return value


STALL_AFTER_S = _read_stall_after()
STOPPED = {"finished", "exhausted"}
STATUSES = STOPPED | {"running", "blocked", "stalled"}

_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS pipeline_meta(key TEXT PRIMARY KEY, value TEXT)",
    """CREATE TABLE IF NOT EXISTS pipeline_runs(
        run_key TEXT PRIMARY KEY, pipeline TEXT NOT NULL, run_id TEXT NOT NULL,
        definition TEXT NOT NULL, definition_sha256 TEXT NOT NULL, graph TEXT NOT NULL,
        scope TEXT, run_dir TEXT NOT NULL, created_at REAL NOT NULL,
        origin TEXT NOT NULL CHECK(origin IN ('cli','tool','import')), session_id TEXT,
        UNIQUE(pipeline, run_id))""",
    """CREATE TABLE IF NOT EXISTS pipeline_events(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_key TEXT NOT NULL REFERENCES pipeline_runs(run_key) ON DELETE CASCADE,
        ts REAL NOT NULL, source TEXT NOT NULL CHECK(source IN ('cli','tool','hook','import')),
        kind TEXT NOT NULL, node TEXT, revision INTEGER, session_id TEXT, subagent_id TEXT,
        task_id TEXT, data TEXT NOT NULL DEFAULT '{}')""",
    "CREATE INDEX IF NOT EXISTS pipeline_events_run_id ON pipeline_events(run_key, id)",
    """CREATE TABLE IF NOT EXISTS pipeline_bindings(
        session_id TEXT PRIMARY KEY,
        run_key TEXT NOT NULL REFERENCES pipeline_runs(run_key) ON DELETE CASCADE,
        role TEXT NOT NULL CHECK(role IN ('owner','child')), node TEXT,
        parent_session_id TEXT, subagent_id TEXT, bound_at REAL NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS pipeline_bindings_run ON pipeline_bindings(run_key)",
    "INSERT OR IGNORE INTO pipeline_meta VALUES ('schema_version', '1')",
)


class RunNotFoundError(ValueError):
    """The requested run does not exist in the selected snapshot."""


def _schema_version(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pipeline_meta'").fetchone():
        return None
    row = db.execute("SELECT value FROM pipeline_meta WHERE key='schema_version'").fetchone()
    if row is None or row['value'] != '1':
        raise sqlite3.DatabaseError("unsupported pipeline schema version")
    return row['value']


@contextmanager
def _database(*, write=False, busy_timeout_ms=None):
    path = Path(os.environ.get("BBT_PIPELINE_DB") or "~/.bbt/pipeline/pipeline.db").expanduser().absolute()
    if write:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    else:
        try:
            path.stat()
        except FileNotFoundError:
            yield None
            return
    uri = f"{path.as_uri()}?mode={'rwc' if write else 'ro'}"
    with closing(sqlite3.connect(uri, uri=True, isolation_level=None)) as db:
        db.row_factory = sqlite3.Row
        timeout = 5000 if busy_timeout_ms is None else int(busy_timeout_ms)
        db.execute(f"PRAGMA busy_timeout={timeout}")
        db.execute("PRAGMA foreign_keys=ON")
        if write and db.execute("PRAGMA journal_mode").fetchone()[0] != 'wal':
            mode = db.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            if mode != 'wal':
                raise sqlite3.OperationalError("pipeline database requires WAL mode")
        with db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            version = _schema_version(db)
            if write and version is None:
                for statement in _SCHEMA:
                    db.execute(statement)
            yield db if write or version is not None else None


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def _graph(pipeline):
    return {"initial": pipeline.initial, "max_steps": pipeline.max_steps,
            "nodes": [node_info(node_id, node) for node_id, node in pipeline.nodes.items()]}


def validate(definition: Path) -> dict:
    """Validate a YAML file without opening the database."""
    text = Path(definition).read_bytes().decode('utf-8')
    pipeline = parse_definition(text)
    graph = _graph(pipeline)
    return {**definition_info(pipeline, text), "initial": graph['initial'], "nodes": graph['nodes']}


def _run_location(name, run_id):
    identifier(name, 'pipeline name')
    identifier(run_id, 'run id')
    return f"{name}/{run_id}", layout_path('pri', name, 'runs', run_id)


def _get_run(db, key):
    if db is not None:
        row = db.execute("SELECT * FROM pipeline_runs WHERE run_key=?", (key,)).fetchone()
        if row is not None:
            return row
    raise RunNotFoundError(f"run {key!r} not found")


def _insert_run(db, pipeline, run_id, text, scope, run_dir, created_at, origin, session_id=None):
    key = f"{pipeline.id}/{run_id}"
    db.execute("INSERT INTO pipeline_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (
        key, pipeline.id, run_id, text, definition_info(pipeline, text)['definition_sha256'],
        _json(_graph(pipeline)), None if scope is None else _json(scope), str(run_dir),
        created_at, origin, session_id,
    ))
    _insert_event(db, key, origin, 'run.started', pipeline.initial,
                  {"scope": scope} if scope is not None else {}, revision=0,
                  session_id=session_id, ts=created_at)
    return _get_run(db, key)


_CONTROL_KINDS = {'run.started', 'transition'}
_REPORT_FIELDS = {
    'task.started': ('label',),
    'task.progress': ('message', 'percent'),
    'task.finished': ('outcome', 'message'),
    'node.blocked': ('reason',),
    'node.unblocked': ('message',),
    'note': ('message',),
}
_HOOK_FIELDS = {
    'session.bound': ('role', 'via'),
    'subagent.started': ('child_session_id', 'parent_session_id'),
    'subagent.dispatched': ('delegation_id', 'subagent_ids', 'mode'),
    'subagent.stopped': ('child_session_id', 'status', 'duration_ms'),
    'tool.finished': ('tool', 'ok', 'duration_ms', 'error'),
    'llm.call': ('model', 'duration_ms', 'input_tokens', 'output_tokens'),
    'turn.interrupted': ('reason',),
    'session.ended': (),
}
_TEXT_LIMITS = {'evidence': 4000, 'message': 2000, 'label': 200, 'error': 200}


def _encode_event_data(data):
    data = dict(data)
    for field, limit in _TEXT_LIMITS.items():
        if field in data and len(data[field]) > limit:
            data[field] = data[field][:limit]
            data['truncated'] = True
    encoded = _json(data)
    if len(encoded.encode('utf-8')) > 16 * 1024:
        raise ValueError("event data exceeds 16 KB")
    return encoded


def _insert_event(db, key, source, kind, node, data, *, revision=None, session_id=None,
                  subagent_id=None, task_id=None, ts=None):
    if kind in _CONTROL_KINDS:
        allowed = {'cli', 'tool', 'import'}
    elif kind in _REPORT_FIELDS:
        allowed = {'cli', 'tool'}
    elif kind in _HOOK_FIELDS:
        allowed = {'hook'}
    else:
        raise ValueError(f"unknown event kind: {kind!r}")
    if source not in allowed:
        raise ValueError(f"invalid source {source!r} for event kind {kind!r}")
    return db.execute("""INSERT INTO pipeline_events
        (run_key, ts, source, kind, node, revision, session_id, subagent_id, task_id, data)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""", (
        key, time.time() if ts is None else ts, source, kind, node, revision,
        session_id, subagent_id, task_id, _encode_event_data(data),
    )).lastrowid


def _decode_event(row):
    event = dict(row)
    del event['run_key']
    event['data'] = json.loads(event['data'])
    return event


def _event_history(db, key, until=None):
    sql = "SELECT * FROM pipeline_events WHERE run_key=?"
    params = (key,)
    if until is not None:
        sql += " AND id<=?"
        params += (until,)
    return [_decode_event(row) for row in db.execute(sql + " ORDER BY id", params)]


def _control_status(node, revision, max_steps):
    if node['final']:
        return 'finished'
    return 'exhausted' if revision == max_steps else 'running'


def _get_position(db, run):
    graph = json.loads(run['graph'])
    event = db.execute("""SELECT revision, data FROM pipeline_events
        WHERE run_key=? AND kind='transition' ORDER BY id DESC LIMIT 1""", (run['run_key'],)).fetchone()
    current = json.loads(event['data'])['to'] if event else graph['initial']
    revision = event['revision'] if event else 0
    node = next(node for node in graph['nodes'] if node['id'] == current)
    return node, revision, graph['max_steps']


def _legacy_info(run, node, revision, max_steps):
    status = _control_status(node, revision, max_steps)
    return {
        "pipeline": run['pipeline'], "definition_sha256": run['definition_sha256'],
        "max_steps": max_steps, "status": status, "revision": revision,
        "current": node if status == 'running' else {**node, "events": {}},
        **({"scope": json.loads(run['scope'])} if run['scope'] is not None else {}),
        "run_dir": run['run_dir'],
    }


def _check_active_source(source, session_id):
    if source not in {'cli', 'tool'}:
        raise ValueError(f"invalid active source: {source!r}")
    if session_id is not None:
        _require_text(session_id, 'session id')


def start(name, run_id, *, scope=None, files=None, session_id=None, source='cli') -> dict:
    """Create a run and freeze the YAML, graph and optional scope."""
    key, run_dir = _run_location(name, run_id)
    _check_active_source(source, session_id)
    text = find_definition(name).read_bytes().decode('utf-8')
    pipeline = parse_definition(text)
    if pipeline.id != name:
        raise ValueError(f"definition id {pipeline.id!r} does not match pipeline {name!r}")
    scope = normalize_scope(scope, [] if files is None else files)
    created_dir = False
    try:
        with _database(write=True) as db:
            if db.execute("SELECT 1 FROM pipeline_runs WHERE run_key=?", (key,)).fetchone():
                raise ValueError(f"run {key!r} already exists")
            run = _insert_run(db, pipeline, run_id, text, scope, run_dir, time.time(), source, session_id)
            node, revision, max_steps = _get_position(db, run)
            if session_id is not None:
                _bind(db, run, session_id, 'owner', source if source == 'tool' else 'terminal', node['id'])
            run_dir.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            run_dir.mkdir(mode=0o700)
            created_dir = True
        return _legacy_info(run, node, revision, max_steps)
    except BaseException:
        if created_dir:
            try:
                run_dir.rmdir()
            except OSError:
                pass  # Never remove artifacts supplied by another process.
        raise


def advance(name, run_id, expected_revision, event, evidence, *, session_id=None, source='cli') -> dict:
    """Check the revision and append one transition under the same write lock."""
    key, _ = _run_location(name, run_id)
    _check_active_source(source, session_id)
    if type(expected_revision) is not int:
        raise ValueError("expected revision must be an integer")
    _require_text(evidence, 'evidence')
    with _database(write=True) as db:
        run = _get_run(db, key)
        node, revision, max_steps = _get_position(db, run)
        if revision != expected_revision:
            raise ValueError(f"revision mismatch: expected {expected_revision}, found {revision}; run status")
        if _control_status(node, revision, max_steps) in STOPPED:
            raise ValueError("run has stopped; cannot advance")
        target = node['events'].get(event) if isinstance(event, str) else None
        if target is None:
            raise ValueError(f"event {event!r} is not available at {node['id']}")
        _insert_event(db, key, source, 'transition', node['id'], {
            "event": event, "from": node['id'], "to": target, "evidence": evidence.strip(),
        }, revision=revision + 1, session_id=session_id)
        node, revision, max_steps = _get_position(db, run)
        if _control_status(node, revision, max_steps) in STOPPED:
            _clear_bindings(db, key)
        elif session_id is not None:
            _bind(db, run, session_id, 'owner', source if source == 'tool' else 'terminal', node['id'])
        return _legacy_info(run, node, revision, max_steps)


def _require_text(value, field):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be non-empty")


def report(name, run_id, kind, *, task_id=None, label=None, message=None, percent=None,
           outcome=None, reason=None, session_id=None, source='cli') -> dict:
    """Append an active event and return its raw event record."""
    key, _ = _run_location(name, run_id)
    _check_active_source(source, session_id)
    if kind not in _REPORT_FIELDS:
        raise ValueError(f"unknown report kind: {kind!r}")
    fields = dict(label=label, message=message, percent=percent, outcome=outcome, reason=reason)
    data = {field: value for field, value in fields.items() if value is not None}
    unexpected = data.keys() - set(_REPORT_FIELDS[kind])
    if unexpected:
        raise ValueError(f"{kind} does not accept: {', '.join(sorted(unexpected))}")
    if kind.startswith('task.'):
        _require_text(task_id, 'task id')
    elif task_id is not None:
        raise ValueError(f"{kind} does not accept a task id")
    if kind == 'node.blocked':
        _require_text(reason, 'reason')
    if kind == 'note':
        _require_text(message, 'message')
    if kind == 'task.finished' and outcome not in ('ok', 'failed', 'skipped'):
        raise ValueError("outcome must be one of: ok, failed, skipped")
    if percent is not None and (type(percent) is not int or not 0 <= percent <= 100):
        raise ValueError("percent must be an integer from 0 to 100")
    for field in data.keys() - {'percent'}:
        if not isinstance(data[field], str):
            raise ValueError(f"{field} must be a string")
    with _database(write=True) as db:
        run = _get_run(db, key)
        node, revision, max_steps = _get_position(db, run)
        if _control_status(node, revision, max_steps) in STOPPED:
            raise ValueError("run has stopped; cannot report")
        event_id = _insert_event(db, key, source, kind, node['id'], data, task_id=task_id, session_id=session_id)
        if session_id is not None:
            _bind(db, run, session_id, 'owner', source if source == 'tool' else 'terminal', node['id'])
        row = db.execute("SELECT * FROM pipeline_events WHERE id=?", (event_id,)).fetchone()
        return _decode_event(row)


def _get_binding(db, session_id):
    if db is None:
        return None
    return db.execute("SELECT * FROM pipeline_bindings WHERE session_id=?", (session_id,)).fetchone()


def get_binding(session_id) -> dict | None:
    """Look up a session by primary key; do not create a database or a binding."""
    with _database() as db:
        binding = _get_binding(db, session_id)
        return dict(binding) if binding is not None else None


def _bind(db, run, session_id, role, via, current, *, anchor=None, parent_session_id=None,
          subagent_id=None):
    identity = (run['run_key'], role, anchor, parent_session_id, subagent_id)
    previous = _get_binding(db, session_id)
    if previous is None or tuple(previous)[1:6] != identity:
        ts = time.time()
        db.execute("""INSERT INTO pipeline_bindings VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET run_key=excluded.run_key, role=excluded.role,
            node=excluded.node, parent_session_id=excluded.parent_session_id,
            subagent_id=excluded.subagent_id, bound_at=excluded.bound_at""", (session_id, *identity, ts))
        _insert_event(db, run['run_key'], 'hook', 'session.bound',
                      anchor if role == 'child' else current, {"role": role, "via": via},
                      session_id=session_id, subagent_id=subagent_id, ts=ts)
        return {
            "session_id": session_id, "run_key": run['run_key'], "role": role, "node": anchor,
            "parent_session_id": parent_session_id, "subagent_id": subagent_id, "bound_at": ts,
        }
    return dict(previous)


def bind_owner(name, run_id, session_id, *, via, busy_timeout_ms=None) -> dict | None:
    """Bind a controlling session, unless the run has already stopped."""
    key, _ = _run_location(name, run_id)
    _require_text(session_id, 'session id')
    if via not in ('tool', 'terminal'):
        raise ValueError("owner binding requires via=tool or terminal")
    with _database(write=True, busy_timeout_ms=busy_timeout_ms) as db:
        run = _get_run(db, key)
        node, revision, max_steps = _get_position(db, run)
        if _control_status(node, revision, max_steps) in STOPPED:
            return None
        return _bind(db, run, session_id, 'owner', via, node['id'])


def bind_child(name, run_id, session_id, *, via, node=None, parent_session_id=None,
               subagent_id=None, busy_timeout_ms=None) -> dict | None:
    """Pin a child to an explicit node or the current node at binding time."""
    key, _ = _run_location(name, run_id)
    _require_text(session_id, 'session id')
    if via not in ('subagent', 'marker'):
        raise ValueError("child binding requires via=subagent or marker")
    for value, field in ((parent_session_id, 'parent session id'), (subagent_id, 'subagent id')):
        if value is not None:
            _require_text(value, field)
    with _database(write=True, busy_timeout_ms=busy_timeout_ms) as db:
        run = _get_run(db, key)
        current, revision, max_steps = _get_position(db, run)
        if _control_status(current, revision, max_steps) in STOPPED:
            return None
        if node is None:
            node = current['id']
        elif not any(item['id'] == node for item in json.loads(run['graph'])['nodes']):
            raise ValueError(f"unknown node: {node!r}")
        return _bind(db, run, session_id, 'child', via, current['id'], anchor=node,
                     parent_session_id=parent_session_id, subagent_id=subagent_id)


def _validate_hook_data(kind, data):
    if kind not in _HOOK_FIELDS or kind == 'session.bound':
        raise ValueError(f"unsupported passive event kind: {kind!r}")
    if data.keys() - set(_HOOK_FIELDS[kind]):
        raise ValueError(f"unexpected fields for {kind}")
    required = {
        'subagent.started': ('child_session_id', 'parent_session_id'),
        'subagent.stopped': ('child_session_id', 'status'),
        'tool.finished': ('tool',),
        'llm.call': ('model',),
    }
    for field in required.get(kind, ()):
        _require_text(data.get(field), field)
    if kind == 'tool.finished' and type(data.get('ok')) is not bool:
        raise ValueError("ok must be a boolean")
    if kind == 'subagent.dispatched':
        if data.get('mode') not in ('background', 'sync'):
            raise ValueError("mode must be background or sync")
        ids = data.get('subagent_ids')
        if not isinstance(ids, list) or not all(isinstance(item, str) and item.strip() for item in ids):
            raise ValueError("subagent_ids must be a list of non-empty strings")
    for field in data.keys() & {'error', 'reason', 'delegation_id'}:
        if not isinstance(data[field], str):
            raise ValueError(f"{field} must be a string")
    if 'duration_ms' in data:
        value = data['duration_ms']
        if type(value) not in (int, float) or not 0 <= value < math.inf:
            raise ValueError("duration_ms must be a finite non-negative number")
    for field in data.keys() & {'input_tokens', 'output_tokens'}:
        if type(data[field]) is not int or data[field] < 0:
            raise ValueError(f"{field} must be a non-negative integer")


def record_passive(session_id, kind, data=None, *, subagent_id=None, binding=None,
                   busy_timeout_ms=None) -> dict | None:
    """Write sanitized hook metadata, or return None for an unbound session.

    Pass the child session for subagent.stopped. Ending a session or stopping a
    child removes its binding in the same transaction as the observation.
    A known binding skips the initial lookup, not the transaction's recheck.
    Hook callers own failure handling and whether to schedule this off-thread.
    """
    if binding is None and get_binding(session_id) is None:
        return None
    data = {} if data is None else dict(data)
    _validate_hook_data(kind, data)
    with _database(write=True, busy_timeout_ms=busy_timeout_ms) as db:
        binding = _get_binding(db, session_id)
        if db is None or binding is None:
            return None
        run = _get_run(db, binding['run_key'])
        current, revision, max_steps = _get_position(db, run)
        if _control_status(current, revision, max_steps) in STOPPED:
            _clear_bindings(db, run['run_key'])
            return None
        node = binding['node'] if binding['role'] == 'child' else current['id']
        if subagent_id is None:
            subagent_id = binding['subagent_id']
        if kind == 'subagent.started' or subagent_id is not None:
            _require_text(subagent_id, 'subagent id')
        if kind == 'subagent.stopped' and (binding['role'] != 'child' or data['child_session_id'] != session_id):
            raise ValueError("subagent.stopped requires the bound child session")
        event_id = _insert_event(db, run['run_key'], 'hook', kind, node, data,
                                 session_id=session_id, subagent_id=subagent_id)
        if kind in ('session.ended', 'subagent.stopped'):
            db.execute("DELETE FROM pipeline_bindings WHERE session_id=?", (session_id,))
        row = db.execute("SELECT * FROM pipeline_events WHERE id=?", (event_id,)).fetchone()
        return _decode_event(row)


def unbind(session_id) -> bool:
    """Release a session and record session.ended so replay can see the removal."""
    return record_passive(session_id, 'session.ended') is not None


def _clear_bindings(db, key):
    return db.execute("DELETE FROM pipeline_bindings WHERE run_key=?", (key,)).rowcount


def clear_stopped_bindings(name, run_id) -> int:
    """Clear a stopped run's bindings; advance already does this atomically."""
    key, _ = _run_location(name, run_id)
    with _database(write=True) as db:
        run = _get_run(db, key)
        if _control_status(*_get_position(db, run)) not in STOPPED:
            raise ValueError("cannot clear bindings for an active run")
        return _clear_bindings(db, key)


def _node_state():
    return {
        "status": "pending", "visits": [], "duration_s": 0.0, "tasks": {}, "subagents": {},
        "tool_calls": 0, "tool_errors": 0, "llm_calls": 0,
        "tokens": {"input": 0, "output": 0}, "blocked": None, "last_activity_at": None,
    }


def _observe_node(state, event):
    kind, ts, data = event['kind'], event['ts'], event['data']
    if kind.startswith('task.'):
        task_id = event['task_id']
        task = state['tasks'].setdefault(task_id, {
            "task_id": task_id, "label": None, "status": "running", "started_at": None,
            "finished_at": None, "last_message": None, "percent": None,
        })
        if kind == 'task.started':
            task.update(label=data.get('label'), status='running', started_at=ts,
                        finished_at=None, last_message=None, percent=None)
        elif kind == 'task.finished':
            task.update(status=data['outcome'], finished_at=ts)
        if 'message' in data:
            task['last_message'] = data['message']
        if 'percent' in data:
            task['percent'] = data['percent']
    elif kind == 'node.blocked':
        state['blocked'] = {"reason": data['reason'], "since": ts}
    elif kind == 'node.unblocked':
        state['blocked'] = None
    elif kind in ('subagent.started', 'subagent.stopped'):
        session = data['child_session_id']
        child = state['subagents'].setdefault(session, {
            "subagent_id": event['subagent_id'], "session_id": session, "status": "running",
            "started_at": None, "stopped_at": None, "duration_ms": None, "result_status": None,
        })
        if kind == 'subagent.started':
            child.update(subagent_id=event['subagent_id'], status='running', started_at=ts,
                         stopped_at=None, duration_ms=None, result_status=None)
        else:
            child.update(status='returned', stopped_at=ts, duration_ms=data.get('duration_ms'),
                         result_status=data['status'])
    elif kind == 'tool.finished':
        state['tool_calls'] += 1
        state['tool_errors'] += int(not data['ok'])
    elif kind == 'llm.call':
        state['llm_calls'] += 1
        state['tokens']['input'] += data.get('input_tokens', 0)
        state['tokens']['output'] += data.get('output_tokens', 0)


def _record_activity(state, ts):
    if state['last_activity_at'] is None or ts > state['last_activity_at']:
        state['last_activity_at'] = ts


def _enter_node(state, ts, via_event):
    state['status'] = 'current'
    state['visits'].append({"entered_at": ts, "exited_at": None, "via_event": via_event})
    _record_activity(state, ts)


def _read_bindings(db, key, until):
    if until is None:
        return [dict(row) for row in db.execute("""SELECT session_id, role, node, bound_at
            FROM pipeline_bindings WHERE run_key=? ORDER BY bound_at, session_id""", (key,))]
    # A session can be rebound to another run, so its latest event may not be in this run.
    return [
        {"session_id": row['session_id'], "role": role,
         "node": row['node'] if role == 'child' else None, "bound_at": row['ts']}
        for row in db.execute("""SELECT e.session_id, e.node, e.ts, e.data FROM pipeline_events e
            WHERE e.run_key=? AND e.id<=? AND e.kind='session.bound' AND NOT EXISTS (
                SELECT 1 FROM pipeline_events later WHERE later.id>e.id AND later.id<=?
                AND later.session_id=e.session_id
                AND later.kind IN ('session.bound', 'session.ended', 'subagent.stopped')
            ) ORDER BY e.ts, e.session_id""", (key, until, until))
        for role in (json.loads(row['data'])['role'],)
    ]


def _project(run, events, now):
    graph = json.loads(run['graph'])
    nodes = {node['id']: node for node in graph['nodes']}
    states = {node: _node_state() for node in nodes}
    current = graph['initial']
    created_at = run['created_at']
    revision = 0
    transitions = []
    session_activity = {}
    # A task is one entity per run: it stays under the node that last started it.
    task_homes = {}
    last_activity = created_at
    for event in events:
        ts, kind, data = event['ts'], event['kind'], event['data']
        last_activity = max(last_activity, ts)
        session = event['session_id']
        if session is not None:
            session_activity[session] = max(ts, session_activity.get(session, ts))
        state = states[event['node']]
        _record_activity(state, ts)
        if kind == 'run.started':
            _enter_node(state, ts, None)
        elif kind == 'transition':
            revision = event['revision']
            state['status'] = 'done'
            state['visits'][-1]['exited_at'] = ts
            state['blocked'] = None
            current = data['to']
            transitions.append({"revision": revision, "ts": ts, **{
                field: data[field] for field in ('event', 'from', 'to', 'evidence')
            }})
            _enter_node(states[current], ts, data['event'])
        elif kind.startswith('task.'):
            task_id = event['task_id']
            home = task_homes.get(task_id)
            if kind == 'task.started' and home not in (None, event['node']):
                states[home]['tasks'].pop(task_id, None)
                home = None
            if home is None:
                home = task_homes[task_id] = event['node']
            _observe_node(states[home], event)
        else:
            _observe_node(state, event)

    status = _control_status(nodes[current], revision, graph['max_steps'])
    stopped = status in STOPPED
    end = transitions[-1]['ts'] if stopped else now
    blocked = states[current]['blocked']
    if not stopped:
        if blocked is not None:
            status = 'blocked'
        elif now - last_activity > STALL_AFTER_S:
            status = 'stalled'
    counts = {"tasks_open": 0, "tasks_failed": 0, "subagents_running": 0, "tool_errors": 0}
    for state in states.values():
        state['duration_s'] = sum(
            ((end if visit['exited_at'] is None else visit['exited_at']) - visit['entered_at'])
            for visit in state['visits']
        ) if state['visits'] else 0.0
        state['tasks'] = list(state['tasks'].values())
        state['subagents'] = list(state['subagents'].values())
        for child in state['subagents']:
            started = child['started_at']
            if (child['status'] == 'running' and started is not None
                    and now - max(started, session_activity.get(child['session_id'], started)) > STALL_AFTER_S):
                child['status'] = 'stale'
        counts['tasks_open'] += sum(task['status'] == 'running' for task in state['tasks'])
        counts['tasks_failed'] += sum(task['status'] == 'failed' for task in state['tasks'])
        counts['subagents_running'] += sum(child['status'] == 'running' for child in state['subagents'])
        counts['tool_errors'] += state['tool_errors']
    summary = {
        "run_key": run['run_key'], "pipeline": run['pipeline'], "run_id": run['run_id'],
        "status": status, "current_node": current, "revision": revision, "max_steps": graph['max_steps'],
        "progress": {"visited": sum(bool(state['visits']) for state in states.values()), "total": len(nodes)},
        "created_at": created_at, "last_activity_at": last_activity, "elapsed_s": end - created_at,
        "counts": counts, "blocked_reason": blocked['reason'] if blocked else None,
        "scope": None if run['scope'] is None else json.loads(run['scope']),
    }
    return summary, graph, states, transitions


def _detail(db, run, events, now, until=None):
    summary, graph, states, transitions = _project(run, events, now)
    return {
        **summary, "definition_sha256": run['definition_sha256'], "initial": graph['initial'],
        "nodes": graph['nodes'], "node_states": states, "transitions": transitions,
        "bindings": [] if summary['status'] in STOPPED else _read_bindings(db, run['run_key'], until),
        "as_of_event_id": events[-1]['id'],
    }


def status(name, run_id, *, history=False, graph=False) -> dict:
    """Return CLI-compatible fields plus derived runtime detail."""
    key, _ = _run_location(name, run_id)
    with _database() as db:
        run = _get_run(db, key)
        events = _event_history(db, key)
        detail = _detail(db, run, events, time.time())
    node = next(node for node in detail['nodes'] if node['id'] == detail['current_node'])
    result = _legacy_info(run, node, detail['revision'], detail['max_steps'])
    result['runtime'] = detail
    if history:
        result['history'] = [
            {"event": item['event'], "evidence": item['evidence'], "recorded_at":
             datetime.fromtimestamp(item['ts'], timezone.utc).isoformat(timespec='seconds')}
            for item in detail['transitions']
        ]
        result['events'] = events
    if graph:
        result.update(initial=detail['initial'], nodes=detail['nodes'])
    return result


def _check_integer(value, field, *, minimum, maximum=2**63 - 1):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{field} must be an integer from {minimum} to {maximum}")


def get_detail(name, run_id, *, until=None) -> dict:
    """Return detail; replay uses an inclusive global event id and its timestamp."""
    key, _ = _run_location(name, run_id)
    if until is not None:
        _check_integer(until, 'until', minimum=1)
    with _database() as db:
        run = _get_run(db, key)
        assert db is not None  # _get_run requires an initialized schema.
        events = _event_history(db, key, until)
        now = time.time()
        if until is not None:
            cursor = db.execute("SELECT ts FROM pipeline_events WHERE id=?", (until,)).fetchone()
            if cursor is None:
                raise ValueError(f"unknown event id: {until}")
            if not events:
                raise RunNotFoundError(f"run {key!r} did not exist at event {until}")
            now = cursor['ts']
        return _detail(db, run, events, now, until)


def get_events(name, run_id, *, after=0, limit=200) -> dict:
    """Page through raw events strictly after the supplied cursor."""
    key, _ = _run_location(name, run_id)
    _check_integer(after, 'after', minimum=0)
    _check_integer(limit, 'limit', minimum=1, maximum=500)
    with _database() as db:
        _get_run(db, key)
        assert db is not None
        events = [_decode_event(row) for row in db.execute("""SELECT * FROM pipeline_events
            WHERE run_key=? AND id>? ORDER BY id LIMIT ?""", (key, after, limit))]
    return {"events": events, "next_after": events[-1]['id'] if events else after}


def list_runs(*, pipeline=None, status=None) -> dict:
    """Return run summaries in descending order of last activity."""
    if pipeline is not None:
        identifier(pipeline, 'pipeline name')
    if status is not None and status not in STATUSES:
        raise ValueError(f"invalid run status: {status!r}")
    runs = []
    with _database() as db:
        if db is not None:
            sql = 'SELECT * FROM pipeline_runs'
            params = ()
            if pipeline is not None:
                sql += ' WHERE pipeline=?'
                params = (pipeline,)
            now = time.time()
            for run in db.execute(sql, params):
                summary, _, _, _ = _project(run, _event_history(db, run['run_key']), now)
                if status is None or summary['status'] == status:
                    runs.append(summary)
    runs.sort(key=lambda item: (-item['last_activity_at'], item['run_key']))
    return {"runs": runs}


def list_pipelines() -> dict:
    """List available definitions and the persisted run count for each name."""
    with _database() as db:
        counts = {} if db is None else dict(db.execute(
            "SELECT pipeline, COUNT(*) FROM pipeline_runs GROUP BY pipeline"
        ).fetchall())
    pipelines = []
    for scope in ('pub', 'pri'):
        root = layout_path(scope)
        if not root.exists():
            continue
        for candidate in sorted(root.iterdir()):
            name = candidate.name
            if IDENTIFIER.fullmatch(name) and layout_path(scope, name, DEFINITION_FILE).is_file():
                pipelines.append({"name": name, "scope": scope, "runs": counts.get(name, 0)})
    return {"pipelines": pipelines}


def _load_legacy(state_path, name):
    if state_path.is_symlink():
        raise ValueError("run state must not be a symlink")
    state = json.loads(state_path.read_text(encoding='utf-8'))
    if not isinstance(state, dict) or type(state.get('version')) is not int:
        raise ValueError("unsupported run state format")
    if state['version'] == 1:
        raise ValueError("XML-era run; resume with the previous controller, or start a new YAML run")
    if state['version'] != STATE_VERSION:
        raise ValueError("unsupported run state format")
    text = state.get('definition')
    history = state.get('history')
    if not isinstance(text, str) or not isinstance(history, list):
        raise ValueError("invalid run state")
    scope = state.get('scope')
    if 'scope' in state:
        if not isinstance(scope, dict) or set(scope) != {'mode', 'files'}:
            raise ValueError("invalid run scope")
        if normalize_scope(scope['mode'], scope['files']) != scope:
            raise ValueError("invalid run scope")
    pipeline = parse_definition(text)
    if pipeline.id != name:
        raise ValueError(f"run definition id {pipeline.id!r} does not match pipeline {name!r}")
    if len(history) > pipeline.max_steps:
        raise ValueError("run history exceeds max_steps")
    current = pipeline.initial
    transitions = []
    for index, entry in enumerate(history, start=1):
        if not isinstance(entry, dict) or not all(
            isinstance(entry.get(field), str) and entry[field].strip()
            for field in ('event', 'evidence', 'recorded_at')
        ):
            raise ValueError(f"invalid history entry {index}")
        event = entry['event']
        target = pipeline.nodes[current].transitions.get(event)
        if target is None:
            raise ValueError(f"invalid transition in history entry {index}")
        try:
            recorded = datetime.fromisoformat(entry['recorded_at'])
            if recorded.tzinfo is None:
                recorded = recorded.replace(tzinfo=timezone.utc)
            ts = recorded.timestamp()
        except (OverflowError, ValueError) as exc:
            raise ValueError(f"invalid recorded_at in history entry {index}: {exc}") from exc
        data = {"event": event, "from": current, "to": target, "evidence": entry['evidence']}
        _encode_event_data(data)  # A dry-run must enforce the same size limit as insertion.
        transitions.append((ts, data))
        current = target
    created_at = transitions[0][0] if transitions else state_path.stat().st_mtime
    _encode_event_data({"scope": scope} if scope is not None else {})
    return pipeline, text, scope, created_at, transitions


def _run_exists(db, key):
    return db is not None and db.execute("SELECT 1 FROM pipeline_runs WHERE run_key=?", (key,)).fetchone() is not None


def import_legacy(*, dry_run=False) -> dict:
    """Validate or import legacy files individually, without changing those files."""
    results = []
    for path in sorted(layout_path('pri').glob('*/runs/*/state.json')):
        name, _, run_id, _ = path.relative_to(PIPELINE_DIR / 'pri').parts
        result = {"run_key": f"{name}/{run_id}"}
        try:
            key, run_dir = _run_location(name, run_id)
            with _database() as db:
                exists = _run_exists(db, key)
            if not exists:
                pipeline, text, scope, created_at, transitions = _load_legacy(run_dir / STATE_FILE, name)
                if not dry_run:
                    with _database(write=True) as db:
                        exists = _run_exists(db, key)
                        if not exists:
                            _insert_run(db, pipeline, run_id, text, scope, run_dir, created_at, 'import')
                            for revision, (ts, data) in enumerate(transitions, start=1):
                                _insert_event(db, key, 'import', 'transition', data['from'], data,
                                              revision=revision, ts=ts)
            if exists:
                result.update(status='skipped', reason='run already exists')
            else:
                result.update(status='imported', reason='would import' if dry_run else 'imported')
        except (OSError, ValueError, OverflowError, sqlite3.Error, *YAML_ERRORS) as exc:
            result.update(status='failed', reason=str(exc))
        results.append(result)
    counts = {kind: sum(item['status'] == kind for item in results)
              for kind in ('imported', 'skipped', 'failed')}
    return {"dry_run": dry_run, **counts, "results": results}
