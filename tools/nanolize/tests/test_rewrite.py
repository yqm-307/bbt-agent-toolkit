"""Offline checks for rewrite routing, consent, and delivery."""

import contextlib
import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tools.nanolize import rewrite


class RunnerSelectionTests(unittest.TestCase):
    def setUp(self):
        self.executables = {name: f'/fake/bin/{name}' for name in ('agy', 'bwrap', 'hermes')}
        self.which = self.enterContext(patch.object(rewrite.shutil, 'which', side_effect=self.executables.get))
        self.enterContext(patch.object(rewrite.sys, 'platform', 'linux'))
        self.run_cli = self.enterContext(patch.object(rewrite, 'run_cli', side_effect=self.fake_preflight))
        self.agy_usage = subprocess.CompletedProcess(['agy', 'usage'], 0, stdout='', stderr='')

    def fake_preflight(self, argv, **options):
        if argv[0] == self.executables['bwrap']:
            return subprocess.CompletedProcess(argv, 0, stdout='', stderr='')
        if argv == [self.executables['agy'], 'usage']:
            return self.agy_usage
        self.fail(f'Unexpected external command: {argv!r}')

    def test_auto_prefers_ready_agy(self):
        self.assertEqual(rewrite.select_runner('auto'), ('agy', None))
        self.assertNotIn('hermes', [call.args[0] for call in self.which.call_args_list])

    def test_auto_falls_back_when_agy_is_missing(self):
        del self.executables['agy']
        self.assertEqual(rewrite.select_runner('auto'), ('hermes', '未找到 agy'))
        self.run_cli.assert_not_called()

    def test_auto_falls_back_when_agy_requires_login(self):
        self.agy_usage.returncode = 1
        self.agy_usage.stderr = 'Please sign in'
        self.assertEqual(rewrite.select_runner('auto'), ('hermes', 'AGY CLI 未登录'))

    def test_explicit_agy_rejects_known_unavailability(self):
        self.agy_usage.returncode = 1
        self.agy_usage.stderr = 'Please sign in'
        with self.assertRaisesRegex(ValueError, '未登录'):
            rewrite.select_runner('agy')
        self.assertNotIn('hermes', [call.args[0] for call in self.which.call_args_list])

    def test_auto_rejects_unclassified_agy_failure(self):
        self.agy_usage.returncode = 1
        self.agy_usage.stderr = 'Unexpected failure'
        with self.assertRaisesRegex(ValueError, '不自动切换'):
            rewrite.select_runner('auto')
        self.assertNotIn('hermes', [call.args[0] for call in self.which.call_args_list])

    def test_explicit_hermes_skips_agy_preflight(self):
        self.assertEqual(rewrite.select_runner('hermes'), ('hermes', None))
        self.which.assert_called_once_with('hermes')
        self.run_cli.assert_not_called()


class ExecutionConsentTests(unittest.TestCase):
    def test_cli_requires_execution_consent_before_rewrite(self):
        argv = ['rewrite.py', 'repo', '--manifest', 'manifest.json', '--output', 'out', '--edit', 'source.py']
        with patch.object(rewrite.sys, 'argv', argv), patch.object(rewrite, 'rewrite') as execute:
            with contextlib.redirect_stderr(io.StringIO()) as stderr, self.assertRaises(SystemExit) as error:
                rewrite.main()
        self.assertEqual(error.exception.code, 2)
        self.assertIn('必须明确授权 --allow-execution', stderr.getvalue())
        execute.assert_not_called()


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.job = {'status': 'succeeded', 'result': {'verification_status': 'checks_passed'}}
        self.launch = {'runner_invoked': True, 'exit_code': 0}

    def test_clean_runner_exit_allows_delivery(self):
        self.assertIsNone(rewrite.delivery_rejection(self.job, self.launch))

    def test_checks_passed_does_not_override_runner_failure(self):
        for label, launch in (
            ('nonzero exit', self.launch | {'exit_code': 1}),
            ('missing launch record', {}),
            ('missing exit code', {'runner_invoked': True}),
            ('not invoked', {'runner_invoked': False, 'exit_code': 0}),
        ):
            with self.subTest(label=label):
                self.assertIn('作者未正常结束', rewrite.delivery_rejection(self.job, launch))

    def test_runner_exit_warning_blocks_delivery_despite_clean_launch_record(self):
        self.job['result']['warnings'] = {'runner_exit_code': 1}
        self.assertIn('作者未正常结束', rewrite.delivery_rejection(self.job, self.launch))


class AgySettingsTests(unittest.TestCase):
    def test_hides_both_default_homes_and_configured_hermes_home(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            root, out = base / 'repo', base / 'out'
            home, account_home, custom = base / 'home', base / 'account', base / 'profile'
            pwd = SimpleNamespace(getpwuid=lambda uid: SimpleNamespace(pw_dir=str(account_home)))
            defaults = {root, out, home / '.hermes', account_home / '.hermes'}
            for env, expected in (({}, defaults), ({'HERMES_HOME': str(custom)}, defaults | {custom})):
                with self.subTest(custom_home=bool(env)):
                    with (
                        patch.dict(rewrite.os.environ, env, clear=True),
                        patch.dict(rewrite.sys.modules, {'pwd': pwd}),
                        patch.object(rewrite.os, 'getuid', return_value=1000, create=True),
                        patch.object(rewrite.Path, 'home', return_value=home),
                    ):
                        settings = rewrite.agy_settings(root, out, out / 'guidance.txt', 180)
                    self.assertEqual(settings['sandbox'], 'bwrap')
                    self.assertEqual(set(settings['hide']), {str(path) for path in expected})

    def test_rejects_author_timeouts_outside_allowed_range(self):
        with patch.dict(rewrite.sys.modules, {'pwd': SimpleNamespace()}):
            for timeout in (59, 301):
                with self.subTest(timeout=timeout), self.assertRaisesRegex(ValueError, '作者时限'):
                    rewrite.agy_settings(Path('repo'), Path('out'), Path('out/guidance.txt'), timeout)
