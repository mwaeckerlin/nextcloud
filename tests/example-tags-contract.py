#!/usr/bin/env python3
"""Exercise the example image updater through its actual command line."""
import json
import fcntl
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
UPDATER = ROOT / 'scripts/sync-example-images.py'
DEFINITION_INPUTS = {
    'test_npm_version_commits_the_updated_examples_with_the_package': ('package.json',),
    'test_generated_major_branches_commit_both_examples_with_their_own_tags':
        ('create-branches.sh', 'scripts/sync-example-images.py')}


class ExampleImageTags(unittest.TestCase):
    def test_generated_major_branches_commit_both_examples_with_their_own_tags(self):
        source = (ROOT / 'create-branches.sh').read_text()
        first = re.search(r'^START_VERSION="\$\{START_VERSION:-(\d+)\}"$', source, re.MULTILINE)
        last = re.search(r'^END_VERSION="\$\{END_VERSION:-(\d+)\}"$', source, re.MULTILINE)
        self.assertIsNotNone(first, 'The branch generator must declare its first supported line')
        self.assertIsNotNone(last, 'The branch generator must declare its last supported line')
        versions = range(int(first[1]), int(last[1]) + 1)
        with tempfile.TemporaryDirectory(prefix='nextcloud-generated-branches-') as folder:
            base = Path(folder)
            root, remote = base / 'repository', base / 'remote.git'
            root.mkdir()
            self.fixture(root)
            (root / 'nginx').mkdir()
            (root / 'scripts').mkdir()
            (root / 'private-empty-hooks').mkdir()
            shutil.copy2(ROOT / 'create-branches.sh', root / 'create-branches.sh')
            shutil.copy2(UPDATER, root / 'scripts/sync-example-images.py')
            (root / 'php-fpm/Dockerfile').write_text('ARG SOURCE_FILE="latest.tar.bz2"\nARG PHP_FPM_IMAGE="mwaeckerlin/php-fpm"\n')
            (root / 'nginx/Dockerfile').write_text('ARG SOURCE_FILE="latest.tar.bz2"\n')
            (root / 'docker-compose.yml').write_text('services: {}\n')
            (root / 'example/docker-compose.appapi.remote.yml').write_text(
                'services:\n  appapi-harp:\n    image: mwaeckerlin/nextcloud:appapi-harp-v1.1.15\n')
            with (root / 'example/docker-compose.yml').open('a') as output:
                output.write('  signaling:\n    image: mwaeckerlin/nextcloud:signaling-v1.1.15\n')
            (root / 'unrelated.txt').write_text('Committed unrelated contents.\n')
            environment = {'PATH': os.defpath, 'HOME': str(base / 'private-home'), 'TMPDIR': str(base),
                           'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull,
                           'GIT_TERMINAL_PROMPT': '0', 'GIT_ALLOW_PROTOCOL': 'file',
                           'BASE_BRANCH': 'new', 'START_VERSION': first[1], 'END_VERSION': last[1]}
            def local_git(directory, *arguments):
                observed = subprocess.run(['git', '-C', str(directory), *arguments], env=environment,
                                          capture_output=True, text=True, timeout=15)
                self.assertEqual(observed.returncode, 0, observed.stdout + observed.stderr)
                return observed.stdout.strip()
            local_git(base, 'init', '--bare', '--initial-branch=new', str(remote))
            local_git(root, 'init', '--initial-branch=new')
            for key, value in (('user.name', 'Synthetic branch fixture'), ('user.email', 'fixture@example.test'),
                               ('commit.gpgsign', 'false'), ('core.hooksPath', str(root / 'private-empty-hooks'))):
                local_git(root, 'config', '--local', key, value)
            local_git(root, 'add', '--', 'create-branches.sh', 'scripts', 'package.json', 'example',
                      'php-fpm', 'nginx', 'docker-compose.yml', 'unrelated.txt')
            local_git(root, 'commit', '-m', 'Synthetic branch generation baseline')
            local_git(root, 'remote', 'add', 'origin', str(remote))
            self.assertEqual(local_git(root, 'remote', 'get-url', 'origin'), str(remote))
            local_git(root, 'push', '--set-upstream', 'origin', 'new')
            (root / 'unrelated.txt').write_text('Unstaged operator contents stay in the checkout.\n')
            observed = subprocess.run(['bash', str(root / 'create-branches.sh')], cwd=root, env=environment,
                                      capture_output=True, text=True, timeout=90)
            self.assertEqual(observed.returncode, 0, observed.stdout + observed.stderr)
            branches = local_git(remote, 'for-each-ref', '--format=%(refname:short)', 'refs/heads/new-*').splitlines()
            self.assertEqual(set(branches), {'new-' + str(version) for version in versions})
            components = ('nginx', 'php-fpm', 'notify-push', 'signaling', 'janus', 'coturn')
            for version in versions:
                branch = 'refs/heads/new-' + str(version)
                for path, wanted in (('example/docker-compose.yml', components),
                                     ('example/docker-compose.appapi.yml', ('appapi-harp',)),
                                     ('example/docker-compose.appapi.remote.yml', ('appapi-harp',))):
                    with self.subTest(version=version, path=path):
                        committed = local_git(remote, 'show', branch + ':' + path)
                        for component in wanted:
                            self.assertIn('mwaeckerlin/nextcloud:' + component + '-nc' + str(version) + '-v9.8.7',
                                          committed, 'The generated commit contains stale own image tags')
                        self.assertNotIn('-v1.1.15', committed)
                self.assertEqual(local_git(remote, 'show', branch + ':unrelated.txt'), 'Committed unrelated contents.')
            self.assertEqual((root / 'unrelated.txt').read_text(), 'Unstaged operator contents stay in the checkout.\n')

    def fixture(self, folder):
        root = Path(folder)
        (root / 'example').mkdir()
        (root / 'php-fpm').mkdir()
        (root / 'package.json').write_text(json.dumps({'version': '9.8.7'}))
        (root / 'php-fpm/Dockerfile').write_text('ARG SOURCE_FILE="latest.tar.bz2"\n')
        (root / 'example/docker-compose.yml').write_text(
            'services:\n'
            '  frontend:\n    image: mwaeckerlin/nextcloud:nginx-v1.1.15\n'
            '  backend:\n    image: mwaeckerlin/nextcloud:php-fpm-nc30-v1.1.15\n'
            '  push:\n    image: mwaeckerlin/nextcloud:notify-push-v1.1.15\n'
            '  media:\n    image: mwaeckerlin/nextcloud:janus-nc30-v1.1.15\n'
            '  relay:\n    image: mwaeckerlin/nextcloud:coturn-v1.1.15\n'
            '  database:\n    image: mariadb:latest\n')
        (root / 'example/docker-compose.appapi.yml').write_text(
            'services:\n  appapi-harp:\n    image: mwaeckerlin/nextcloud:appapi-harp-nc30-v1.1.15\n')
        return root

    def environment(self, root, extra=None):
        environment = dict(os.environ, HOME=str(root / 'private-home'), GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull)
        for name in ('GITHUB_SHA', 'GITHUB_REF_NAME', 'npm_config_git_tag_version'):
            environment.pop(name, None)
        environment.update(extra or {})
        return environment

    def invoke(self, root, branch=None, check=False, stage=False, environment=None):
        return subprocess.run(
            [sys.executable, str(UPDATER), '--root', str(root),
             *(['--branch', branch] if branch is not None else []),
             *(['--check'] if check else []), *(['--stage'] if stage else [])],
            env=self.environment(root, environment), capture_output=True, text=True,
            timeout=20)

    def git(self, root, *arguments, source=None):
        result = subprocess.run(['git', '-C', str(root), *arguments], input=source,
                                env=self.environment(root), capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout.strip()

    def initialize_git(self, root):
        self.git(root, 'init', '--initial-branch=new')

    def detached_checkout(self, root, tag=None):
        self.initialize_git(root)
        tree = self.git(root, 'mktree', source='')
        commit = self.git(root, '-c', 'user.name=Synthetic fixture', '-c', 'user.email=fixture@example.test',
                          'commit-tree', tree, source='Synthetic detached checkout\n')
        if tag:
            self.git(root, 'tag', tag, commit)
        self.git(root, 'checkout', '--detach', commit)
        return commit

    def verify_branch(self, branch, suffix):
        with tempfile.TemporaryDirectory(prefix='nextcloud-example-tags-') as folder:
            root = self.fixture(folder)
            path = root / 'example/docker-compose.yml'
            before = path.read_bytes()
            stale = self.invoke(root, branch, check=True)
            self.assertNotEqual(stale.returncode, 0, stale.stdout + stale.stderr)
            self.assertEqual(path.read_bytes(), before, '--check changed the example')
            changed = self.invoke(root, branch)
            self.assertEqual(changed.returncode, 0, changed.stdout + changed.stderr)
            result = path.read_text()
            for component in ['nginx', 'php-fpm', 'notify-push', 'janus', 'coturn']:
                self.assertIn('image: mwaeckerlin/nextcloud:' + component + suffix + '-v9.8.7', result)
            self.assertIn('image: mariadb:latest', result)
            self.assertIn('image: mwaeckerlin/nextcloud:appapi-harp' + suffix + '-v9.8.7',
                          (root / 'example/docker-compose.appapi.yml').read_text())
            good = self.invoke(root, branch, check=True)
            self.assertEqual(good.returncode, 0, good.stdout + good.stderr)
            stable = path.read_bytes()
            again = self.invoke(root, branch)
            self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
            self.assertEqual(path.read_bytes(), stable, 'The updater is not idempotent')
            (root / 'package.json').write_text(json.dumps({'version': '9.8.8'}))
            next_version = self.invoke(root, branch)
            self.assertEqual(next_version.returncode, 0, next_version.stdout + next_version.stderr)
            self.assertEqual(path.read_text().count('-v9.8.8'), 5)
            self.assertIn('-v9.8.8', (root / 'example/docker-compose.appapi.yml').read_text())

    def test_new_branch(self):
        self.verify_branch('new', '')

    def test_master_branch(self):
        self.verify_branch('master', '')

    def test_new_30_branch(self):
        self.verify_branch('new-30', '-nc30')

    def test_new_35_branch(self):
        self.verify_branch('new-35', '-nc35')

    def test_nc35_branch(self):
        self.verify_branch('nc35', '-nc35')

    def test_nc35_version_tag(self):
        self.verify_branch('nc35-v9.8.7', '-nc35')

    def test_rejects_invalid_version_without_changing_example(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-invalid-version-') as folder:
            root = self.fixture(folder)
            path = root / 'example/docker-compose.yml'
            original = path.read_bytes()
            (root / 'package.json').write_text(json.dumps({'version': '../../bad'}))
            result = self.invoke(root, 'new')
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('version', (result.stdout + result.stderr).lower())
            self.assertNotIn("can't open file", result.stderr)
            self.assertEqual(path.read_bytes(), original)

    def test_real_example_matches_own_version(self):
        # the branch comes from the checkout: a generated major branch such as new-34 carries the tags -nc34-v…
        result = self.invoke(ROOT, check=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_version_hook_stages_exactly_the_two_changed_own_example_files(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-stage-examples-') as folder:
            root = self.fixture(folder)
            self.initialize_git(root)
            (root / 'unrelated.txt').write_text('Keep this unrelated file outside the index.\n')
            result = self.invoke(root, 'new', stage=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(self.git(root, 'diff', '--cached', '--name-only').splitlines(),
                             ['example/docker-compose.appapi.yml', 'example/docker-compose.yml'])
            self.assertIn('-v9.8.7', self.git(root, 'show', ':example/docker-compose.yml'))

    def test_optional_remote_example_follows_branch_version_and_staging_without_changing_foreign_images(self):
        for branch, suffix in (('new', ''), ('master', ''), ('new-35', '-nc35')):
            with self.subTest(branch=branch), tempfile.TemporaryDirectory(prefix='nextcloud-remote-example-') as folder:
                root = self.fixture(folder)
                remote = root / 'example/docker-compose.appapi.remote.yml'
                remote.write_text('services:\n  appapi-harp:\n    image: mwaeckerlin/nextcloud:appapi-harp-v1.1.15\n'
                                  '  external-engine:\n    image: another/engine:latest\n')
                before = remote.read_bytes()
                self.initialize_git(root)
                stale = self.invoke(root, branch, check=True, stage=True)
                self.assertNotEqual(stale.returncode, 0, stale.stdout + stale.stderr)
                self.assertEqual(remote.read_bytes(), before)
                self.assertEqual(self.git(root, 'diff', '--cached', '--name-only'), '')
                updated = self.invoke(root, branch, stage=True)
                self.assertEqual(updated.returncode, 0, updated.stdout + updated.stderr)
                self.assertIn('mwaeckerlin/nextcloud:appapi-harp' + suffix + '-v9.8.7', remote.read_text())
                self.assertIn('another/engine:latest', remote.read_text())
                self.assertEqual(self.git(root, 'diff', '--cached', '--name-only').splitlines(),
                                 ['example/docker-compose.appapi.remote.yml', 'example/docker-compose.appapi.yml',
                                  'example/docker-compose.yml'])
                stable = remote.read_bytes()
                verified = self.invoke(root, branch, check=True)
                self.assertEqual(verified.returncode, 0, verified.stdout + verified.stderr)
                self.assertEqual(remote.read_bytes(), stable)
                (root / 'package.json').write_text(json.dumps({'version': '9.8.8'}))
                bumped = self.invoke(root, branch, stage=True)
                self.assertEqual(bumped.returncode, 0, bumped.stdout + bumped.stderr)
                committed = self.git(root, 'show', ':example/docker-compose.appapi.remote.yml')
                self.assertIn('mwaeckerlin/nextcloud:appapi-harp' + suffix + '-v9.8.8', committed)
                self.assertIn('another/engine:latest', committed)

    def test_no_git_tag_version_updates_examples_without_staging(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-stage-disabled-') as folder:
            root = self.fixture(folder)
            self.initialize_git(root)
            result = self.invoke(root, 'new', stage=True, environment={'npm_config_git_tag_version': 'false'})
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(self.git(root, 'diff', '--cached', '--name-only'), '')
            self.assertIn('-v9.8.7', (root / 'example/docker-compose.yml').read_text())

    def test_check_with_stage_keeps_files_and_git_index_unchanged(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-stage-readonly-') as folder:
            root = self.fixture(folder)
            self.initialize_git(root)
            before = (root / 'example/docker-compose.yml').read_bytes()
            result = self.invoke(root, 'new', check=True, stage=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual((root / 'example/docker-compose.yml').read_bytes(), before)
            self.assertEqual(self.git(root, 'diff', '--cached', '--name-only'), '')

    def test_detached_nextcloud_version_tag_retains_its_major_line(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-detached-major-') as folder:
            root = self.fixture(folder)
            self.detached_checkout(root, 'nc35-v9.8.7')
            result = self.invoke(root)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn('nginx-nc35-v9.8.7', (root / 'example/docker-compose.yml').read_text())

    def test_detached_project_version_tag_has_no_nextcloud_suffix(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-detached-version-') as folder:
            root = self.fixture(folder)
            (root / 'php-fpm/Dockerfile').write_text('ARG SOURCE_FILE="latest-35.tar.bz2"\n')
            self.detached_checkout(root, 'v9.8.7')
            result = self.invoke(root)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn('nginx-v9.8.7', (root / 'example/docker-compose.yml').read_text())
            self.assertNotIn('nginx-nc', (root / 'example/docker-compose.yml').read_text())

    def test_ci_ref_is_used_only_when_its_sha_matches_the_detached_checkout(self):
        for matches, wanted in ((True, 'nc35'), (False, 'nc30')):
            with self.subTest(matches=matches), tempfile.TemporaryDirectory(prefix='nextcloud-detached-ci-') as folder:
                root = self.fixture(folder)
                commit = self.detached_checkout(root, 'nc30-v9.8.7')
                result = self.invoke(root, environment={'GITHUB_SHA': commit if matches else '0' * 40,
                                                        'GITHUB_REF_NAME': 'nc35-v9.8.7'})
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn('nginx-' + wanted + '-v9.8.7', (root / 'example/docker-compose.yml').read_text())

    def test_detached_checkout_uses_an_unambiguous_nextcloud_ref(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-detached-ref-') as folder:
            root = self.fixture(folder)
            commit = self.detached_checkout(root)
            self.git(root, 'update-ref', 'refs/remotes/origin/new-35', commit)
            result = self.invoke(root)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn('nginx-nc35-v9.8.7', (root / 'example/docker-compose.yml').read_text())

    def test_feature_branch_uses_the_actual_nextcloud_source_line(self):
        for source, suffix in (('latest.tar.bz2', ''), ('latest-35.tar.bz2', '-nc35')):
            with self.subTest(source=source), tempfile.TemporaryDirectory(prefix='nextcloud-feature-line-') as folder:
                root = self.fixture(folder)
                (root / 'php-fpm/Dockerfile').write_text('ARG SOURCE_FILE="' + source + '"\n')
                result = self.invoke(root, 'feature/backend')
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn('nginx' + suffix + '-v9.8.7', (root / 'example/docker-compose.yml').read_text())

    def test_external_example_file_symlink_is_refused_without_modifying_its_target(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-example-link-') as folder:
            root = Path(folder) / 'repository'
            root.mkdir()
            self.fixture(root)
            path = root / 'example/docker-compose.yml'
            outside = Path(folder) / 'external.yml'
            path.rename(outside)
            before = outside.read_bytes()
            path.symlink_to(outside)
            result = self.invoke(root, 'new')
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(outside.read_bytes(), before)
            self.assertTrue(path.is_symlink())

    def test_external_example_directory_symlink_is_refused_without_modifying_its_targets(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-example-directory-link-') as folder:
            root = Path(folder) / 'repository'
            root.mkdir()
            self.fixture(root)
            outside = Path(folder) / 'external-example'
            (root / 'example').rename(outside)
            before = {path.name: path.read_bytes() for path in outside.iterdir()}
            (root / 'example').symlink_to(outside, target_is_directory=True)
            result = self.invoke(root, 'new')
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual({path.name: path.read_bytes() for path in outside.iterdir()}, before)

    def locked_update(self, root, change_inputs=False):
        descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        process = subprocess.Popen([sys.executable, str(UPDATER), '--root', str(root), '--branch', 'new'],
                                   env=self.environment(root), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        finished_while_locked = False
        before = (root / 'example/docker-compose.yml').read_bytes()
        try:
            try:
                process.communicate(timeout=0.2)
                finished_while_locked = True
            except subprocess.TimeoutExpired:
                pass
            unchanged_while_locked = (root / 'example/docker-compose.yml').read_bytes() == before
            if change_inputs:
                (root / 'package.json').write_text(json.dumps({'version': '9.8.8'}))
                with (root / 'example/docker-compose.yml').open('a') as output:
                    output.write('# Concurrent operator change remains present.\n')
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)
            stdout, stderr = process.communicate(timeout=20)
        self.assertFalse(finished_while_locked, stdout + stderr)
        self.assertTrue(unchanged_while_locked, 'The updater wrote while another caller held the directory inode')
        self.assertEqual(process.returncode, 0, stdout + stderr)

    def test_concurrent_updater_waits_on_the_same_directory_inode_before_reading(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-updater-lock-') as folder:
            self.locked_update(self.fixture(folder))

    def test_concurrent_input_change_is_read_after_the_lock_and_preserved(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-updater-preserve-') as folder:
            root = self.fixture(folder)
            self.locked_update(root, change_inputs=True)
            content = (root / 'example/docker-compose.yml').read_text()
            self.assertIn('-v9.8.8', content)
            self.assertIn('# Concurrent operator change remains present.', content)
            self.assertIn('-v9.8.8', (root / 'example/docker-compose.appapi.yml').read_text())

    def test_npm_version_commits_the_updated_examples_with_the_package(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-npm-version-') as folder:
            root = self.fixture(folder)
            (root / 'example/docker-compose.appapi.remote.yml').write_text(
                'services:\n  appapi-harp:\n    image: mwaeckerlin/nextcloud:appapi-harp-v1.1.15\n')
            scripts = json.loads((ROOT / 'package.json').read_text())['scripts']
            package = {'name': 'nextcloud-version-fixture', 'private': True, 'version': '9.8.7',
                       'scripts': {name: scripts[name] for name in ('version', 'sync:examples')}}
            (root / 'package.json').write_text(json.dumps(package, indent=2) + '\n')
            (root / 'scripts').mkdir()
            (root / 'scripts/sync-example-images.py').write_bytes(UPDATER.read_bytes())
            synchronized = self.invoke(root, 'new')
            self.assertEqual(synchronized.returncode, 0, synchronized.stdout + synchronized.stderr)
            sentinel = b'This unrelated tracked file must remain unchanged.\n'
            (root / 'unrelated.txt').write_bytes(sentinel)
            self.initialize_git(root)
            hooks = root / 'private-empty-hooks'
            hooks.mkdir()
            for key, value in (('user.name', 'Synthetic version fixture'), ('user.email', 'fixture@example.test'),
                               ('commit.gpgsign', 'false'), ('tag.gpgsign', 'false'), ('core.hooksPath', str(hooks))):
                self.git(root, 'config', '--local', key, value)
            self.git(root, 'add', '--', 'package.json', 'example', 'scripts', 'php-fpm', 'unrelated.txt')
            tree = self.git(root, 'write-tree')
            original = self.git(root, 'commit-tree', tree, source='Synthetic npm version baseline\n')
            self.git(root, 'update-ref', 'refs/heads/new', original)
            environment = self.environment(root, {
                'npm_config_offline': 'true', 'npm_config_audit': 'false', 'npm_config_fund': 'false',
                'npm_config_update_notifier': 'false', 'npm_config_commit_hooks': 'false',
                'npm_config_sign_git_tag': 'false', 'npm_config_git_tag_version': 'true'})
            observed = subprocess.run(['npm', 'version', 'patch', '--commit-hooks=false', '--sign-git-tag=false'],
                                      cwd=root, env=environment, capture_output=True, text=True, timeout=60)
            self.assertEqual(observed.returncode, 0, observed.stdout + observed.stderr)
            self.assertNotEqual(self.git(root, 'rev-parse', 'HEAD'), original)
            committed_package = json.loads(self.git(root, 'show', 'HEAD:package.json'))
            self.assertEqual(committed_package['version'], '9.8.8')
            for path in ('example/docker-compose.yml', 'example/docker-compose.appapi.yml',
                         'example/docker-compose.appapi.remote.yml'):
                committed = self.git(root, 'show', 'HEAD:' + path)
                self.assertIn('-v9.8.8', committed, path + ' is absent from the npm version commit')
                self.assertNotIn('-v9.8.7', committed)
            self.assertEqual((root / 'unrelated.txt').read_bytes(), sentinel)
            self.assertEqual(self.git(root, 'show', 'HEAD:unrelated.txt').encode(), sentinel.rstrip(b'\n'))
            self.assertEqual(self.git(root, 'diff', '--name-only'), '')
            self.assertEqual(self.git(root, 'diff', '--cached', '--name-only'), '')


if __name__ == '__main__':
    from regression import unittest_main
    unittest_main('example-tags', sys.modules[__name__])
