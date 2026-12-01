#!/usr/bin/env python3
"""health-scan 改造契约的离线测试：数据源采集、模式聚类、trace 复盘、证据门限、行动卡报告。

隔离约定与 test_health_scan.py 相同：真实模型、网络、git 远端、profile 数据一律不进测试；
state.db 用临时 SQLite，git 仓用临时本地仓，模型调用用替身执行真实 check。
hs 在 import 时读环境变量，运行期读 STATE_DB / BBT_HEALTH_SCAN_CONFIG 等，逐测试打补丁。
"""
import argparse
import contextlib
import datetime as dt
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import jsonschema

_TMP_ROOT = tempfile.mkdtemp(prefix='hs-actions-test-')
os.environ.setdefault('BBT_HEALTH_SCAN_PROFILE', os.path.join(_TMP_ROOT, 'profile'))
os.makedirs(os.environ['BBT_HEALTH_SCAN_PROFILE'], exist_ok=True)
os.environ['BBT_HEALTH_SCAN_DB'] = os.path.join(_TMP_ROOT, 'ledger-default.db')
for _name in ('BBT_HEALTH_SCAN_GATEWAY', 'BBT_HEALTH_SCAN_MODELS', 'BBT_HEALTH_SCAN_CODE_ROOTS',
              'BBT_HEALTH_SCAN_FIX_REPOS', 'BBT_HEALTH_SCAN_RULES_FILE',
              'BBT_HEALTH_SCAN_CONFIG', 'BBT_HEALTH_SCAN_TRACE_CACHE'):
    os.environ.pop(_name, None)

SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'scripts')
sys.path.insert(0, SCRIPTS)

import hs  # noqa: E402
from issue_ledger import open_ledger  # noqa: E402

UNTIL = dt.date(2026, 11, 26)
END = dt.datetime.combine(UNTIL + dt.timedelta(days=1), dt.time()).timestamp()  # 2026-11-27 00:00 本地
SINCE = END - 7 * 86400  # collect --days 7 的起点
BASE = SINCE + 3600  # 窗口内安全时刻

DB_SCHEMA = '''
create table sessions (id text primary key, title text, source text,
    parent_session_id text, started_at real, last_activity_at real);
create table messages (id integer primary key, session_id text, role text,
    content text, timestamp real, tool_calls text);
'''


def tearDownModule():
    shutil.rmtree(_TMP_ROOT, ignore_errors=True)


def quiet(fn, *args, **kwargs):
    """运行子命令并吞掉回执 stdout，返回捕获文本。"""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        fn(*args, **kwargs)
    return buf.getvalue()


def write_state_db(path, sessions):
    """sessions: [(sid, title, source, parent, started, msgs)]，msgs 为 (id, role, content, ts, tool_calls)。"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.exists(path):
        os.unlink(path)
    con = sqlite3.connect(path)
    con.executescript(DB_SCHEMA)
    for sid, title, source, parent, started, msgs in sessions:
        con.execute('insert into sessions values (?,?,?,?,?,?)', (sid, title, source, parent, started, started))
        for mid, role, content, ts, tc in msgs:
            con.execute('insert into messages values (?,?,?,?,?,?)', (mid, sid, role, content, ts, tc))
    con.commit()
    con.close()


def user_msg(mid, content, ts):
    return (mid, 'user', content, ts, None)


def assistant_msg(mid, content, ts):
    return (mid, 'assistant', content, ts, None)


def terminal_call(mid, command, ts):
    calls = json.dumps([{'function': {'name': 'terminal', 'arguments': json.dumps({'command': command})}}])
    return (mid, 'assistant', '', ts, calls)


def source_batch_events(batch):
    return batch.events


def git(repo, *args, env=None):
    full_env = dict(os.environ)
    if env:
        full_env.update(env)
    r = subprocess.run(['git', '-C', repo] + list(args), capture_output=True, text=True, env=full_env)
    if r.returncode != 0:
        raise RuntimeError(f'git {args[0]}: {r.stderr[:200]}')
    return r.stdout


def init_repo(path, email='me@example.com'):
    os.makedirs(path, exist_ok=True)
    subprocess.run(['git', 'init', '-q', path], capture_output=True, check=True)
    git(path, 'config', 'user.email', email)
    git(path, 'config', 'user.name', 'me')
    git(path, 'config', 'commit.gpgsign', 'false')
    return path


def commit_at(repo, files, msg, ts, author_email=None):
    for rel, content in files.items():
        p = os.path.join(repo, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, 'w', encoding='utf-8') as f:
            f.write(content)
    git(repo, 'add', '-A')
    env = {'GIT_AUTHOR_DATE': f'{int(ts)} +0800', 'GIT_COMMITTER_DATE': f'{int(ts)} +0800'}
    if author_email:
        env['GIT_AUTHOR_EMAIL'] = author_email
        env['GIT_COMMITTER_EMAIL'] = author_email
    git(repo, 'commit', '-q', '-m', msg, env=env)


def make_change(ref, sha, scope, subject, paths, ts):
    return {'ref': ref, 'source': 'git', 'kind': 'change', 'session': 'git:' + sha, 'scope': scope,
            'subject': subject, 'date': '2026-11-25', 'ts': ts, 'text': f'[{scope}] 提交', 'sha': sha,
            'repo': scope, 'paths': paths}


def make_event(ref, kind, session, text, ts=BASE, **extra):
    e = {'ref': ref, 'source': 'session', 'kind': kind, 'session': session, 'scope': '会话',
         'subject': None, 'date': '2026-11-25', 'ts': ts, 'text': text}
    e.update(extra)
    return e


def ns(**kw):
    base = dict(run_dir=None, top=10, threshold=0.3, budget=1_500_000, days=7, until=UNTIL,
                leader_session=None, n=3, seed=None)
    base.update(kw)
    return argparse.Namespace(**base)


class TestSessionClassification(unittest.TestCase):
    """契约 spec 三.1 + 十一.1：critique 保留、correction 记为事件、提问丢弃、其余为 request；
    自身会话排除、同一会话重复文本只计一次。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(dir=_TMP_ROOT)
        self.db = os.path.join(self.tmp, 'state.db')

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def read(self, sessions):
        write_state_db(self.db, sessions)
        batch = hs.SourceBatch('session')
        with sqlite3.connect(f'file:{self.db}?mode=ro', uri=True) as con:
            hs.read_session_events(batch, con, SINCE, END)
        return batch.events

    def test_user_message_kinds_and_dedup(self):
        msgs = [
            user_msg(1, '命名太随意，职责也混乱', BASE),          # KEY+CUE ≤500 字 → critique
            user_msg(2, '不对，应该先查长期记忆', BASE + 10),     # 命中 CORRECTION → correction（不丢弃）
            user_msg(3, '这个参数怎么配置？', BASE + 20),         # 提问 → 丢弃
            user_msg(4, '把报告发到群里同步一下', BASE + 30),     # request
            user_msg(5, '把报告发到群里同步一下', BASE + 40),     # 同会话重复文本 → 只计一次
            user_msg(6, '看看 health-scan 的修复进展', BASE + 50),  # 自身工具标记 → 丢弃
        ]
        other = [user_msg(7, '另一个会话的正常需求请实现', BASE)]
        events = self.read([('s1', '普通任务', 'local', None, BASE, msgs),
                            ('s2', '健康体检日报', 'local', None, BASE, other)])
        kinds = {}
        for e in events:
            kinds.setdefault(e['kind'], []).append(e)
        self.assertEqual(len(kinds.get('critique', [])), 1, '批评应出一条 critique')
        self.assertEqual(len(kinds.get('correction', [])), 1, '纠正应保留为 correction 事件')
        self.assertEqual(len(kinds.get('request', [])), 1, '重复文本只计一次，request 只有一条')
        self.assertEqual(kinds['critique'][0]['msg_id'], 1)
        self.assertEqual(kinds['correction'][0]['msg_id'], 2)
        self.assertEqual(kinds['correction'][0]['kind'], 'correction')
        self.assertFalse(any(e['session'] == 's2' for e in events), '标题含「健康体检」的自身会话必须排除')
        self.assertNotIn('question', kinds)
        self.assertEqual(len(events), 3)

    def test_command_events_need_three_sessions(self):
        def terminal_sessions(count):
            sessions = []
            for i in range(count):
                sid = f'c{i}'
                sessions.append((sid, f'任务{i}', 'local', None, BASE, [
                    user_msg(100 + i, f'帮我构建项目版本{i}', BASE),
                    terminal_call(200 + i, 'make release VERSION=1.2.3', BASE + 10),
                ]))
            return sessions
        events = self.read(terminal_sessions(2))
        self.assertFalse([e for e in events if e['kind'] == 'command'], '两个会话执行同一命令不应成 command 事件')
        events = self.read(terminal_sessions(3))
        cmds = [e for e in events if e['kind'] == 'command']
        self.assertEqual(len(cmds), 3, '同一命令出现在 3 个会话 → 每个会话各出一条 command')
        self.assertEqual({e['cmd_head'] for e in cmds}, {'make release VERSION=<N>.<N>.<N>'},
                         'command 事件按键保留归一化后的同一命令')


class TestCollectChanges(unittest.TestCase):
    """契约 spec 三.2：命中归类的本人提交出 change；[since,end) 窗口；同 sha 跨仓去重。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(dir=_TMP_ROOT)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def collect(self, repos, kinds=None):
        batch = hs.SourceBatch('git')
        hs.collect_changes(batch, kinds or {'ci': ['.github/workflows/*'], 'hooks': ['.githooks/*']},
                           repos, SINCE, END)
        return batch

    def test_matching_own_commits_emit_change(self):
        alpha = init_repo(os.path.join(self.tmp, 'alpha'))
        commit_at(alpha, {'.github/workflows/ci.yml': 'on: push\n', 'src/main.py': 'x = 1\n'}, 'add ci', BASE)
        commit_at(alpha, {'src/other.py': 'y = 2\n'}, 'unrelated work', BASE + 100)
        commit_at(alpha, {'.github/workflows/ci.yml': 'on: pull\n'}, 'other author ci', BASE + 200,
                  author_email='other@example.com')
        repos = {alpha: {'email': 'me@example.com', 'name': 'me'}}
        batch = self.collect(repos)
        changes = source_batch_events(batch)
        self.assertEqual(len(changes), 1, '只有命中归类且本人提交的 commit 出 change')
        c = changes[0]
        self.assertEqual(c['kind'], 'change')
        self.assertEqual(c['subject'], 'ci')
        self.assertEqual(c['session'], 'git:' + c['sha'])
        self.assertEqual(c['scope'], 'alpha')
        self.assertEqual(c['paths'], ['.github/workflows/ci.yml'], 'paths 只含命中归类的路径')
        self.assertIn('[alpha] add ci', c['text'])

    def test_window_bounds_and_cross_repo_dedup(self):
        alpha = init_repo(os.path.join(self.tmp, 'alpha'))
        files = {'.github/workflows/ci.yml': 'on: push\n'}
        commit_at(alpha, files, 'same ci in window', BASE)
        repos = {alpha: {'email': 'me@example.com', 'name': 'me'}}
        beta = os.path.join(self.tmp, 'beta')
        shutil.copytree(alpha, beta)  # 同一 sha 出现在两个仓
        repos[beta] = {'email': 'me@example.com', 'name': 'me'}
        batch = self.collect(repos)
        events = source_batch_events(batch)
        self.assertEqual(len(events), 1, '同一 sha 跨两个仓只计一次')
        # 窗口外提交不采
        commit_at(alpha, {'.github/workflows/before.yml': 'before\n'}, 'ci before window', SINCE - 200)
        commit_at(alpha, {'.github/workflows/after.yml': 'after\n'}, 'ci after window', END + 200)
        batch = self.collect({alpha: {'email': 'me@example.com', 'name': 'me'}})
        events2 = source_batch_events(batch)
        self.assertEqual(len(events2), 1, '[since,end) 之外的提交不得采集')
        self.assertIn('same ci in window', events2[0]['text'])
        self.assertNotIn('before window', events2[0]['text'])
        self.assertNotIn('after window', events2[0]['text'])


class TestCollectReviews(unittest.TestCase):
    """契约 spec 三.3：按 date_key 过滤 lookback、递归收集 text_keys 去重、坏文件计 failed 继续。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(dir=_TMP_ROOT)
        self.repo = os.path.join(self.tmp, 'alpha')
        os.makedirs(os.path.join(self.repo, '.config', 'review-tickets', 'w1'))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_ticket(self, name, data):
        p = os.path.join(self.repo, '.config', 'review-tickets', 'w1', name)
        if isinstance(data, str):
            with open(p, 'w', encoding='utf-8') as f:
                f.write(data)
        else:
            with open(p, 'w', encoding='utf-8') as f:
                json.dump(data, f, ensure_ascii=False)

    def cfg(self):
        return [{'name': 'review-ticket', 'glob': '.config/review-tickets/*/*.json',
                 'text_keys': ['summary'], 'id_key': 'commit', 'date_key': 'date', 'lookback_days': 30}]

    def test_reviews_filter_dedup_and_bad_json(self):
        self.write_ticket('a.json', {'commit': 'c1', 'date': '2026-11-25',
                                     'summary': '缺少请求超时',
                                     'details': {'summary': '缺少请求超时', 'nested': {'summary': '需要重试约束'}}})
        self.write_ticket('b.json', {'commit': 'c1', 'date': '2026-11-24', 'summary': '重复的同一评审'})
        self.write_ticket('c.json', '{broken json')
        self.write_ticket('d.json', {'commit': 'c2', 'date': '2026-10-01', 'summary': '超出回看的旧评审'})
        self.write_ticket('e.json', {'commit': 'c3', 'date': '2026-11-01', 'summary': '回看边界内的评审'})
        batch = hs.SourceBatch('review')
        hs.collect_reviews(batch, self.cfg(), {self.repo: {'email': 'me@example.com'}}, SINCE, END)
        events = source_batch_events(batch)
        self.assertEqual(batch.failed, 1, '坏 JSON 计 failed')
        self.assertEqual(len(events), 2, 'c1 去重 + c2 超出回看 + c3 保留 = 2 条')
        by_id = {e['session']: e for e in events}
        self.assertIn('review:c1', by_id)
        self.assertIn('review:c3', by_id)
        text = by_id['review:c1']['text']
        self.assertEqual(text.count('缺少请求超时'), 1, '递归收集的重复字符串要去重')
        self.assertIn('需要重试约束', text, '嵌套层级的 text_keys 字符串也要收集')
        self.assertEqual(by_id['review:c1']['scope'], 'alpha')
        self.assertEqual(by_id['review:c1']['date'], '2026-11-25')
        self.assertEqual(by_id['review:c1']['path'], '.config/review-tickets/w1/a.json')


class TestCollectGaps(unittest.TestCase):
    """契约 spec 三.4：recent_days 过滤上线时间、_ 开头目录跳过、引号提及视为已接入、ignore 两种形式。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(dir=_TMP_ROOT)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def build(self):
        pub = init_repo(os.path.join(self.tmp, 'pub'))
        old_ts = END - 40 * 86400  # 超出 recent_days=30
        commit_at(pub, {'tools/lint/rules/rule-old/meta.toml': 'old = 1\n'}, 'add rule-old', old_ts)
        commit_at(pub, {'tools/lint/rules/rule-a/meta.toml': 'a = 1\n',
                        'tools/lint/rules/rule-b/meta.toml': 'b = 1\n',
                        'tools/lint/rules/rule-c/meta.toml': 'c = 1\n',
                        'tools/lint/rules/_template/meta.toml': 't = 1\n'}, 'add recent rules', BASE)
        consumers = {}
        for name in ('consumer-x', 'consumer-y', 'consumer-z'):
            path = os.path.join(self.tmp, name)
            os.makedirs(path)
            consumers[name] = path
        os.makedirs(os.path.join(consumers['consumer-x'], '.config'))
        with open(os.path.join(consumers['consumer-x'], '.config', 'lint.toml'), 'w', encoding='utf-8') as f:
            f.write('rules = ["rule-a"]\n')
        cfg = {'name': 'bbt lint 规则', 'provider': pub, 'items': 'tools/lint/rules/*/meta.toml',
               'consumers': list(consumers.values()), 'adoption_files': ['.config/lint.toml'],
               'recent_days': 30, 'ignore': ['rule-b', 'consumer-z:rule-c']}
        return cfg

    def test_gaps_adoption_ignore_and_template_skip(self):
        cfg = self.build()
        batch = hs.SourceBatch('capability')
        hs.collect_gaps(batch, [cfg], {}, SINCE, END)
        events = source_batch_events(batch)
        pairs = sorted((e['scope'], e['subject']) for e in events)
        expected = sorted([('consumer-x', 'rule-c'), ('consumer-y', 'rule-a'), ('consumer-y', 'rule-c'),
                           ('consumer-z', 'rule-a')])
        self.assertEqual(pairs, expected,
                         'x 已引号接入 rule-a；rule-b 全 ignore；rule-c 仅 z ignore；rule-old 超窗；_template 跳过')
        self.assertFalse(any(e['subject'] == '_template' for e in events), '_ 开头目录的能力不上报')
        self.assertFalse(any('rule-old' == e['subject'] for e in events), '超出 recent_days 的上线不报')
        for e in events:
            self.assertEqual(e['kind'], 'gap')
            self.assertEqual(e['source'], 'capability')
            self.assertEqual(e['session'], f"gap:bbt lint 规则:{e['scope']}:{e['subject']}")
            self.assertIn('未接入', e['text'])


class TestCollectExternalWithoutConfig(unittest.TestCase):
    """契约 spec 一：未设置 BBT_HEALTH_SCAN_CONFIG 时 outputs/reviews/capabilities 不采（skipped），
    但 external 仍然尝试采集。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(dir=_TMP_ROOT)
        self.db = os.path.join(self.tmp, 'state.db')
        write_state_db(self.db, [])
        self.saved_db = hs.STATE_DB
        hs.STATE_DB = self.db
        os.environ.pop('BBT_HEALTH_SCAN_CONFIG', None)

    def tearDown(self):
        hs.STATE_DB = self.saved_db
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_external_attempted_without_config(self):
        published = '2026-11-25T10:00:00Z'
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            self.assertEqual(cmd[:2], ['gh', 'api'], 'collect 阶段外部源只应调 gh')
            body = json.dumps([{'tag_name': 'v9.9.9', 'prerelease': False, 'published_at': published,
                                'body': 'release notes', 'html_url': 'https://example.invalid/rel'}])
            return subprocess.CompletedProcess(cmd, 0, stdout=body, stderr='')

        d = os.path.join(self.tmp, 'run')
        with mock.patch.object(hs.subprocess, 'run', fake_run):
            out = quiet(hs.collect, ns(run_dir=d))
        receipt = json.loads(out.strip().splitlines()[-1])
        self.assertEqual(receipt['sources']['external'], 'ok', '无配置时 external 仍要尝试采集')
        self.assertEqual(receipt['sources']['git'], 'skipped')
        self.assertEqual(receipt['sources']['review'], 'skipped')
        self.assertEqual(receipt['sources']['capability'], 'skipped')
        self.assertTrue(any('releases' in ' '.join(c) for c in calls), '必须真的发起 gh releases 调用')
        events = hs.read_jsonl(os.path.join(d, 'events.jsonl'))
        releases = [e for e in events if e['kind'] == 'release']
        self.assertEqual(len(releases), len(hs.EXTERNAL_REPOS), '每个外部仓的窗口内 release 各出一条')
        self.assertTrue(all(e['source'] == 'external' for e in releases))


class TestCluster(unittest.TestCase):
    """契约 spec 四 + 十一.4：change 簇门限、critique/intervention 单条成簇、review ≥2 会话、
    pattern 静态表、--top 按 pattern 分别封顶。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(dir=_TMP_ROOT)
        self.d = os.path.join(self.tmp, 'run')
        os.makedirs(self.d)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_cluster(self, events, groups=None, top=10):
        hs.write_jsonl(os.path.join(self.d, 'events.jsonl'), events)
        iv = os.path.join(self.d, 'interventions.jsonl')
        if os.path.exists(iv):
            os.unlink(iv)

        def fake_group(mode, entries):
            return (groups or {}).get(mode, [])

        with mock.patch.object(hs, 'group', fake_group):
            quiet(hs.cluster, ns(run_dir=self.d, top=top))
        return hs.read_jsonl(os.path.join(self.d, 'clusters.jsonl'))

    def test_change_thresholds_singletons_and_patterns(self):
        events = [
            # ci：两个仓各一次 → 成簇（≥2 仓）
            make_change('ev-ci1', 'sha-ci-1', 'alpha', 'ci', ['.github/workflows/a.yml'], BASE),
            make_change('ev-ci2', 'sha-ci-2', 'beta', 'ci', ['.github/workflows/a.yml'], BASE + 1),
            # hooks：同一仓 3 个提交 → 成簇（≥3 提交）
            make_change('ev-h1', 'sha-h-1', 'gamma', 'hooks', ['.githooks/pre'], BASE),
            make_change('ev-h2', 'sha-h-2', 'gamma', 'hooks', ['.githooks/pre'], BASE + 1),
            make_change('ev-h3', 'sha-h-3', 'gamma', 'hooks', ['.githooks/post'], BASE + 2),
            # lint：单仓单次 → 丢弃
            make_change('ev-l1', 'sha-l-1', 'delta', 'lint', ['.clang-tidy'], BASE),
            make_event('ev-cr1', 'critique', 'sess1', '命名太随意', BASE),
            make_event('ev-iv1', 'intervention', 'sess2', '用户干预：方向错了', BASE),
        ]
        clusters = self.run_cluster(events)
        by_label = {c['label']: c for c in clusters}
        self.assertIn('改动归类：ci', by_label, '≥2 仓的同类改动必须成簇')
        self.assertIn('改动归类：hooks', by_label, '≥3 个提交的同类改动必须成簇')
        self.assertNotIn('改动归类：lint', by_label, '单仓单次改动不成簇')
        self.assertEqual(by_label['改动归类：ci']['pattern'], 'repeat_work')
        self.assertEqual(by_label['改动归类：ci']['kind'], 'change')
        # critique / intervention 单条成簇（group 替身返回空 → 自动单条成组）
        singles = {c['kind']: c for c in clusters if c['label'] is None}
        self.assertIn('critique', singles, 'critique 单条也要成簇')
        self.assertIn('intervention', singles, 'intervention 单条也要成簇')
        self.assertEqual(singles['critique']['pattern'], 'human_review')
        self.assertEqual(singles['intervention']['pattern'], 'info_gap')
        self.assertEqual(singles['critique']['n_sessions'], 1)
        for c in clusters:
            self.assertEqual(c['pattern'], hs.PATTERN_OF_KIND[c['kind']], '每个簇的 pattern 必须按静态表')

    def test_review_needs_two_sessions_and_top_per_pattern(self):
        events = [
            make_change('ev-ci1', 'sha-ci-1', 'alpha', 'ci', ['.github/workflows/a.yml'], BASE),
            make_change('ev-ci2', 'sha-ci-2', 'beta', 'ci', ['.github/workflows/a.yml'], BASE + 1),
            make_change('ev-hk1', 'sha-hk-1', 'alpha', 'hooks', ['.githooks/a'], BASE),
            make_change('ev-hk2', 'sha-hk-2', 'beta', 'hooks', ['.githooks/a'], BASE + 1),
            make_event('ev-r1', 'review', 'review:c1', '缺少请求超时', BASE, source='review'),
            make_event('ev-r2', 'review', 'review:c2', '也没有超时', BASE, source='review'),
            make_event('ev-r3', 'review', 'review:same', '同一提交意见一', BASE, source='review'),
            make_event('ev-r4', 'review', 'review:same', '同一提交意见二', BASE, source='review'),
        ]
        groups = {'reviews': [('缺超时', ['ev-r1', 'ev-r2']), ('同提交', ['ev-r3', 'ev-r4'])]}
        clusters = self.run_cluster(events, groups, top=1)
        review_clusters = [c for c in clusters if c['kind'] == 'review']
        self.assertEqual(len(review_clusters), 1, '同一 session 的 review 组不成簇')
        self.assertEqual(review_clusters[0]['label'], '缺超时')
        self.assertEqual(review_clusters[0]['pattern'], 'ai_review')
        # top=1 是每个 pattern 的上限：repeat_work 有两个簇（ci、hooks）只留 1 个
        rw = [c for c in clusters if c['pattern'] == 'repeat_work']
        self.assertEqual(len(rw), 1, '--top 按 pattern 分别封顶，repeat_work 只留 n_sessions 最大者')
        self.assertEqual(len(clusters), 2, 'repeat_work 1 + ai_review 1')


class TestActionRegressions(unittest.TestCase):
    """刚修复的 build_cluster、merge_items、verify_candidates 回归路径。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(dir=_TMP_ROOT)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_build_cluster_filters_backup_events(self):
        backup = make_change('ev-backup', 'sha-backup', 'alpha', 'ci', ['ci.yml'], BASE)
        backup['text'] = '[alpha] backup: ci.yml'
        other_backup = make_change('ev-backup-2', 'sha-backup-2', 'beta', 'ci', ['ci.yml'], BASE + 1)
        other_backup['text'] = '[beta] backup: ci.yml'
        self.assertIsNone(hs.build_cluster([backup, other_backup]),
                          '全为 backup 的 change 不应生成空簇')

        live = make_change('ev-live', 'sha-live', 'gamma', 'ci', ['ci.yml'], BASE + 2)
        cluster = hs.build_cluster([backup, live], label='改动归类：ci')
        self.assertEqual(set(cluster['all_event_refs']), {'ev-backup', 'ev-live'})
        self.assertEqual(cluster['backup_refs'], ['ev-backup'])
        self.assertEqual([event['ref'] for event in cluster['events']], ['ev-live'])

    def test_merge_items_requires_same_category_and_kind(self):
        def item(key, category, kind, refs):
            return {'key': key, 'status': 'ok', 'model': 'fake', 'kind': kind,
                    'out': {'category': category, 'title': f'{key} title', 'summary': f'{key} summary',
                            'event_refs': refs}}

        rows = [
            item('rw-a', 'repeat_work', 'change', ['ev-rw-a']),
            item('rw-b', 'repeat_work', 'change', ['ev-rw-b']),
            item('hr-a', 'human_review', 'critique', ['ev-hr-a']),
            item('hr-b', 'human_review', 'critique', ['ev-hr-b']),
            item('ai-a', 'ai_review', 'review', ['ev-ai-a']),
            item('ai-b', 'ai_review', 'review', ['ev-ai-b']),
            item('mixed-rw', 'repeat_work', 'request', ['ev-mixed-rw']),
            item('mixed-ai', 'ai_review', 'request', ['ev-mixed-ai']),
            item('kind-ai-a', 'ai_review', 'critique', ['ev-kind-ai-a']),
            item('kind-ai-b', 'ai_review', 'intervention', ['ev-kind-ai-b']),
        ]
        idx = {ref: {'session': f'session:{ref}'}
               for row in rows for ref in row['out']['event_refs']}
        groups = [
            ('重复改动', ['rw-a', 'rw-b']),
            ('重复人工评审', ['hr-a', 'hr-b']),
            ('重复 AI 评审', ['ai-a', 'ai-b']),
            ('混合类别', ['mixed-rw', 'mixed-ai']),
            ('混合 kind', ['kind-ai-a', 'kind-ai-b']),
        ]

        def fake_group(mode, entries):
            self.assertEqual(mode, 'items')
            return groups

        with mock.patch.object(hs, 'group', fake_group):
            merged, count, failed = hs.merge_items(rows, idx)

        self.assertFalse(failed)
        self.assertEqual(count, 6)
        merged_by_category = {row['out']['category']: row for row in merged if row.get('merged_from')}
        for category, label, ids, refs in (
                ('repeat_work', '重复改动', ['rw-a', 'rw-b'], ['ev-rw-a', 'ev-rw-b']),
                ('human_review', '重复人工评审', ['hr-a', 'hr-b'], ['ev-hr-a', 'ev-hr-b']),
                ('ai_review', '重复 AI 评审', ['ai-a', 'ai-b'], ['ev-ai-a', 'ev-ai-b'])):
            row = merged_by_category[category]
            self.assertEqual(row['out']['title'], label)
            self.assertEqual(row['merged_from'], ids)
            self.assertEqual(set(row['out']['event_refs']), set(refs))

        untouched = {row['key'] for row in merged if row['key'] in {
            'mixed-rw', 'mixed-ai', 'kind-ai-a', 'kind-ai-b'}}
        self.assertEqual(untouched, {'mixed-rw', 'mixed-ai', 'kind-ai-a', 'kind-ai-b'})
        self.assertFalse(any(row.get('merged_from') for row in merged if row['key'] in untouched))

    def test_merge_items_requires_matching_ai_review_theme(self):
        def item(key, theme):
            out = {'category': 'ai_review', 'title': f'{key} title', 'summary': f'{key} summary',
                   'event_refs': [f'ev-{key}']}
            if theme is not None:
                out['theme'] = theme
            return {'key': key, 'status': 'ok', 'model': 'fake', 'kind': 'review', 'out': out}

        rows = [
            item('mixed-themed', 'theme-a'),
            item('mixed-without-theme', None),
            item('same-theme-a', 'theme-same'),
            item('same-theme-b', 'theme-same'),
            item('different-theme-a', 'theme-a'),
            item('different-theme-b', 'theme-b'),
        ]
        idx = {ref: {'session': f'session:{ref}'}
               for row in rows for ref in row['out']['event_refs']}
        groups = [
            ('混合主题', ['mixed-themed', 'mixed-without-theme']),
            ('相同主题', ['same-theme-a', 'same-theme-b']),
            ('不同主题', ['different-theme-a', 'different-theme-b']),
        ]

        def fake_group(mode, entries):
            self.assertEqual(mode, 'items')
            return groups

        with mock.patch.object(hs, 'group', fake_group):
            merged, count, failed = hs.merge_items(rows, idx)

        self.assertFalse(failed)
        self.assertEqual(count, 2)
        by_key = {row['key']: row for row in merged}
        for key in ('mixed-themed', 'mixed-without-theme', 'different-theme-a', 'different-theme-b'):
            self.assertIn(key, by_key)
            self.assertNotIn('merged_from', by_key[key])

        same_theme = [row for row in merged if row.get('merged_from')]
        self.assertEqual(len(same_theme), 1)
        self.assertEqual(same_theme[0]['merged_from'], ['same-theme-a', 'same-theme-b'])
        self.assertEqual(same_theme[0]['out']['theme'], 'theme-same')

    def test_rank_keeps_legacy_categories_and_filters_insufficient(self):
        d = os.path.join(self.tmp, 'rank-legacy')
        os.makedirs(d)
        events, rows = [], []
        for category in ('automation', 'pitfall', 'insufficient'):
            refs = [f'ev-{category}-a', f'ev-{category}-b']
            for i, ref in enumerate(refs):
                events.append(make_event(ref, 'request', f'{category}-session-{i}',
                                         f'{category} evidence {i}', BASE + i))
            rows.append({'key': f'item-{category}', 'status': 'ok', 'model': 'fake', 'kind': 'request',
                         'out': {'category': category, 'title': f'{category} title',
                                 'summary': f'{category} summary', 'action': '记录证据',
                                 'target': 'runbook', 'event_refs': refs, 'layer': 'script'}})
        hs.write_jsonl(os.path.join(d, 'events.jsonl'), events)
        hs.write_jsonl(os.path.join(d, 'items.jsonl'), rows)

        with mock.patch.object(hs, 'group', side_effect=AssertionError('legacy rank must not group')):
            quiet(hs.rank, ns(run_dir=d))

        ranked = hs.read_jsonl(os.path.join(d, 'ranked.jsonl'))
        low = hs.read_jsonl(os.path.join(d, 'low.jsonl'))
        self.assertEqual({row['category'] for row in ranked}, {'automation', 'pitfall'})
        self.assertEqual({row['category'] for row in low}, {'insufficient'})
        self.assertEqual({row['independent_events'] for row in ranked}, {2})

    def test_verify_candidates_theme_ai_review_bypasses_quota(self):
        class FakeLedger:
            issues = {}

            def find_history(self, candidate, events):
                return []

        d = os.path.join(self.tmp, 'run')
        os.makedirs(d)
        hs.write_jsonl(os.path.join(d, 'low.jsonl'), [])
        ranked, idx = [], {}
        for prefix, themed in (('theme', True), ('ordinary', False)):
            for i in range(4):
                ref = f'ev-{prefix}-{i}'
                ranked.append({'cluster_id': f'c-{prefix}-{i}', 'category': 'ai_review',
                               'title': f'{prefix} title {i}', 'summary': 'summary', 'layer': 'script',
                               'event_refs': [ref], **({'theme': f'theme-{i}'} if themed else {})})
                idx[ref] = {'ref': ref, 'session': f'session-{prefix}-{i}', 'ts': BASE + i}

        captured = []

        def fake_verify_batch(ledger, batch, *args):
            captured.extend(batch)
            return [], 0, 0

        with mock.patch.object(hs, 'get_rule_context', return_value=('rev-test', {})), \
                mock.patch.object(hs, 'later_changes', return_value=[]), \
                mock.patch.object(hs, 'verify_batch', side_effect=fake_verify_batch):
            rows, skipped = hs.verify_candidates(ns(run_dir=d, top=20), d, FakeLedger(), idx, ranked)

        selected = [item[1] for item in captured]
        themes = {row['cluster_id'] for row in selected if row.get('theme')}
        ordinary = [row for row in selected if not row.get('theme')]
        self.assertEqual(rows, [])
        self.assertEqual(themes, {f'c-theme-{i}' for i in range(4)},
                         '带主题的 ai_review 都应进入 limited')
        self.assertEqual(len(ordinary), hs.VERIFY_PER_PATTERN,
                         '普通 ai_review 仍受每模式核实名额限制')
        self.assertEqual(skipped, 4 - hs.VERIFY_PER_PATTERN)

    def test_verify_batch_reuses_unique_history_for_direct_candidates(self):
        """带 theme 的 ai_review 与无 model 的 info_gap 都复用唯一历史问题。"""
        db = os.path.join(self.tmp, 'ledger.db')
        revision = 'rev-test'
        now = BASE + 100
        candidates = {
            'c-ai-history': {
                'cluster_id': 'c-ai-history', 'category': 'ai_review',
                'title': '唤醒窗口评审', 'summary': '缺少唤醒窗口约束', 'layer': 'script',
                'event_refs': ['ev-ai-old', 'ev-ai-new'], 'theme': 'wake_window',
                'action': '补充唤醒窗口校验', 'reason': '历史问题仍可复现',
            },
            'c-gap-history': {
                'cluster_id': 'c-gap-history', 'category': 'info_gap',
                'title': '配置落点缺失', 'summary': '缺少统一配置落点', 'layer': 'script',
                'event_refs': ['ev-gap'], 'model': None,
                'action': '补充统一配置落点', 'reason': '历史缺口仍存在',
            },
        }
        idx = {
            'ev-ai-old': make_event('ev-ai-old', 'review', 'ai-history', '唤醒窗口评审再次出现', BASE),
            'ev-ai-new': make_event('ev-ai-new', 'review', 'ai-new', '另一会话也指出唤醒窗口问题', BASE + 1),
            'ev-gap': make_event('ev-gap', 'intervention', 'gap-history', '配置落点缺失', BASE + 2),
        }

        def observations(refs):
            return {ref: {'ref': ref, 'occurrence': hs.digest(idx[ref]['session']),
                          'ts_start': idx[ref]['ts'], 'ts': idx[ref]['ts']}
                    for ref in refs}

        with mock.patch.dict(os.environ, {'BBT_HEALTH_SCAN_DB': db}):
            with open_ledger() as ledger:
                issue_ids = {}
                for key, session, timestamp in (
                        ('c-ai-history', 'ai-history', BASE - 10),
                        ('c-gap-history', 'gap-history', BASE - 20)):
                    candidate = candidates[key]
                    seed = []
                    for offset, ref in enumerate(candidate['event_refs']):
                        event = idx[ref]
                        seed.append({'ref': ref, 'occurrence': hs.digest(event['session']),
                                     'ts': timestamp + offset})
                    issue = ledger.remember(
                        None, seed, hs.digest(['open', revision, None]),
                        category=candidate['category'], title='历史问题',
                        scope='历史范围', cause='历史原因', reason='历史依据', revision=revision,
                        status='open', aliases=[candidate['title'] + ' ' + candidate['summary']],
                        fix=None, human=None, alert=None, last_confirmed=timestamp, reuse_key=None)
                    issue_ids[key] = issue['issue_id']

                batch = [
                    (2, candidates['c-ai-history'], observations(candidates['c-ai-history']['event_refs'])),
                    (2, candidates['c-gap-history'], observations(candidates['c-gap-history']['event_refs'])),
                ]
                executor = mock.Mock()
                rows, used, skipped = hs.verify_batch(
                    ledger, batch, idx, [], now, revision, {}, {}, {}, executor, 10, 1_500_000)

                self.assertEqual((used, skipped), (0, 0), 'direct 候选不应提交模型任务或被跳过')
                by_key = {row['key']: row for row in rows}
                for key in candidates:
                    row = by_key[key]
                    self.assertNotEqual(row['disposition'], 'review')
                    self.assertEqual(row['issue_id'], issue_ids[key])
                    self.assertEqual(row['out']['identity'], 'same')
                executor.submit.assert_not_called()

            with open_ledger() as ledger:
                self.assertEqual(set(ledger.issues), set(issue_ids.values()))
                ai_issue = ledger.issues[issue_ids['c-ai-history']]
                gap_issue = ledger.issues[issue_ids['c-gap-history']]
                ai_occurrences = {occurrence for decision in ai_issue['observations'].values()
                                  for occurrence in decision}
                gap_occurrences = {occurrence for decision in gap_issue['observations'].values()
                                   for occurrence in decision}
                self.assertIn(hs.digest('ai-history'), ai_occurrences)
                self.assertIn(hs.digest('ai-new'), ai_occurrences)
                self.assertIn(hs.digest('gap-history'), gap_occurrences)
                self.assertEqual(ai_issue['last_confirmed'], BASE + 1)
                self.assertEqual(gap_issue['last_confirmed'], BASE + 2)

    def test_direct_history_rejects_weak_same_category_match(self):
        """同类 info_gap 的弱文字相似不能让 direct 分支复用错误台账问题。"""
        db = os.path.join(self.tmp, 'weak-history.db')
        candidate = {
            'category': 'info_gap',
            'title': '要求preview与qwen4-max使用相同reasoning',
            'summary': 'qwen4-max-preview与qwen4-max按同一能力处理，reasoning档位保持一致。',
        }
        event = {'ev-new': {'ref': 'ev-new', 'occurrence': hs.digest('old-session'),
                            'ts': BASE, 'ts_start': BASE}}
        with mock.patch.dict(os.environ, {'BBT_HEALTH_SCAN_DB': db}):
            with open_ledger() as ledger:
                ledger.remember(
                    None,
                    [{'ref': 'ev-old', 'occurrence': hs.digest('old-session'), 'ts': BASE - 1}],
                    hs.digest(['open', 'rev-test', None]),
                    category='info_gap', title='要求清理所有相关描述和 listen',
                    scope='要求清理所有相关描述和 listen', cause='删除冗余声明时要同步清理所有相关描述和 listen 字段。',
                    reason='历史依据', revision='rev-test', status='open',
                    aliases=['要求清理所有相关描述和 listen 删除冗余声明时要同步清理所有相关描述和 listen 字段。'],
                    fix=None, human=None, alert=None, last_confirmed=BASE - 1, reuse_key=None)
                self.assertEqual(ledger.find_history(candidate, event, exact_refs=True), [],
                                 'direct 分支只允许精确证据引用复用历史，不能按同会话身份推断')

    def test_model_history_keeps_cross_session_fuzzy_recall(self):
        """普通模型候选仍可跨会话按高相似度召回历史，direct 路径另行收紧。"""
        db = os.path.join(self.tmp, 'model-history.db')
        candidate = {
            'category': 'ai_review',
            'title': '唤醒窗口评审',
            'summary': '缺少唤醒窗口约束',
        }
        event = {'ev-new': {'ref': 'ev-new', 'occurrence': hs.digest('new-session'),
                            'ts': BASE, 'ts_start': BASE}}
        with mock.patch.dict(os.environ, {'BBT_HEALTH_SCAN_DB': db}):
            with open_ledger() as ledger:
                issue = ledger.remember(
                    None,
                    [{'ref': 'ev-old', 'occurrence': hs.digest('old-session'), 'ts': BASE - 1}],
                    hs.digest(['open', 'rev-test', None]),
                    category='ai_review', title='历史问题', scope='历史范围', cause='历史原因',
                    reason='历史依据', revision='rev-test', status='open',
                    aliases=[candidate['title'] + ' ' + candidate['summary']],
                    fix=None, human=None, alert=None, last_confirmed=BASE - 1, reuse_key=None)
                self.assertEqual(ledger.find_history(candidate, event), [issue])
                self.assertEqual(ledger.find_history(candidate, event, exact_refs=True), [])


def make_trace_output(payload, msg_id):
    return {'prompt_version': 'trace.v1', 'session_id': payload['session_id'], 'task': '改造流水线',
            'outcome': 'done',
            'interventions': [{'msg_id': msg_id, 'what': '否定了实现方向', 'missing_info': '改配置前先查长期记忆',
                               'land_as': 'rule', 'landing': '项目 AGENTS.md', 'generalizable': True}]}


class TestTrace(unittest.TestCase):
    """契约 spec 十一.2：会话选择（清洗后 ≥3 条用户消息、排除自身）、骨架去重、
    缓存命中零模型调用、非法 msg_id 拒绝、interventions.jsonl 事件形状。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(dir=_TMP_ROOT)
        self.db = os.path.join(self.tmp, 'state.db')
        self.saved_db = hs.STATE_DB
        hs.STATE_DB = self.db
        os.environ['BBT_HEALTH_SCAN_TRACE_CACHE'] = os.path.join(self.tmp, 'trace-cache.jsonl')
        os.environ.pop('BBT_HEALTH_SCAN_CONFIG', None)

    def tearDown(self):
        hs.STATE_DB = self.saved_db
        os.environ.pop('BBT_HEALTH_SCAN_TRACE_CACHE', None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_db(self):
        rich = [
            user_msg(10, '帮我改造体检流水线', BASE),
            assistant_msg(11, '好的，先看现状', BASE + 1),
            user_msg(12, '不对，方向错了', BASE + 2),
            assistant_msg(13, '明白，调整', BASE + 3),
            user_msg(14, '把报告发出来给我看下', BASE + 4),
            user_msg(15, '把报告发出来给我看下', BASE + 5),  # 重复文本 → 骨架只留第一条
        ]
        thin = [user_msg(20, '需求一请实现', BASE), user_msg(21, '需求二也请实现', BASE + 1)]
        own = [user_msg(30, '运行健康扫描任务', BASE), user_msg(31, '继续执行任务', BASE + 1),
               user_msg(32, '还要继续执行', BASE + 2)]
        write_state_db(self.db, [
            ('ts1', '复盘任务', 'local', None, BASE, rich),
            ('ts2', '消息太少', 'local', None, BASE, thin),
            ('ts3', 'health-scan 自动运行', 'local', None, BASE, own),
        ])

    def write_meta(self, d):
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, 'meta.json'), 'w', encoding='utf-8') as f:
            json.dump({'window_start_ts': SINCE, 'window_end_ts': END, 'window_start': '2026-11-20',
                       'window_end': '2026-11-26', 'sessions': 1, 'by_source': {}}, f)

    def fake_chain(self, calls, msg_id_picker=None, broken=False):
        def fake(prompt_name, payload, check):
            calls.append(payload)
            ids = [e['msg_id'] for e in payload['skeleton']]
            mid = 99999 if broken else (msg_id_picker(payload) if msg_id_picker else ids[0])
            out = make_trace_output(payload, mid)
            try:
                check(out)
            except (ValueError, jsonschema.ValidationError) as err:
                return None, None, [f'fake-model: {err}']
            return out, 'fake-model', []
        return fake

    def test_session_selection_dedupe_and_intervention_events(self):
        self.write_db()
        d = os.path.join(self.tmp, 'run1')
        self.write_meta(d)
        calls = []
        picker = lambda payload: [e['msg_id'] for e in payload['skeleton'] if e['hint'] == 'correction'][0]
        with mock.patch.object(hs, 'call_chain', self.fake_chain(calls, picker)):
            quiet(hs.trace, ns(run_dir=d))
        self.assertEqual(len(calls), 1, '只有 ts1 满足 ≥3 条清洗后用户消息；ts2 太少、ts3 自身')
        payload = calls[0]
        self.assertEqual(payload['session_id'], 'ts1')
        users = [e['user'] for e in payload['skeleton']]
        self.assertEqual(len(users), 3, '重复文本在骨架里只出现一次')
        self.assertEqual(len(set(users)), 3)
        hints = {e['msg_id']: e['hint'] for e in payload['skeleton']}
        self.assertEqual(hints.get(12), 'correction', '纠正消息要标 hint')
        rows = hs.read_jsonl(os.path.join(d, 'interventions.jsonl'))
        self.assertEqual(len(rows), 1)
        iv = rows[0]
        self.assertEqual(iv['kind'], 'intervention')
        self.assertEqual(iv['source'], 'session')
        self.assertEqual(iv['session'], 'ts1')
        self.assertEqual(iv['msg_id'], 12)
        self.assertEqual(iv['subject'], 'rule', 'subject 取 land_as')
        self.assertIn('用户干预：', iv['text'])
        self.assertEqual(iv['ts'], BASE + 2, 'ts 取该消息的时间')
        # event_index 合并 interventions.jsonl
        idx = hs.event_index(d)
        self.assertIn(iv['ref'], idx, 'event_index 必须合并 interventions.jsonl')
        meta = json.loads(Path(d, 'trace-meta.json').read_text(encoding='utf-8'))
        self.assertEqual(meta['in'], 1)
        self.assertEqual(meta['interventions'], 1)

    def test_cache_hit_avoids_model_calls(self):
        self.write_db()
        calls = []
        picker = lambda payload: payload['skeleton'][0]['msg_id']
        with mock.patch.object(hs, 'call_chain', self.fake_chain(calls, picker)):
            d1 = os.path.join(self.tmp, 'run-c1')
            self.write_meta(d1)
            quiet(hs.trace, ns(run_dir=d1))
            self.assertEqual(len(calls), 1)
            d2 = os.path.join(self.tmp, 'run-c2')  # 新运行目录：prior 为空，只能走跨次缓存
            self.write_meta(d2)
            quiet(hs.trace, ns(run_dir=d2))
        self.assertEqual(len(calls), 1, '第二次运行缓存命中，不得再调模型')
        meta = json.loads(Path(d2, 'trace-meta.json').read_text(encoding='utf-8'))
        self.assertEqual(meta['cache_hits'], 1)
        rows = hs.read_jsonl(os.path.join(d2, 'interventions.jsonl'))
        self.assertEqual(len(rows), 1, '缓存命中的复盘照样产干预事件')

    def test_unknown_msg_id_rejected(self):
        self.write_db()
        d = os.path.join(self.tmp, 'run-bad')
        self.write_meta(d)
        calls = []
        with mock.patch.object(hs, 'call_chain', self.fake_chain(calls, broken=True)):
            quiet(hs.trace, ns(run_dir=d))
        traces = hs.read_jsonl(os.path.join(d, 'traces.jsonl'))
        self.assertEqual(len(traces), 1)
        self.assertEqual(traces[0]['status'], 'failed', '引用输入外的 msg_id 必须判不合格')
        rows = hs.read_jsonl(os.path.join(d, 'interventions.jsonl'))
        self.assertEqual(rows, [], '不合格输出不得产出干预事件')

    def test_cap_skeleton_keeps_endpoints_and_hints(self):
        entries = []
        for i in range(30):
            entries.append({'msg_id': 100 + i, 'user': '第%d条消息' % i + 'x' * 280,
                            'prev_assistant': '助手回复' + 'y' * 100,
                            'hint': 'correction' if i == 15 else None})
        capped = hs.cap_skeleton(entries)
        self.assertLess(len(capped), 30, '超过 7000 字必须裁掉一部分')
        total = sum(len(json.dumps(e, ensure_ascii=False)) + 2 for e in capped)
        self.assertLessEqual(total, hs.TRACE_CHAR_LIMIT)
        ids = [e['msg_id'] for e in capped]
        self.assertIn(100, ids, '第一条保留')
        self.assertIn(101, ids, '第二条保留')
        self.assertIn(129, ids, '最后一条保留')
        self.assertIn(115, ids, '有 hint 的消息保留')
        self.assertIn(114, ids, 'hint 前一条保留')
        self.assertIn(116, ids, 'hint 后一条保留')


class TestEvidenceGates(unittest.TestCase):
    """契约 spec 六 + 十一.6：min_refs 与 resolve_candidate 的单证据门限。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(dir=_TMP_ROOT)
        os.environ['BBT_HEALTH_SCAN_DB'] = os.path.join(self.tmp, 'ledger.db')

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_min_refs_values(self):
        self.assertEqual(hs.min_refs('human_review'), 1)
        self.assertEqual(hs.min_refs('info_gap'), 1)
        self.assertEqual(hs.min_refs('repeat_work'), 2)
        self.assertEqual(hs.min_refs('ai_review'), 2)
        self.assertEqual(hs.min_refs('pitfall'), 2, '未列名类别一律 2')

    def resolve(self, category):
        ts = BASE
        events = {'ev-1': {'ref': 'ev-1', 'occurrence': hs.digest('sess-one'), 'ts': ts, 'ts_start': ts}}
        row = {'cluster_id': 'c-gate', 'category': category, 'title': '候选标题', 'summary': '候选摘要',
               'layer': 'script'}
        out = {'identity': 'new', 'issue_id': None, 'verdict': 'confirmed', 'independent_refs': ['ev-1'],
               'scope': '命名和职责缺乏约束', 'cause': '缺少可推广的编码约束', 'reason': '一条具体批评即成证据',
               'change': 'stable', 'covered_by': None}
        payload = {'category': category, 'title': row['title'], 'summary': row['summary'], 'layer': 'script',
                   'events': [{'ref': 'ev-1'}]}
        with open_ledger() as ledger:
            result = hs.resolve_candidate(ledger, row, out, events, {}, {}, {}, time.time(), 'rev-test', payload)
        return result

    def test_single_ref_human_review_confirmed(self):
        status, issue, alert = self.resolve('human_review')
        self.assertNotEqual(status, 'review', '单条 human_review 不应落入待复核')
        self.assertIsNotNone(issue, '单条人工批评即可确认开条')
        self.assertEqual(issue['category'], 'human_review')

    def test_single_ref_info_gap_confirmed(self):
        status, issue, alert = self.resolve('info_gap')
        self.assertNotEqual(status, 'review', '单条 info_gap 不应落入待复核')
        self.assertIsNotNone(issue)

    def test_single_ref_repeat_work_goes_to_review(self):
        status, issue, alert = self.resolve('repeat_work')
        self.assertEqual(status, 'review', '单条 repeat_work 证据不足，必须进待复核')
        self.assertIsNone(issue, '证据不足不得开台账条目')


class TestMapV6(unittest.TestCase):
    """map.v6 契约：direct 行动卡必须携带完整的 6 个详细字段。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(dir=_TMP_ROOT)
        self.d = os.path.join(self.tmp, 'run')
        os.makedirs(self.d)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_direct_outputs_match_map_v6_schema(self):
        hs.write_jsonl(os.path.join(self.d, 'clusters.jsonl'), [
            {'cluster_id': 'c-review', 'pattern': 'ai_review', 'n_sessions': 2,
             'kind': 'review', 'theme': 'wake_window',
             'all_event_refs': ['ev-review'],
             'events': [make_event('ev-review', 'review', 'review:c1', '评审指出丢唤醒窗口',
                                   BASE, source='review')]},
            {'cluster_id': 'c-intervention', 'pattern': 'info_gap', 'n_sessions': 1,
             'kind': 'intervention',
             'events': [make_event('ev-intervention', 'intervention', 'sess-i',
                                   '用户干预：补充规则｜缺的信息：缺少统一落点｜建议落点：项目规范',
                                   BASE, subject='rule')]},
        ])

        quiet(hs.map_, ns(run_dir=self.d))
        rows = {row['key']: row for row in hs.read_jsonl(os.path.join(self.d, 'items.jsonl'))}
        schema = hs.read_prompt_schema(hs.MAP_PROMPT)
        self.assertEqual(schema['$id'], 'map.v6')
        self.assertEqual(schema['properties']['prompt_version']['const'], 'map.v6')
        fields = ('background', 'impact', 'benefit', 'side_effects', 'next_step', 'done_when')

        self.assertEqual(set(rows), {'c-review', 'c-intervention'})
        for key, category in (('c-review', 'ai_review'), ('c-intervention', 'info_gap')):
            with self.subTest(cluster=key):
                out = rows[key]['out']
                for name in schema['required']:
                    self.assertIn(name, out)
                schema_out = {name: out[name] for name in schema['required']}
                if 'theme' in out:
                    jsonschema.validate(out['theme'], schema['properties']['theme'])
                    schema_out['theme'] = out['theme']
                jsonschema.validate(schema_out, schema)
                self.assertEqual(out['prompt_version'], 'map.v6')
                self.assertEqual(out['category'], category)
                for field in fields:
                    self.assertIn(field, out)
                    self.assertLessEqual(len(out[field]), schema['properties'][field]['maxLength'])


class TestRender(unittest.TestCase):
    """契约 spec 八 + 十一.8：Top 5 轮流顺序（GAP 行占第四位、不进 alerts）、
    get_report_alerts 校验通过、落地缺口按仓一行、任务复盘一节。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(dir=_TMP_ROOT)
        self.d = os.path.join(self.tmp, 'run')
        os.makedirs(self.d)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def vrow(self, key, category, issue_id, refs):
        return {'key': key, 'status': 'ok', 'disposition': 'new', 'issue_id': issue_id,
                'alert': hs.digest(['alert', issue_id]),
                'map': {'category': category, 'title': f'{category}标题', 'summary': '现象摘要',
                        'action': f'落实{category}', 'target': '仓库x',
                        'verified_title': f'{category}标题', 'verified_summary': '因为缺少约束'},
                'out': {'verdict': 'confirmed', 'independent_refs': refs, 'suggestion': '', 'cause': '因为缺少约束'}}

    def v6row(self, key, category, issue_id, refs):
        row = self.vrow(key, category, issue_id, refs)
        row['map'].update({
            'background': '评审确认现象，需要补充可执行约束。',
            'impact': '覆盖相关实现与测试范围，落到仓库x。',
            'benefit': '减少同类问题再次发生。',
            'side_effects': '增加维护成本，未发现明显副作用。',
            'next_step': '定位现有实现与测试并起草改动。',
            'done_when': '改动落地并补充通过证据。',
        })
        return row

    def build_run(self):
        events = [
            make_event('ev-h', 'critique', 'sess-h', '命名太随意', BASE, msg_id=1),
            make_event('ev-i', 'intervention', 'sess-i', '用户干预：x', BASE, msg_id=2),
            make_event('ev-r', 'request', 'sess-r', '重复劳动需求', BASE),
            make_event('ev-a', 'review', 'review:c1', '缺超时', BASE, source='review', path='.config/review-tickets/w/a.json'),
            {'ref': 'ev-g1', 'source': 'capability', 'kind': 'gap', 'session': 'gap:bbt lint 规则:consumer-y:rule-a',
             'scope': 'consumer-y', 'subject': 'rule-a', 'date': '2026-11-24', 'ts': BASE,
             'text': 'bbt lint 规则 rule-a 未接入 consumer-y', 'collection': 'bbt lint 规则'},
            {'ref': 'ev-g2', 'source': 'capability', 'kind': 'gap', 'session': 'gap:bbt lint 规则:consumer-y:rule-b',
             'scope': 'consumer-y', 'subject': 'rule-b', 'date': '2026-11-24', 'ts': BASE,
             'text': 'bbt lint 规则 rule-b 未接入 consumer-y', 'collection': 'bbt lint 规则'},
            {'ref': 'ev-g3', 'source': 'capability', 'kind': 'gap', 'session': 'gap:bbt lint 规则:consumer-z:rule-a',
             'scope': 'consumer-z', 'subject': 'rule-a', 'date': '2026-11-24', 'ts': BASE,
             'text': 'bbt lint 规则 rule-a 未接入 consumer-z', 'collection': 'bbt lint 规则'},
        ]
        hs.write_jsonl(os.path.join(self.d, 'events.jsonl'), events)
        rows = [self.vrow('c-h', 'human_review', 'HS-000000000001', ['ev-h']),
                self.vrow('c-i', 'info_gap', 'HS-000000000002', ['ev-i']),
                self.vrow('c-r', 'repeat_work', 'HS-000000000003', ['ev-r']),
                self.vrow('c-a', 'ai_review', 'HS-000000000004', ['ev-a'])]
        hs.write_jsonl(os.path.join(self.d, 'verified.jsonl'), rows)
        hs.write_jsonl(os.path.join(self.d, 'low.jsonl'), [])
        hs.write_jsonl(os.path.join(self.d, 'clusters.jsonl'), [{'x': 1}, {'x': 2}, {'x': 3}])
        hs.write_jsonl(os.path.join(self.d, 'traces.jsonl'),
                       [{'status': 'ok', 'out': {'session_id': 'abcdef1234567890abcd00', 'task': '改造流水线',
                                                 'outcome': 'done', 'interventions': [{'a': 1}]}}])
        with open(os.path.join(self.d, 'meta.json'), 'w', encoding='utf-8') as f:
            json.dump({'window_start': '2026-11-20', 'window_end': '2026-11-26', 'sessions': 3,
                       'by_source': {}, 'review_window_start': None, 'not_connected': ['Hindsight']}, f)
        digest = hs.file_digest(os.path.join(self.d, 'verified.jsonl'))
        hs.write_jsonl(os.path.join(self.d, 'verify-state.jsonl'),
                       [{'incomplete': False, 'pending': [], 'verified_digest': digest,
                         'ledger_error': False, 'skipped': 0}])

    def test_top5_order_alerts_gaps_traces(self):
        self.build_run()
        quiet(hs.render, ns(run_dir=self.d))
        with open(os.path.join(self.d, 'report.md'), encoding='utf-8') as f:
            md = f.read()
        top = hs.section(md, '需要你看的（Top 5）')
        lines = [x for x in top.splitlines() if x.startswith('| HS-') or x.startswith('| GAP-')]
        self.assertEqual(len(lines), 5, '4 条目 + 1 GAP 行占满 Top 5')
        order = [x.split('|')[1].strip() for x in lines]
        self.assertEqual(order[:3], ['HS-000000000001', 'HS-000000000002', 'HS-000000000003'],
                         '轮流顺序 human_review → info_gap → repeat_work → GAP → ai_review')
        self.assertTrue(order[3].startswith('GAP-'), 'GAP 行排在第四位（repeat_work 之后、ai_review 之前）')
        self.assertEqual(order[4], 'HS-000000000004')
        self.assertIn('落地缺口', lines[3])
        alerts = hs.get_report_alerts(md)
        self.assertEqual(len(alerts), 4, 'GAP 行不进 alerts 清单')
        self.assertEqual([a[0] for a in alerts],
                         ['HS-000000000001', 'HS-000000000002', 'HS-000000000003', 'HS-000000000004'])
        gaps_section = hs.section(md, '落地缺口')
        rows = [x for x in gaps_section.splitlines() if x.startswith('| consumer')]
        self.assertEqual(len(rows), 2, '落地缺口按 consumer 仓一行')
        y_row = [x for x in rows if 'consumer-y' in x][0]
        self.assertIn('rule-a', y_row)
        self.assertIn('rule-b', y_row, '同一仓的多项能力合在一行')
        z_row = [x for x in rows if 'consumer-z' in x][0]
        self.assertNotIn('rule-b', z_row)
        traces_section = hs.section(md, '任务复盘')
        self.assertIn('改造流水线', traces_section)
        self.assertIn('abcdef1234567890abcd00', traces_section, '会话 id 前 24 位')
        self.assertIn('| 会话 | 任务 | 结果 | 干预 |', traces_section)

    def test_v6_action_card_sections_and_top5_ids(self):
        self.build_run()
        rows = hs.read_jsonl(os.path.join(self.d, 'verified.jsonl'))
        rows[0] = self.v6row('c-h', 'human_review', 'HS-000000000001', ['ev-h'])
        hs.write_jsonl(os.path.join(self.d, 'verified.jsonl'), rows)
        digest = hs.file_digest(os.path.join(self.d, 'verified.jsonl'))
        hs.write_jsonl(os.path.join(self.d, 'verify-state.jsonl'),
                       [{'incomplete': False, 'pending': [], 'verified_digest': digest,
                         'ledger_error': False, 'skipped': 0}])

        quiet(hs.render, ns(run_dir=self.d))
        with open(os.path.join(self.d, 'report.md'), encoding='utf-8') as f:
            md = f.read()
        top = hs.section(md, '需要你看的（Top 5）')
        lines = [x for x in top.splitlines() if x.startswith('| HS-') or x.startswith('| GAP-')]
        self.assertEqual([x.split('|')[1].strip() for x in lines], [
            'HS-000000000001', 'HS-000000000002', 'HS-000000000003',
            next(x.split('|')[1].strip() for x in lines if x.startswith('| GAP-')),
            'HS-000000000004',
        ])
        cards = hs.section(md, '行动卡')
        for heading in ('背景', '影响范围', '收益', '副作用与取舍', '下一步与完成条件', '证据与状态'):
            self.assertIn(f'#### {heading}', cards)
        self.assertIn('评审确认现象，需要补充可执行约束。', cards)
        self.assertIn('[HS-000000000001]', cards)

    def test_old_action_card_fields_use_render_fallback(self):
        self.build_run()
        quiet(hs.render, ns(run_dir=self.d))
        with open(os.path.join(self.d, 'report.md'), encoding='utf-8') as f:
            md = f.read()
        cards = hs.section(md, '行动卡')
        self.assertIn('[HS-000000000001]', cards, '旧产物缺少新字段时仍应生成行动卡')
        self.assertIn('未记录明显副作用', cards)
        self.assertIn('完成交付并补充验证证据', cards)


if __name__ == '__main__':
    unittest.main()
