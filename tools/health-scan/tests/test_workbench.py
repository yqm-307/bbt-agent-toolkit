import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
import sys

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))

import workbench  # noqa: E402


class WorkbenchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='health-scan-workbench-')
        self.db = Path(self.tmp) / 'workbench.sqlite'
        self.run_dir = Path(self.tmp) / 'run'
        self.run_dir.mkdir()
        (self.run_dir / 'meta.json').write_text(json.dumps({
            'window_start': '2026-11-24',
            'window_end': '2026-11-30',
            'prompt_versions': {'map': 'map.v6'},
        }), encoding='utf-8')
        events = [
            {'ref': 'ev-repeat', 'source': 'git', 'session': 'repo-a',
             'date': '2026-11-28', 'sha': 'abc123'},
            {'ref': 'ev-review', 'source': 'review', 'session': 'review-1',
             'date': '2026-11-29', 'path': 'review.json'},
        ]
        (self.run_dir / 'events.jsonl').write_text(
            '\n'.join(json.dumps(row, ensure_ascii=False) for row in events) + '\n',
            encoding='utf-8')
        verified = [
            {
                'key': 'cluster-repeat', 'status': 'ok', 'disposition': 'new',
                'issue_id': 'HS-repeat',
                'map': {
                    'category': 'repeat_work', 'title': '统一检查入口',
                    'summary': '重复执行相同检查', 'background': '多个仓库重复执行。',
                    'impact': '落到共享脚本。', 'benefit': '减少重复劳动。',
                    'side_effects': '需要兼容现有入口。',
                    'next_step': '比较现有脚本。', 'done_when': '共享入口通过测试。',
                    'target': 'bbtools-pub', 'confidence': 'high',
                    'event_refs': ['ev-repeat'], 'action': '抽取共享入口',
                },
                'out': {'verdict': 'confirmed', 'independent_refs': ['ev-repeat']},
            },
            {
                'key': 'cluster-review', 'status': 'ok', 'disposition': 'new',
                'issue_id': 'HS-review',
                'map': {
                    'category': 'ai_review', 'title': '补边界测试',
                    'summary': '评审反复发现边界问题', 'background': '评审重复指出。',
                    'impact': '落到测试模块。', 'benefit': '减少回归。',
                    'side_effects': '增加测试维护。',
                    'next_step': '定位测试模块。', 'done_when': '测试通过。',
                    'target': 'bbtools-coroutine', 'confidence': 'high',
                    'event_refs': ['ev-review'], 'action': '补测试',
                },
                'out': {'verdict': 'confirmed', 'independent_refs': ['ev-review']},
            },
        ]
        (self.run_dir / 'verified.jsonl').write_text(
            '\n'.join(json.dumps(row, ensure_ascii=False) for row in verified) + '\n',
            encoding='utf-8')

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_import_assigns_modes_and_preserves_state(self):
        with workbench.open_workbench(self.db) as db:
            first = workbench.import_run(db, self.run_dir)
            self.assertEqual(first['issues'], 2)
            rows = workbench.list_issues(db)
            modes = {row['category']: row['handling_mode'] for row in rows}
            self.assertEqual(modes, {
                'repeat_work': 'auto_candidate',
                'ai_review': 'co_review',
            })
            for state in ('triaged', 'plan_ready', 'awaiting_authorization', 'approved'):
                workbench.update_field(db, 'HS-repeat', 'decision_state', state)
            for state in ('planned', 'in_progress', 'pr_open'):
                workbench.update_field(db, 'HS-repeat', 'delivery_state', state)
            workbench.add_comment(db, 'HS-repeat', '已确认可以自动推进。')
            second = workbench.import_run(db, self.run_dir)
            self.assertEqual(second['issues'], 2)
            issue = workbench.get_issue(db, 'HS-repeat')
            self.assertEqual(issue['decision_state'], 'approved')
            self.assertEqual(issue['delivery_state'], 'pr_open')
            self.assertEqual(len(issue['comments']), 1)
            self.assertEqual(len(issue['evidence']), 1)

    def test_update_and_comment_record_events(self):
        with workbench.open_workbench(self.db) as db:
            workbench.import_run(db, self.run_dir)
            workbench.update_field(db, 'HS-review', 'handling_mode', 'reframe')
            workbench.add_comment(db, 'HS-review', '先讨论测试边界。', hermes_session_id='local-session')
            events = db.execute(
                'SELECT event_type, to_value FROM issue_events WHERE issue_id=? ORDER BY id',
                ('HS-review',)).fetchall()
            self.assertEqual([row['event_type'] for row in events],
                             ['handling_mode_changed', 'comment_added'])
            self.assertEqual(events[0]['to_value'], 'reframe')

    def test_invalid_updates_fail_without_mutation(self):
        with workbench.open_workbench(self.db) as db:
            workbench.import_run(db, self.run_dir)
            with self.assertRaises(ValueError):
                workbench.update_field(db, 'HS-repeat', 'delivery_state', 'merged')
            self.assertEqual(workbench.get_issue(db, 'HS-repeat')['delivery_state'], 'not_started')

    def test_cli_multi_update_rolls_back_on_invalid_field(self):
        with workbench.open_workbench(self.db) as db:
            workbench.import_run(db, self.run_dir)
        with self.assertRaises(SystemExit):
            workbench.main([
                '--db', str(self.db), 'update', 'HS-repeat',
                '--decision-state', 'triaged', '--delivery-state', 'merged',
            ])
        with workbench.open_workbench(self.db) as db:
            issue = workbench.get_issue(db, 'HS-repeat')
            self.assertEqual(issue['decision_state'], 'new')
            self.assertEqual(issue['delivery_state'], 'not_started')
            self.assertEqual(issue['comments'], [])
            self.assertEqual(db.execute(
                'SELECT COUNT(*) FROM issue_events WHERE issue_id=?', ('HS-repeat',)).fetchone()[0], 0)

    def test_rejected_candidate_is_not_auto_candidate(self):
        rows = [json.loads(line) for line in (self.run_dir / 'verified.jsonl').read_text().splitlines()]
        rows[0]['out']['verdict'] = 'rejected'
        (self.run_dir / 'verified.jsonl').write_text(
            '\n'.join(json.dumps(row, ensure_ascii=False) for row in rows) + '\n',
            encoding='utf-8')
        with workbench.open_workbench(self.db) as db:
            workbench.import_run(db, self.run_dir)
            issue = workbench.get_issue(db, 'HS-repeat')
            self.assertEqual(issue['scan_verdict'], 'rejected')
            self.assertEqual(issue['handling_mode'], 'reframe')
            self.assertEqual(workbench.list_issues(db, mode='auto_candidate'), [])

    def test_database_permissions_are_private(self):
        with workbench.open_workbench(self.db):
            pass
        self.assertEqual(os.stat(self.db).st_mode & 0o777, 0o600)


if __name__ == '__main__':
    unittest.main()
