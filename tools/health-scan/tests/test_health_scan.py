#!/usr/bin/env python3
"""health-scan 核实决策边界与生命周期测试。

隔离约定：导入 hs 前把 BBT_HEALTH_SCAN_PROFILE / BBT_HEALTH_SCAN_DB 指到临时目录，
并清掉网关、模型链、代码根等环境，保证不碰真实 profile、git 与网络。
模型一律用假 call_chain 替身，但替身会执行 classify_candidate 传入的真实 check，
bad index / 错误历史引用等拒绝路径走的都是产品代码本身。
"""
import argparse
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

import jsonschema

_TMP_ROOT = tempfile.mkdtemp(prefix='hs-test-')
os.environ['BBT_HEALTH_SCAN_PROFILE'] = os.path.join(_TMP_ROOT, 'profile')
os.makedirs(os.environ['BBT_HEALTH_SCAN_PROFILE'], exist_ok=True)
os.environ['BBT_HEALTH_SCAN_DB'] = os.path.join(_TMP_ROOT, 'ledger-default.db')
for _name in ('BBT_HEALTH_SCAN_GATEWAY', 'BBT_HEALTH_SCAN_MODELS', 'BBT_HEALTH_SCAN_CODE_ROOTS',
              'BBT_HEALTH_SCAN_FIX_REPOS', 'BBT_HEALTH_SCAN_RULES_FILE'):
    os.environ.pop(_name, None)

SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'scripts')
sys.path.insert(0, SCRIPTS)

import hs  # noqa: E402
from issue_ledger import open_ledger  # noqa: E402

T0 = time.time() - 5 * 86400  # 事件、修复全部落在过去，远离 now 的边界


def tearDownModule():
    shutil.rmtree(_TMP_ROOT, ignore_errors=True)


def make_output(refs, **overrides):
    """一份合法的 verify.v5 模型输出骨架，测试按需覆盖字段。"""
    out = {
        'prompt_version': 'verify.v5', 'verdict': 'confirmed', 'identity': 'new', 'issue_id': None,
        'independent_refs': sorted(refs), 'scope': '体检报告核实流程', 'cause': '候选证据不足被静默丢弃',
        'reason': '两条原文都证明同一现象', 'layer': 'script', 'suggestion': '把核实失败原因写进报告',
        'why_not_higher': None, 'false_positive_risk': None, 'later_change': None, 'change': 'stable',
    }
    out.update(overrides)
    return out


def make_fake_chain(output):
    """返回 (替身, 调用记录)。替身按真 call_chain 的方式执行 check：
    check 拒绝（ValueError / jsonschema 校验失败）视同该输出不合格，结果为空。"""
    calls = []

    def fake(prompt_name, payload, check):
        calls.append((prompt_name, payload))
        candidate = json.loads(json.dumps(output))  # 深拷贝，不让 check 或归类改共享状态
        try:
            check(candidate)
        except (ValueError, jsonschema.ValidationError) as err:
            return None, None, [f'fake-model: {type(err).__name__}: {err}']
        return candidate, 'fake-model', []

    return fake, calls


def ev(ref, session, ts, text=None):
    return {'ref': ref, 'source': 'session', 'kind': 'correction', 'session': session,
            'ts': ts, 'date': '2026-11-25', 'text': text or f'用户纠正：{ref} 的同一现象'}


def make_row(refs, regression_hint=None):
    row = {'cluster_id': 'c-test01', 'category': 'pitfall', 'layer': 'script',
           'title': '候选标题：投递脚本缺失', 'summary': '候选摘要：核实失败没有提示',
           'independent_events': len(refs), 'event_refs': sorted(refs)}
    if regression_hint:
        row['regression_hint'] = regression_hint
    return row


def write_run_dir(d, events, ranked, low, meta=False):
    os.makedirs(d, exist_ok=True)
    hs.write_jsonl(os.path.join(d, 'events.jsonl'), events)
    hs.write_jsonl(os.path.join(d, 'ranked.jsonl'), ranked)
    hs.write_jsonl(os.path.join(d, 'low.jsonl'), low)
    if meta:
        hs.write_jsonl(os.path.join(d, 'items.jsonl'), [])
        with open(os.path.join(d, 'meta.json'), 'w', encoding='utf-8') as f:
            json.dump({'window_start': '2026-11-20', 'window_end': '2026-11-27',
                       'sessions': 3, 'by_source': {}}, f)


def cmd_args(d):
    return argparse.Namespace(cmd='verify', run_dir=d, top=10, budget=1_500_000,
                              leader_session=None, days=7, threshold=0.3, n=3,
                              seed=None, force=False, issue_id=None, by=None,
                              reason=None, fixed_at=None, evidence=None)


def run_verify(d, output):
    fake, calls = make_fake_chain(output)
    with mock.patch.object(hs, 'call_chain', fake):
        hs.verify(cmd_args(d))
    rows = hs.read_jsonl(os.path.join(d, 'verified.jsonl'))
    return rows, calls


def load_issues():
    with open_ledger() as ledger:
        return json.loads(json.dumps(ledger.issues))


def seed_open_issue(title='历史：报告标题含占位符导致投递失败', scope='自动发布流程选错版本',
                    cause='版本解析把 tag 前缀当版本号', occurrences=('sess-x', 'sess-y'),
                    revision='rev-x'):
    alias = make_row([])['title'] + ' ' + make_row([])['summary']  # 与候选 title+summary 一致，保证进 history
    observations = [{'ref': f'ev-seed-{s}', 'occurrence': hs.digest(s), 'ts': T0 - 7200 + i * 3600}
                    for i, s in enumerate(occurrences)]
    decision = hs.digest(['open', revision, None])
    with open_ledger() as ledger:
        issue = ledger.remember(None, observations, decision, category='pitfall', title=title,
                                scope=scope, cause=cause, reason='种子依据', revision=revision,
                                status='open', aliases=[alias], fix=None, human=None, alert=None,
                                last_confirmed=T0 - 3600, reuse_key=None)
    return issue['issue_id']


class TestLaterChangeBoundary(unittest.TestCase):
    """契约：later_change 只能是本轮待核实改动列表的 1 起始编号或 null（verify-internal.md 第 3 条）。"""

    def test_classify_rejects_invalid_model_output(self):
        events = {r: {'ref': r, 'occurrence': hs.digest('sess-' + r), 'ts': T0} for r in ('ev-a', 'ev-b')}
        changes = {'chg-1': {'id': 'chg-1', 'ts': T0 + 100}, 'chg-2': {'id': 'chg-2', 'ts': T0 + 200}}
        cases = {
            'later_change 越界上界': {'later_change': 3},
            'later_change 越界下界': {'later_change': 0},
            'later_change 非整数（bool）': {'later_change': True},
            'later_change 非整数（字符串）': {'later_change': '1'},
            'same 但 issue_id 不在历史里': {'identity': 'same', 'issue_id': 'HS-doesnotexist'},
            'new 却携带 issue_id': {'identity': 'new', 'issue_id': 'HS-anything0000'},
        }
        for label, overrides in cases.items():
            with self.subTest(case=label):
                fake, _ = make_fake_chain(make_output(events, **overrides))
                with mock.patch.object(hs, 'call_chain', fake):
                    out, model, errors = hs.classify_candidate({}, events, {}, changes)
                self.assertIsNone(out)
                self.assertIsNone(model)
                self.assertTrue(errors, '不合格输出必须留下失败原因')

    def test_classify_normalizes_valid_later_change(self):
        events = {r: {'ref': r, 'occurrence': hs.digest('sess-' + r), 'ts': T0} for r in ('ev-a', 'ev-b')}
        changes = {'chg-1': {'id': 'chg-1', 'ts': T0 + 100}, 'chg-2': {'id': 'chg-2', 'ts': T0 + 200}}
        with self.subTest(case='有效编号映射为改动 ID'):
            fake, _ = make_fake_chain(make_output(events, later_change=2))
            with mock.patch.object(hs, 'call_chain', fake):
                out, model, errors = hs.classify_candidate({}, events, {}, changes)
            self.assertIsNotNone(out)
            self.assertEqual(out['covered_by'], 'chg-2')
        with self.subTest(case='null 保持无覆盖'):
            fake, _ = make_fake_chain(make_output(events, later_change=None))
            with mock.patch.object(hs, 'call_chain', fake):
                out, model, errors = hs.classify_candidate({}, events, {}, changes)
            self.assertIsNotNone(out)
            self.assertIsNone(out['covered_by'])

    def test_history_fix_not_pending_change(self):
        """已在 history[].fix 里的修复不是待核实改动：v5 schema 只允许整数编号或 null，
        字符串形态的修复/提交 ID 无法表达；有效编号只能落到本轮 pending 列表内。"""
        with open(os.path.join(hs.PROMPTS, 'schemas', f'{hs.VERIFY_PROMPT}.json'), encoding='utf-8') as f:
            schema = json.load(f)
        output = make_output(['ev-a'], later_change='chg-fix-1')
        with self.assertRaises(jsonschema.ValidationError, msg='schema 必须拒绝字符串 later_change'):
            jsonschema.validate(output, schema)
        events = {'ev-a': {'ref': 'ev-a', 'occurrence': hs.digest('sess-a'), 'ts': T0}}
        changes = {'chg-9': {'id': 'chg-9', 'ts': T0, 'when': '2026-11-26 10:00', 'where': 'repo: hs.py', 'what': 'x'}}
        fake, _ = make_fake_chain(make_output(events, later_change=1))
        with mock.patch.object(hs, 'call_chain', fake):
            out, _, _ = hs.classify_candidate({}, events, {}, changes)
        self.assertEqual(out['covered_by'], 'chg-9', '编号只能解析到本轮待核实改动列表的成员')


class TestIssueLifecycle(unittest.TestCase):
    """端到端走 hs.verify：ledger、事件、候选都真实，只有模型输出是替身。

    每个用例独立临时台账与运行目录；测试环境无 git 仓、无 skills 资产，
    later_changes 自然为空，与模型输出的 later_change=null 一致。
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp(dir=_TMP_ROOT)
        os.environ['BBT_HEALTH_SCAN_DB'] = os.path.join(self.tmp, 'ledger.db')
        self.d = os.path.join(self.tmp, 'run')

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_repeat_updates_existing_issue(self):
        """同一问题再次发生：identity=same 归入既有 issue，不开新条目，last_confirmed 推进。"""
        issue_id = seed_open_issue()
        events = [ev('ev-a', 'sess-x', T0 - 3600), ev('ev-b', 'sess-z', T0)]
        write_run_dir(self.d, events, [make_row(['ev-a', 'ev-b'])], [])
        output = make_output(['ev-a', 'ev-b'], identity='same', issue_id=issue_id,
                             scope='报告标题占位符未填', cause='leader 未填占位符就投递')
        rows, _ = run_verify(self.d, output)
        self.assertEqual(rows[0]['disposition'], 'open')
        self.assertEqual(rows[0]['issue_id'], issue_id)
        issues = load_issues()
        self.assertEqual(len(issues), 1, '同一问题不得另开新条目')
        issue = issues[issue_id]
        self.assertEqual(issue['last_confirmed'], T0, 'last_confirmed 应推进到最新一次确认')
        occurrences = set()
        for obs in issue['observations'].values():
            occurrences |= set(obs)
        self.assertIn(hs.digest('sess-z'), occurrences, '新的独立会话应记入台账')
        self.assertEqual(len(occurrences), 3, 'sess-x/sess-y 旧证据保留，sess-z 新增')

    def test_new_issue_keeps_distinct_scope_from_history(self):
        """机制不同的新问题：identity=new 自立条目，展示用核实后的 scope/cause，上游标题只作别名。"""
        seed_open_issue()
        events = [ev('ev-a', 'sess-p', T0 - 3600), ev('ev-b', 'sess-q', T0)]
        write_run_dir(self.d, events, [make_row(['ev-a', 'ev-b'])], [], meta=True)
        scope, cause = '手动比对场景误报版本选错', '比对模式未跳过版本一致性检查'
        output = make_output(['ev-a', 'ev-b'], identity='new', issue_id=None, scope=scope, cause=cause)
        rows, _ = run_verify(self.d, output)
        self.assertEqual(rows[0]['disposition'], 'new')
        new_id = rows[0]['issue_id']
        issues = load_issues()
        self.assertEqual(len(issues), 2, '不同机制必须独立成条')
        issue = issues[new_id]
        self.assertEqual((issue['scope'], issue['cause']), (scope, cause))
        upstream = '候选标题：投递脚本缺失 候选摘要：核实失败没有提示'
        self.assertIn(upstream, issue['aliases'], '上游描述只允许作为别名检索')
        self.assertNotEqual(issue['scope'], upstream)
        hs.render(cmd_args(self.d))
        with open(os.path.join(self.d, 'report.md'), encoding='utf-8') as f:
            report = f.read()
        self.assertIn(scope, report)
        self.assertIn('比对模式未跳过版本一致性检查', report)
        self.assertNotIn('候选标题：投递脚本缺失', report, '报告展示不得使用上游候选标题')

    def test_single_event_confirms_regression_after_fix(self):
        """已修问题在修复生效后再发生一次：一条独立证据即可 confirmed 为 regression。"""
        issue_id = seed_open_issue()
        fix_ts = T0 - 1800
        with open_ledger() as ledger:
            ledger.record_fix(issue_id, 'qa', '修复已验证', 'ev-fix-1', fix_ts, time.time())
        events = [ev('ev-r1', 'sess-r', fix_ts + 3600, '修复后同一现象再次出现')]
        row = make_row(['ev-r1'], regression_hint=issue_id)
        write_run_dir(self.d, events, [], [row])
        output = make_output(['ev-r1'], identity='same', issue_id=issue_id,
                             scope='报告标题占位符未填', cause='占位符检查只看简版未看全文')
        rows, _ = run_verify(self.d, output)
        self.assertEqual(rows[0]['disposition'], 'regression')
        self.assertEqual(rows[0]['issue_id'], issue_id)
        issue = load_issues()[issue_id]
        self.assertEqual(issue['status'], 'open', '回归后问题重新开放')
        occurrences = set()
        for obs in issue['observations'].values():
            occurrences |= set(obs)
        self.assertIn(hs.digest('sess-r'), occurrences)


class TestReceiptSchema(unittest.TestCase):
    def test_decide_receipt_stage_is_valid(self):
        with open(os.path.join(hs.PROMPTS, 'schemas', 'receipt.json'), encoding='utf-8') as f:
            schema = json.load(f)
        jsonschema.validate({
            'stage': 'decide',
            'status': 'ok',
            'counts': {'in': 1, 'out': 1, 'failed': 0},
            'duration_s': 0.0,
            'artifacts': [],
        }, schema)


class TestVerifyInputRobustness(unittest.TestCase):
    """low.jsonl 缺失或损坏时必须落入 ledger_error 不完整路径，而不是崩溃或假通过。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(dir=_TMP_ROOT)
        os.environ['BBT_HEALTH_SCAN_DB'] = os.path.join(self.tmp, 'ledger.db')
        self.d = os.path.join(self.tmp, 'run')

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_missing_or_corrupt_low_input_marks_incomplete(self):
        for label, content in [('缺失', None), ('损坏', '{broken json\n')]:
            with self.subTest(case=label):
                d = os.path.join(self.tmp, 'run-' + label)
                os.makedirs(d, exist_ok=True)
                hs.write_jsonl(os.path.join(d, 'events.jsonl'), [])
                hs.write_jsonl(os.path.join(d, 'ranked.jsonl'), [])
                if content is not None:
                    with open(os.path.join(d, 'low.jsonl'), 'w', encoding='utf-8') as f:
                        f.write(content)
                fake, _ = make_fake_chain(make_output([]))
                with mock.patch.object(hs, 'call_chain', fake):
                    hs.verify(cmd_args(d))
                state = hs.read_jsonl(os.path.join(d, 'verify-state.jsonl'))[0]
                self.assertTrue(state['ledger_error'], f'low.jsonl {label}必须记入台账错误')
                self.assertTrue(state['incomplete'])
                rows = hs.read_jsonl(os.path.join(d, 'verified.jsonl'))
                self.assertEqual(rows, [], '输入不完整时不得产出已核实条目')


if __name__ == '__main__':
    unittest.main()
