"""Verify the persistent office worker's browser ownership and command protocol."""
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[3]
TEST_ROOT = ROOT
DEFINITION_INPUTS = {'*': ('tests/e2e/office/worker.py', 'tests/e2e/office/office_test.py',
                          'tests/e2e/office/admin_pages_test.py'),
                     'test_container_startup_fixture_uses_tmp_despite_caller_tmpdir_and_cached_fallback':
                         ('tests/e2e/office/worker_contract.py',)}


def load(name):
    from regression import inside_root
    directory = inside_root(ROOT / 'tests/e2e/office', ROOT.resolve())
    source = inside_root(directory / (name + '.py'), ROOT.resolve())
    with patch.object(sys, 'path', [str(directory), *sys.path]):
        spec = importlib.util.spec_from_file_location('office_contract_' + name, source)
        module = importlib.util.module_from_spec(spec)
        exec(compile(source.read_bytes(), str(source), 'exec'), module.__dict__)
        return module


class OfficeWorker(unittest.TestCase):
    def test_container_startup_fixture_uses_tmp_despite_caller_tmpdir_and_cached_fallback(self):
        from regression import inside_root
        source = inside_root(ROOT / 'tests/e2e/office/worker_contract.py', ROOT.resolve())
        content = source.read_bytes()
        selected = importlib.util.module_from_spec(importlib.util.spec_from_file_location('selected_office_tmpdir_contract', source))
        exec(compile(content, str(source), 'exec'), selected.__dict__)
        selected.ROOT = TEST_ROOT
        self.assertEqual(selected.OfficeWorker.test_startup_fixture_requires_attribution_before_creating_outputs.__code__.co_filename, str(source))
        print('Actual fixture source: ' + str(source) + ' sha256=' + hashlib.sha256(content).hexdigest())
        results = TEST_ROOT / '.test-results'
        results.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='caller-office-tmpdir-', dir=results) as caller:
            for cache in (None, caller):
                with self.subTest(cached_fallback=cache is not None):
                    result = unittest.TestResult()
                    actual = selected.OfficeWorker('test_startup_fixture_requires_attribution_before_creating_outputs')
                    with patch.dict(os.environ, {'TMPDIR': caller}), patch.object(tempfile, 'tempdir', cache):
                        actual.run(result)
                    self.assertEqual(result.errors, [], result.errors)
                    self.assertEqual(result.failures, [], result.failures)
                    self.assertEqual(result.testsRun, 1)

    def test_startup_fixture_requires_attribution_before_creating_outputs(self):
        worker = load('worker')
        with tempfile.TemporaryDirectory(prefix='office-worker-contract-', dir='/tmp') as folder:
            fixture = Path(folder) / 'fixture.json'
            output = Path(folder) / 'outputs'
            values = {'isolated': False, 'owner': 'local-office-fixture', 'compose_project': 'office-fixture',
                      'output_directory': str(output)}
            fixture.write_text(json.dumps(values))
            with self.assertRaises(ValueError):
                worker.configure(fixture)
            self.assertFalse(output.exists())
            fixture.write_text(json.dumps(values | {'isolated': True}))
            worker.configure(fixture)
            self.assertTrue(output.is_dir())

    def test_modules_import_without_credentials_or_browser_start(self):
        with patch.dict(os.environ, {}, clear=True):
            for name in ('office_test', 'admin_pages_test'):
                self.assertTrue(callable(load(name).run))

    def test_office_and_admin_share_one_launched_browser(self):
        worker = load('worker')
        browser = MagicMock()
        playwright = MagicMock()
        playwright.chromium.launch.return_value = browser
        factory = MagicMock()
        factory.return_value.__enter__.return_value = playwright
        sync_api = SimpleNamespace(sync_playwright=factory)
        calls = []
        runners = {name: (lambda driver, actual, settings, name=name: calls.append((name, actual)))
                   for name in ('office', 'admin')}
        settings = {'NC_URL': 'http://127.0.0.1:12345', 'NC_USER': 'admin', 'NC_PASSWORD': 'synthetic-password',
                    'FILE_ID': '1', 'DAV_URL': 'http://127.0.0.1:12345/remote.php/dav/files/admin/document.odt'}
        commands = '\n'.join(json.dumps({'case': name, 'settings': settings}) for name in ('office', 'admin', 'close')) + '\n'
        output = io.StringIO()
        with patch.dict(sys.modules, {'playwright.sync_api': sync_api}), patch.dict(worker.RUNNERS, runners), \
                patch.object(worker, 'configure'), patch.object(sys, 'stdin', io.StringIO(commands)), patch.object(sys, 'stdout', output):
            worker.main()
        playwright.chromium.launch.assert_called_once_with()
        browser.close.assert_called_once_with()
        self.assertEqual(calls, [('office', browser), ('admin', browser)])
        records = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(records[0], {'ready': True})
        self.assertEqual([(row['case'], row['passed']) for row in records[1:]], [('office', True), ('admin', True)])

    def test_failed_command_preserves_worker_and_redacts_credentials(self):
        worker = load('worker')
        secret = 'synthetic-password-that-must-stay-private'
        def failure(*_arguments):
            raise RuntimeError('Failure containing ' + secret)
        settings = {'NC_URL': 'http://127.0.0.1:12345', 'NC_USER': 'admin', 'NC_PASSWORD': secret,
                    'FILE_ID': '1', 'DAV_URL': 'http://127.0.0.1:12345/remote.php/dav/files/admin/document.odt'}
        commands = '\n'.join(json.dumps({'case': name, 'settings': settings}) for name in ('office', 'admin', 'close')) + '\n'
        output = io.StringIO()
        with patch.dict(worker.RUNNERS, {'office': failure, 'admin': lambda *_args: None}):
            worker.serve(object(), object(), io.StringIO(commands), output)
        records = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertFalse(records[1]['passed'])
        self.assertTrue(records[2]['passed'])
        self.assertNotIn(secret, output.getvalue())


if __name__ == '__main__':
    sys.path.insert(0, str(ROOT / 'tests'))
    from regression import unittest_main
    unittest_main('office-worker', sys.modules[__name__])
