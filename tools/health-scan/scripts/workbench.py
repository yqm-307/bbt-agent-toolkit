#!/usr/bin/env python3
"""SQLite workbench for normalized health-scan issues.

The workbench imports verified run artifacts and stores issue decisions separately
from scan observations. It does not call Hermes, create PRs, or change repositories.
"""
import argparse
from contextlib import contextmanager
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys

from issue_ledger import digest


SCHEMA_VERSION = 2
HANDLING_MODES = ('auto_candidate', 'co_review', 'reframe')
DECISION_STATES = (
    'new', 'triaged', 'discussing', 'plan_ready', 'awaiting_authorization',
    'approved', 'rejected', 'snoozed',
)
DELIVERY_STATES = (
    'not_started', 'planned', 'in_progress', 'pr_open', 'awaiting_review',
    'merged', 'done', 'cancelled',
)
DECISION_TRANSITIONS = {
    'new': {'triaged', 'discussing', 'snoozed', 'rejected'},
    'triaged': {'discussing', 'plan_ready', 'snoozed', 'rejected'},
    'discussing': {'triaged', 'plan_ready', 'snoozed', 'rejected'},
    'plan_ready': {'discussing', 'awaiting_authorization', 'rejected'},
    'awaiting_authorization': {'plan_ready', 'approved', 'rejected'},
    'approved': set(),
    'rejected': {'triaged'},
    'snoozed': {'triaged', 'discussing'},
}
DELIVERY_TRANSITIONS = {
    'not_started': {'planned', 'cancelled'},
    'planned': {'in_progress', 'cancelled'},
    'in_progress': {'pr_open', 'cancelled'},
    'pr_open': {'awaiting_review', 'cancelled'},
    'awaiting_review': {'in_progress', 'merged', 'cancelled'},
    'merged': {'done'},
    'done': set(),
    'cancelled': {'planned'},
}


def now_text():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')


def default_db_path():
    return Path('~/.bbt/health-scan/health-scan-workbench.sqlite').expanduser()


def json_text(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def read_jsonl(path):
    if not Path(path).is_file():
        return []
    return [json.loads(line) for line in Path(path).read_text(encoding='utf-8').splitlines() if line.strip()]


def read_json(path, default):
    file_path = Path(path)
    if not file_path.is_file():
        return default
    return json.loads(file_path.read_text(encoding='utf-8'))


@contextmanager
def open_workbench(path=None):
    database = Path(path or os.environ.get('BBT_HEALTH_SCAN_WORKBENCH_DB') or default_db_path()).expanduser()
    database.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(database.parent, 0o700)
    if database.exists():
        os.chmod(database, 0o600)
    connection = sqlite3.connect(database, timeout=5)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute('PRAGMA foreign_keys = ON')
        connection.execute('PRAGMA journal_mode = WAL')
        connection.execute('PRAGMA busy_timeout = 5000')
        initialize(connection)
        os.chmod(database, 0o600)
        for suffix in ('-wal', '-shm'):
            sidecar = Path(str(database) + suffix)
            if sidecar.exists():
                os.chmod(sidecar, 0o600)
        yield connection
    finally:
        connection.close()


def initialize(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            applied_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS scan_runs (
            id TEXT PRIMARY KEY,
            window_start TEXT,
            window_end TEXT,
            source_path TEXT NOT NULL,
            source_digest TEXT NOT NULL,
            prompt_versions TEXT NOT NULL,
            imported_at TEXT NOT NULL,
            metadata_json TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS issues (
            id TEXT PRIMARY KEY,
            schema_version TEXT NOT NULL,
            category TEXT NOT NULL,
            scan_verdict TEXT NOT NULL,
            scan_disposition TEXT NOT NULL,
            title TEXT NOT NULL,
            background TEXT NOT NULL,
            impact TEXT NOT NULL,
            benefit TEXT NOT NULL,
            tradeoffs TEXT NOT NULL,
            next_step TEXT NOT NULL,
            done_when TEXT NOT NULL,
            extensions_json TEXT NOT NULL DEFAULT '{}',
            confidence TEXT,
            risk TEXT,
            handling_mode TEXT NOT NULL,
            decision_state TEXT NOT NULL,
            delivery_state TEXT NOT NULL,
            target TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            last_seen_run_id TEXT,
            FOREIGN KEY (last_seen_run_id) REFERENCES scan_runs(id)
        );
        CREATE TABLE IF NOT EXISTS issue_evidence (
            issue_id TEXT NOT NULL,
            evidence_ref TEXT NOT NULL,
            source TEXT,
            occurrence_key TEXT,
            observed_at TEXT,
            payload_json TEXT NOT NULL,
            first_seen_run_id TEXT,
            last_seen_run_id TEXT,
            PRIMARY KEY (issue_id, evidence_ref),
            FOREIGN KEY (issue_id) REFERENCES issues(id) ON DELETE CASCADE,
            FOREIGN KEY (first_seen_run_id) REFERENCES scan_runs(id),
            FOREIGN KEY (last_seen_run_id) REFERENCES scan_runs(id)
        );
        CREATE TABLE IF NOT EXISTS issue_comments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            issue_id TEXT NOT NULL,
            author_type TEXT NOT NULL,
            author_id TEXT,
            body TEXT NOT NULL,
            hermes_session_id TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY (issue_id) REFERENCES issues(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS issue_links (
            issue_id TEXT NOT NULL,
            link_type TEXT NOT NULL,
            target TEXT NOT NULL,
            label TEXT,
            metadata_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            PRIMARY KEY (issue_id, link_type, target),
            FOREIGN KEY (issue_id) REFERENCES issues(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS issue_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            issue_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            actor_type TEXT NOT NULL,
            actor_id TEXT,
            from_value TEXT,
            to_value TEXT,
            payload_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            FOREIGN KEY (issue_id) REFERENCES issues(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS issue_state_index
            ON issues (handling_mode, decision_state, delivery_state, updated_at);
        CREATE INDEX IF NOT EXISTS issue_comment_index
            ON issue_comments (issue_id, created_at);
        CREATE INDEX IF NOT EXISTS issue_event_index
            ON issue_events (issue_id, created_at);
    ''')
    version = db.execute('SELECT COALESCE(MAX(version), 0) FROM schema_migrations').fetchone()[0]
    if version == 0:
        db.execute('INSERT INTO schema_migrations VALUES (?, ?)', (SCHEMA_VERSION, now_text()))
        db.commit()
    elif version == 1:
        db.executescript('''
            ALTER TABLE scan_runs ADD COLUMN source_digest TEXT NOT NULL DEFAULT '';
            ALTER TABLE issues ADD COLUMN scan_verdict TEXT NOT NULL DEFAULT 'unknown';
            ALTER TABLE issues ADD COLUMN scan_disposition TEXT NOT NULL DEFAULT 'unknown';
        ''')
        db.execute('INSERT INTO schema_migrations VALUES (?, ?)', (SCHEMA_VERSION, now_text()))
        db.commit()
    elif version != SCHEMA_VERSION:
        raise sqlite3.DatabaseError(f'unsupported workbench schema: {version}')


def handling_mode(category, verdict='confirmed', disposition='new'):
    if verdict != 'confirmed' or disposition not in ('new', 'regression', 'worsened'):
        return 'reframe'
    if category == 'repeat_work':
        return 'auto_candidate'
    if category in ('human_review', 'ai_review', 'adoption_gap', 'info_gap'):
        return 'co_review'
    return 'reframe'


def run_digest(run_path):
    digest_input = []
    for name in ('meta.json', 'verified.jsonl', 'events.jsonl', 'interventions.jsonl'):
        file_path = run_path / name
        if file_path.is_file():
            digest_input.append(name.encode() + b'\0' + file_path.read_bytes())
    return hashlib.sha256(b'\0'.join(digest_input)).hexdigest()


def card_content(row):
    card = row.get('map') or {}
    verified = row.get('out') or {}
    action = card.get('action') or verified.get('suggestion') or ''
    target = card.get('target') or ''
    return {
        'title': card.get('title') or verified.get('scope') or row.get('key', ''),
        'background': card.get('background') or card.get('summary') or verified.get('cause') or '',
        'impact': card.get('impact') or f'{action}，落点：{target}'.strip('，') or '',
        'benefit': card.get('benefit') or '减少该类问题再次发生',
        'tradeoffs': card.get('side_effects') or '未记录明显副作用',
        'next_step': card.get('next_step') or action,
        'done_when': card.get('done_when') or '完成交付并补充验证证据',
        'target': target,
        'extensions': {
            'summary': card.get('summary', ''),
            'action': action,
            'layer': card.get('layer'),
            'reason': card.get('reason') or verified.get('reason'),
            'machine_status': row.get('status'),
        },
    }


def event_map(run_dir):
    events = {}
    for name in ('events.jsonl', 'interventions.jsonl'):
        for event in read_jsonl(Path(run_dir) / name):
            events[event['ref']] = event
    return events


def import_run(db, run_dir, run_id=None):
    run_path = Path(run_dir).expanduser().resolve()
    meta = read_json(run_path / 'meta.json', {})
    verified = read_jsonl(run_path / 'verified.jsonl')
    if not verified:
        raise ValueError(f'verified.jsonl is empty or missing: {run_path}')
    source_digest = run_digest(run_path)
    if run_id is None:
        run_id = f"{run_path.name}:{meta.get('window_end') or 'unknown'}:{source_digest[:16]}"
    imported_at = now_text()
    prompt_versions = meta.get('prompt_versions') or meta.get('prompts') or {}
    with db:
        existing_run = db.execute('SELECT source_digest FROM scan_runs WHERE id=?', (run_id,)).fetchone()
        if existing_run and existing_run['source_digest'] not in ('', source_digest):
            raise ValueError(f'run_id already refers to different scan content: {run_id}')
        db.execute('''
            INSERT INTO scan_runs(id, window_start, window_end, source_path,
                                  source_digest, prompt_versions, imported_at, metadata_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                source_path=excluded.source_path,
                source_digest=excluded.source_digest,
                prompt_versions=excluded.prompt_versions,
                imported_at=excluded.imported_at,
                metadata_json=excluded.metadata_json
        ''', (run_id, meta.get('window_start'), meta.get('window_end'), str(run_path),
              source_digest, json_text(prompt_versions), imported_at, json_text(meta)))
        events = event_map(run_path)
        imported = 0
        for row in verified:
            if row.get('status') != 'ok' or not row.get('issue_id') or not row.get('map'):
                continue
            issue_id = row['issue_id']
            content = card_content(row)
            category = row['map'].get('category') or 'unknown'
            existing = db.execute(
                'SELECT created_at, handling_mode, decision_state, delivery_state FROM issues WHERE id=?',
                (issue_id,)).fetchone()
            created_at = existing['created_at'] if existing else imported_at
            verdict = (row.get('out') or {}).get('verdict') or 'unknown'
            disposition = row.get('disposition') or 'unknown'
            mode = existing['handling_mode'] if existing else handling_mode(category, verdict, disposition)
            decision_state = existing['decision_state'] if existing else 'new'
            delivery_state = existing['delivery_state'] if existing else 'not_started'
            db.execute('''
                INSERT INTO issues(
                    id, schema_version, category, scan_verdict, scan_disposition, title, background, impact, benefit,
                    tradeoffs, next_step, done_when, extensions_json, confidence, risk,
                    handling_mode, decision_state, delivery_state, target, created_at,
                    updated_at, last_seen_run_id)
                VALUES (?, 'issue.v1', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    category=excluded.category,
                    scan_verdict=excluded.scan_verdict,
                    scan_disposition=excluded.scan_disposition,
                    title=excluded.title,
                    background=excluded.background,
                    impact=excluded.impact,
                    benefit=excluded.benefit,
                    tradeoffs=excluded.tradeoffs,
                    next_step=excluded.next_step,
                    done_when=excluded.done_when,
                    extensions_json=excluded.extensions_json,
                    confidence=excluded.confidence,
                    target=excluded.target,
                    updated_at=excluded.updated_at,
                    last_seen_run_id=excluded.last_seen_run_id
            ''', (issue_id, category, verdict, disposition, content['title'], content['background'], content['impact'],
                  content['benefit'], content['tradeoffs'], content['next_step'], content['done_when'],
                  json_text(content['extensions']), row['map'].get('confidence'), None, mode,
                  decision_state, delivery_state, content['target'], created_at, imported_at, run_id))
            refs = (row.get('out') or {}).get('independent_refs') or row['map'].get('event_refs') or []
            for ref in refs:
                event = events.get(ref, {})
                db.execute('''
                    INSERT INTO issue_evidence(
                        issue_id, evidence_ref, source, occurrence_key, observed_at,
                        payload_json, first_seen_run_id, last_seen_run_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(issue_id, evidence_ref) DO UPDATE SET
                        source=excluded.source,
                        occurrence_key=excluded.occurrence_key,
                        observed_at=excluded.observed_at,
                        payload_json=excluded.payload_json,
                        last_seen_run_id=excluded.last_seen_run_id
                ''', (issue_id, ref, event.get('source'),
                      digest(event['session']) if event.get('session') else None,
                      event.get('ts') or event.get('date'), json_text(event), run_id, run_id))
            imported += 1
    return {'run_id': run_id, 'issues': imported, 'source_path': str(run_path)}


def list_issues(db, mode=None, decision_state=None, delivery_state=None):
    clauses, values = [], []
    for name, value in (('handling_mode', mode), ('decision_state', decision_state),
                        ('delivery_state', delivery_state)):
        if value:
            clauses.append(f'{name}=?')
            values.append(value)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ''
    return db.execute(
        f'''SELECT id, category, title, handling_mode, decision_state,
                   delivery_state, target, updated_at
            FROM issues{where} ORDER BY updated_at DESC, id''', values).fetchall()


def get_issue(db, issue_id):
    issue = db.execute('SELECT * FROM issues WHERE id=?', (issue_id,)).fetchone()
    if issue is None:
        raise ValueError(f'unknown issue: {issue_id}')
    result = dict(issue)
    result['extensions'] = json.loads(result.pop('extensions_json'))
    result['evidence'] = [dict(row) for row in db.execute(
        'SELECT evidence_ref, source, occurrence_key, observed_at, payload_json FROM issue_evidence WHERE issue_id=? ORDER BY observed_at',
        (issue_id,))]
    result['comments'] = [dict(row) for row in db.execute(
        'SELECT id, author_type, author_id, body, hermes_session_id, created_at FROM issue_comments WHERE issue_id=? ORDER BY id',
        (issue_id,))]
    return result


def update_fields(db, issue_id, changes, actor='user'):
    allowed = {
        'handling_mode': HANDLING_MODES,
        'decision_state': DECISION_STATES,
        'delivery_state': DELIVERY_STATES,
    }
    for field, value in changes.items():
        if field not in allowed or value not in allowed[field]:
            raise ValueError(f'invalid {field}: {value}')
    with db:
        issue = db.execute(
            'SELECT handling_mode, decision_state, delivery_state FROM issues WHERE id=?',
            (issue_id,)).fetchone()
        if issue is None:
            raise ValueError(f'unknown issue: {issue_id}')
        previous = {field: issue[field] for field in changes}
        for field, value in changes.items():
            old_value = previous[field]
            if field == 'decision_state' and value != old_value and value not in DECISION_TRANSITIONS[old_value]:
                raise ValueError(f'invalid decision transition: {old_value} -> {value}')
            if field == 'delivery_state' and value != old_value and value not in DELIVERY_TRANSITIONS[old_value]:
                raise ValueError(f'invalid delivery transition: {old_value} -> {value}')
        results = []
        for field, value in changes.items():
            old_value = previous[field]
            if value == old_value:
                results.append({'issue_id': issue_id, 'field': field, 'from': old_value, 'to': value})
                continue
            changed_at = now_text()
            db.execute(f'UPDATE issues SET {field}=?, updated_at=? WHERE id=?',
                       (value, changed_at, issue_id))
            db.execute('''INSERT INTO issue_events(
                             issue_id, event_type, actor_type, actor_id, from_value,
                             to_value, payload_json, created_at)
                         VALUES (?, ?, ?, ?, ?, ?, '{}', ?)''',
                       (issue_id, f'{field}_changed', actor, actor, old_value, value, changed_at))
            results.append({'issue_id': issue_id, 'field': field, 'from': old_value, 'to': value})
    return results


def update_field(db, issue_id, field, value, actor='user'):
    return update_fields(db, issue_id, {field: value}, actor)[0]


def add_comment(db, issue_id, body, author_type='user', author_id=None, hermes_session_id=None):
    if not body.strip():
        raise ValueError('comment is empty')
    created_at = now_text()
    with db:
        if db.execute('SELECT 1 FROM issues WHERE id=?', (issue_id,)).fetchone() is None:
            raise ValueError(f'unknown issue: {issue_id}')
        cursor = db.execute('''INSERT INTO issue_comments(
                                  issue_id, author_type, author_id, body,
                                  hermes_session_id, created_at)
                              VALUES (?, ?, ?, ?, ?, ?)''',
                            (issue_id, author_type, author_id, body, hermes_session_id, created_at))
        db.execute('UPDATE issues SET updated_at=? WHERE id=?', (created_at, issue_id))
        db.execute('''INSERT INTO issue_events(
                         issue_id, event_type, actor_type, actor_id, payload_json, created_at)
                     VALUES (?, 'comment_added', ?, ?, ?, ?)''',
                   (issue_id, author_type, author_id, json_text({'comment_id': cursor.lastrowid}), created_at))
    return {'issue_id': issue_id, 'comment_id': cursor.lastrowid, 'created_at': created_at}


def emit(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


def build_parser():
    parser = argparse.ArgumentParser(description='Health-scan SQLite decision workbench')
    parser.add_argument('--db', help='SQLite workbench path')
    subparsers = parser.add_subparsers(dest='command', required=True)

    import_parser = subparsers.add_parser('import-run')
    import_parser.add_argument('--run-dir', required=True)
    import_parser.add_argument('--run-id')

    list_parser = subparsers.add_parser('list')
    list_parser.add_argument('--mode', choices=HANDLING_MODES)
    list_parser.add_argument('--decision-state', choices=DECISION_STATES)
    list_parser.add_argument('--delivery-state', choices=DELIVERY_STATES)

    show_parser = subparsers.add_parser('show')
    show_parser.add_argument('issue_id')

    update_parser = subparsers.add_parser('update')
    update_parser.add_argument('issue_id')
    update_parser.add_argument('--mode', choices=HANDLING_MODES)
    update_parser.add_argument('--decision-state', choices=DECISION_STATES)
    update_parser.add_argument('--delivery-state', choices=DELIVERY_STATES)

    comment_parser = subparsers.add_parser('comment')
    comment_parser.add_argument('issue_id')
    comment_parser.add_argument('body')
    comment_parser.add_argument('--author-type', default='user')
    comment_parser.add_argument('--author-id')
    comment_parser.add_argument('--hermes-session-id')
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        with open_workbench(args.db) as db:
            if args.command == 'import-run':
                emit(import_run(db, args.run_dir, args.run_id))
            elif args.command == 'list':
                emit([dict(row) for row in list_issues(
                    db, args.mode, args.decision_state, args.delivery_state)])
            elif args.command == 'show':
                emit(get_issue(db, args.issue_id))
            elif args.command == 'update':
                changes = {
                    field: value for field, value in (
                        ('handling_mode', args.mode),
                        ('decision_state', args.decision_state),
                        ('delivery_state', args.delivery_state),
                    ) if value
                }
                emit(update_fields(db, args.issue_id, changes))
            elif args.command == 'comment':
                emit(add_comment(db, args.issue_id, args.body, args.author_type,
                                 args.author_id, args.hermes_session_id))
    except (OSError, ValueError, sqlite3.DatabaseError) as error:
        raise SystemExit(f'workbench failed ({type(error).__name__}): {error}') from error


if __name__ == '__main__':
    main()
