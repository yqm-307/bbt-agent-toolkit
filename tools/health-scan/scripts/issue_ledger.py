"""Local health-scan issue state. Evidence is identified by reference, not text."""
import fcntl
import hashlib
import json
import os
import sqlite3
from contextlib import contextmanager
from difflib import SequenceMatcher
from pathlib import Path
from uuid import uuid4

DAY = 86400


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def evidence_weight(observations, now):
    # The database holds at most one timestamp per independent occurrence and decision.
    times = sorted((e['ts'] for e in observations if e['ts'] <= now), reverse=True)[:3]
    return sum(2 ** (-(now - ts) / (30 * DAY)) for ts in times)


@contextmanager
def open_ledger():
    path = Path(os.environ.get('BBT_HEALTH_SCAN_DB') or '~/.bbt/pipeline/health-scan.db').expanduser()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        # All writers take the same nonblocking lock, including manual decisions and delivery receipts.
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        db = sqlite3.connect(path, timeout=5)
        try:
            yield initialize(db)
        finally:
            db.close()
    finally:
        os.close(fd)


def initialize(db):
    db.execute('PRAGMA foreign_keys = ON')
    db.execute('PRAGMA journal_mode = WAL')
    version, = db.execute('PRAGMA user_version').fetchone()
    if version == 0:
        db.executescript('''
            BEGIN IMMEDIATE;
            CREATE TABLE IF NOT EXISTS issues (id TEXT PRIMARY KEY, snapshot TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS evidence (
                issue_id TEXT NOT NULL REFERENCES issues(id),
                decision TEXT NOT NULL, occurrence TEXT NOT NULL, ref TEXT NOT NULL, ts REAL NOT NULL,
                PRIMARY KEY (issue_id, decision, occurrence)
            );
            CREATE TABLE IF NOT EXISTS announcements (
                issue_id TEXT NOT NULL REFERENCES issues(id), alert TEXT NOT NULL,
                PRIMARY KEY (issue_id, alert)
            );
            PRAGMA user_version = 1;
            COMMIT;
        ''')
    elif version != 1:
        raise sqlite3.DatabaseError(f'unsupported health-scan ledger schema: {version}')
    return IssueLedger(db)


class IssueLedger:
    def __init__(self, db):
        self.db = db
        self.issues = {}
        occurrences = {}
        for issue_id, decision, occurrence, ref, ts in db.execute(
                'SELECT issue_id, decision, occurrence, ref, ts FROM evidence'):
            occurrences.setdefault(issue_id, {}).setdefault(decision, {})[occurrence] = {'ref': ref, 'ts': ts}
        for issue_id, snapshot in db.execute('SELECT id, snapshot FROM issues'):
            self.issues[issue_id] = dict(json.loads(snapshot), issue_id=issue_id, observations=occurrences.get(issue_id, {}))
        self.announced = set(db.execute('SELECT issue_id, alert FROM announcements'))

    def find_history(self, candidate, events, *, exact_refs=False):
        refs = set(events)
        key = candidate['title'] + ' ' + candidate['summary']
        matches = []
        for issue in self.issues.values():
            if issue['category'] != candidate['category']:
                continue
            known_refs = {e['ref'] for obs in issue['observations'].values() for e in obs.values()}
            ref_overlap = len(refs & known_refs)
            if exact_refs:
                if not ref_overlap:
                    continue
                matches.append((ref_overlap, 1.0, issue['issue_id'], issue))
                continue
            similarity = max(SequenceMatcher(None, key, name, autojunk=False).ratio()
                             for name in issue['aliases'])
            if ref_overlap or similarity >= 0.45:
                matches.append((ref_overlap, similarity, issue['issue_id'], issue))
        # ponytail: direct branches use exact refs; model branches retain bounded fuzzy recall.
        return [entry[-1] for entry in sorted(matches, reverse=True)[:8]]

    def display(self, issue):
        status = issue['status']
        pending = issue.get('alert')
        if status == 'open' and pending and (issue['issue_id'], pending['key']) not in self.announced:
            return pending['kind'], pending['key']
        return status, None

    def remember(self, issue, observations, decision, **snapshot):
        issue_id = issue['issue_id'] if issue else 'HS-' + uuid4().hex[:12]
        previous = issue['observations'] if issue else {}
        snapshot['decision'] = decision
        with self.db:
            self.db.execute('''INSERT INTO issues(id, snapshot) VALUES(?, ?)
                               ON CONFLICT(id) DO UPDATE SET snapshot = excluded.snapshot''',
                            (issue_id, json.dumps(snapshot, ensure_ascii=False)))
            self.db.executemany('INSERT OR IGNORE INTO evidence VALUES (?, ?, ?, ?, ?)',
                                ((issue_id, decision, e['occurrence'], e['ref'], e['ts']) for e in observations))
        for e in observations:
            previous.setdefault(decision, {}).setdefault(e['occurrence'], {'ref': e['ref'], 'ts': e['ts']})
        self.issues[issue_id] = dict(snapshot, issue_id=issue_id, observations=previous)
        return self.issues[issue_id]

    def mark_announced(self, alerts):
        keys = {tuple(alert) for alert in alerts}
        with self.db:
            self.db.executemany('INSERT OR IGNORE INTO announcements VALUES (?, ?)', keys)
        self.announced.update(keys)

    def decide(self, issue_id, by, reason, now):
        issue = self.issues.get(issue_id)
        if not issue or issue['status'] not in ('open', 'wont_fix'):
            raise ValueError('只能对已证实且未修的问题记录「不修」')
        snapshot = {k: v for k, v in issue.items() if k not in ('issue_id', 'observations', 'decision')}
        snapshot.update(status='wont_fix', reason=reason, human={'by': by, 'at': now}, alert=None)
        return self.remember(issue, [], issue['decision'], **snapshot)

    def record_fix(self, issue_id, by, reason, ref, effective_ts, now):
        issue = self.issues.get(issue_id)
        if not issue or issue['status'] not in ('open', 'fixed', 'wont_fix'):
            raise ValueError('只能对已证实的问题记录修复')
        observations = list(issue['observations'].get(issue['decision'], {}).items())
        last_confirmed = max((e['ts'] for _, e in observations), default=0)
        last_confirmed = max(last_confirmed, issue.get('last_confirmed', 0))
        if not observations or last_confirmed >= effective_ts:
            raise ValueError('修复生效时间必须晚于已证实的最近一次发生')
        snapshot = {k: v for k, v in issue.items() if k not in ('issue_id', 'observations', 'decision')}
        fix = {'ref': ref, 'effective_ts': effective_ts, 'anchor': digest([ref, effective_ts])}
        decision = digest(['fixed', issue['revision'], fix['anchor']])
        snapshot.update(status='fixed', reason=reason, human={'by': by, 'at': now}, alert=None, fix=fix)
        return self.remember(issue, [dict(e, occurrence=k) for k, e in observations], decision, **snapshot)
