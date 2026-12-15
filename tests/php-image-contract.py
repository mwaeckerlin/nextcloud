#!/usr/bin/env python3
"""The PHP image of the php-fpm image lies within the PHP range of the Nextcloud release it contains."""
import bz2
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'scripts/php-image.py'
DEFINITION_INPUTS = {
    '*': ('scripts/php-image.py',),
    'test_the_wiring_hands_the_image_to_the_build_and_no_branch_pins_it': (
        'scripts/php-image.py', 'php-fpm/docker-compose.yml', 'php-fpm/Dockerfile', '.github/workflows/docker.yml',
        'create-branches.sh'),
    'test_the_build_script_gives_the_derived_image_to_the_compose_build': (
        'scripts/php-image.py', 'scripts/build-images.py')}
# lib/versioncheck.php of Nextcloud server master, as GitHub serves it on 2026-12-03
REAL_VERSIONCHECK = """<?php

declare(strict_types=1);
/**
 * SPDX-FileCopyrightText: 2017 Nextcloud GmbH and Nextcloud contributors
 * SPDX-License-Identifier: AGPL-3.0-or-later
 */
// Show warning if a PHP version below 8.3 is used,
if (PHP_VERSION_ID < 80300) {
	http_response_code(500);
	echo 'This version of Nextcloud requires at least PHP 8.3<br/>';
	exit(1);
}

// Show warning if >= PHP 8.7 is used as Nextcloud is not compatible with >= PHP 8.7 for now
if (PHP_VERSION_ID >= 80700) {
	http_response_code(500);
	echo 'This version of Nextcloud is not compatible with PHP>=8.7.<br/>';
	exit(1);
}
"""
DOCKERFILE = 'ARG SOURCE_FILE="latest.tar.bz2"\nARG PHP_FPM_IMAGE="mwaeckerlin/php-fpm"\nFROM ${PHP_FPM_IMAGE}\n'


def versioncheck(lowest, refused=None):
    """The file lib/versioncheck.php of a release with the given bounds as PHP_VERSION_IDs."""
    text = '<?php\nif (PHP_VERSION_ID < %d) {\n\texit(1);\n}\n' % lowest
    if refused is not None:
        text += 'if (PHP_VERSION_ID >= %d) {\n\techo \'not compatible with PHP>=%d.%d\';\n\texit(1);\n}\n' % (
            refused, refused // 10000, refused % 10000 // 100)
    return text


def archive(path, text):
    """A release archive: the large directory first, as in a real one, then the file."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode='w') as tar:
        for name, data in (('nextcloud/3rdparty/vendor.php', b'<?php // vendor'),
                           ('nextcloud/lib/versioncheck.php', text.encode()), ('nextcloud/version.php', b'<?php')):
            member = tarfile.TarInfo(name)
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
    Path(path).write_bytes(bz2.compress(buffer.getvalue()))


def docker_stand_in(folder, published, failing=''):
    """A `docker` that answers `manifest inspect` for the published tags and records its calls."""
    path = Path(folder) / 'docker'
    path.write_text(f'''#!{sys.executable}
import sys
published = {published!r}
failing = {failing!r}
with open({str(Path(folder) / 'calls')!r}, 'a') as log:
    log.write(' '.join(sys.argv[1:]) + '\\n')
if sys.argv[1:3] != ['manifest', 'inspect']:
    sys.exit('unexpected call')
if failing and sys.argv[3] == failing:
    sys.exit('denied: requested access to the resource is denied')
if sys.argv[3] in published:
    print('{{}}')
else:
    sys.exit('no such manifest: ' + sys.argv[3])
''')
    path.chmod(0o755)
    return str(path)


def chosen(lowest, refused, published, dockerfile=DOCKERFILE, failing=''):
    """Runs the script through its command line against a synthetic release; returns (status, output, calls)."""
    with tempfile.TemporaryDirectory(prefix='php-image-') as folder:
        folder = Path(folder)
        archive(folder / 'release.tar.bz2', versioncheck(lowest, refused))
        (folder / 'Dockerfile').write_text(dockerfile)
        docker = docker_stand_in(folder, ['mwaeckerlin/php-fpm:' + tag for tag in published], 'mwaeckerlin/php-fpm:' + failing if failing else '')
        run = subprocess.run([sys.executable, str(SCRIPT), '--dockerfile', str(folder / 'Dockerfile'),
                              '--source', str(folder / 'release.tar.bz2'), '--docker', docker],
                             capture_output=True, text=True, timeout=60)
        calls = (folder / 'calls').read_text().splitlines() if (folder / 'calls').exists() else []
        return run.returncode, run.stdout.strip(), calls, run.stderr


class PhpImage(unittest.TestCase):
    def test_the_newest_published_php_below_the_first_refused_one_is_chosen(self):
        status, output, calls, error = chosen(80300, 80600, ['8.3', '8.4', '8.5', '8.6'])
        self.assertEqual((status, output), (0, 'PHP_FPM_IMAGE=mwaeckerlin/php-fpm:8.5'), error)
        self.assertEqual(calls, ['manifest inspect mwaeckerlin/php-fpm:8.5'], 'the newest tag in range is the first one looked up')

    def test_the_build_moves_to_a_newer_php_as_soon_as_the_release_accepts_it(self):
        status, output, _, error = chosen(80300, 80700, ['8.3', '8.4', '8.5', '8.6'])
        self.assertEqual((status, output), (0, 'PHP_FPM_IMAGE=mwaeckerlin/php-fpm:8.6'), error)

    def test_a_tag_that_is_not_published_is_skipped(self):
        status, output, calls, error = chosen(80300, 80600, ['8.3', '8.4'])
        self.assertEqual((status, output), (0, 'PHP_FPM_IMAGE=mwaeckerlin/php-fpm:8.4'), error)
        self.assertEqual(calls, ['manifest inspect mwaeckerlin/php-fpm:8.5', 'manifest inspect mwaeckerlin/php-fpm:8.4'])

    def test_no_published_tag_in_the_range_fails_and_names_the_range(self):
        status, output, _, error = chosen(80300, 80600, ['8.6', '8.2'])
        self.assertEqual((status, output), (1, ''))
        self.assertIn('no published tag from PHP 8.3 to 8.6', error)

    def test_a_release_without_an_upper_bound_takes_the_current_php(self):
        status, output, calls, error = chosen(80300, None, [])
        self.assertEqual((status, output, calls), (0, 'PHP_FPM_IMAGE=mwaeckerlin/php-fpm', []), error)

    def test_a_pinned_dockerfile_keeps_its_pin_and_looks_nothing_up(self):
        pinned = DOCKERFILE.replace('"mwaeckerlin/php-fpm"', '"mwaeckerlin/php-fpm:8.4"')
        status, output, calls, error = chosen(80300, 80600, ['8.5'], dockerfile=pinned)
        self.assertEqual((status, output, calls), (0, '', []), error)

    def test_a_lookup_that_fails_for_another_reason_than_a_missing_tag_fails(self):
        status, output, _, error = chosen(80300, 80600, ['8.4'], failing='8.5')
        self.assertEqual((status, output), (1, ''))
        self.assertIn('mwaeckerlin/php-fpm:8.5 cannot be looked up: denied', error)

    def test_every_chosen_php_lies_within_the_range_of_its_release(self):
        ranges = ((80100, 80400), (80200, 80500), (80300, 80600), (80300, 80700), (80400, 80700), (80200, 90000))
        available = [f'8.{minor}' for minor in range(0, 10)]
        for lowest, refused in ranges:
            for missing in ((), ('8.5',), ('8.4', '8.5')):
                with self.subTest(lowest=lowest, refused=refused, missing=missing):
                    published = [tag for tag in available if tag not in missing]
                    status, output, _, error = chosen(lowest, refused, published)
                    wanted = [tag for tag in published
                              if lowest <= int(tag.split('.')[0]) * 10000 + int(tag.split('.')[1]) * 100 < refused]
                    if not wanted:
                        self.assertEqual(status, 1, output)
                        continue
                    self.assertEqual(status, 0, error)
                    tag = re.fullmatch(r'PHP_FPM_IMAGE=mwaeckerlin/php-fpm:(\d+)\.(\d+)', output)
                    self.assertIsNotNone(tag, output)
                    identifier = int(tag[1]) * 10000 + int(tag[2]) * 100
                    self.assertTrue(lowest <= identifier < refused, f'{output} is outside {lowest} to {refused}')
                    self.assertEqual(f'{tag[1]}.{tag[2]}', max(wanted, key=lambda t: tuple(map(int, t.split('.')))),
                                     'a newer published tag in range exists')

    def test_the_wiring_hands_the_image_to_the_build_and_no_branch_pins_it(self):
        compose = (ROOT / 'php-fpm/docker-compose.yml').read_text()
        # a mapping with no value: the argument comes from the environment and is not passed where it is unset;
        # the list form `- PHP_FPM_IMAGE` fails in the fixture that rewrites the rendered configuration
        self.assertRegex(compose, r'args:\s*\n\s*PHP_FPM_IMAGE:\s*\n', 'the compose file takes the build argument from the environment')
        dockerfile = (ROOT / 'php-fpm/Dockerfile').read_text()
        self.assertEqual(re.search(r'^ARG PHP_FPM_IMAGE="([^"]*)"$', dockerfile, re.MULTILINE)[1], 'mwaeckerlin/php-fpm',
                         'the Dockerfile of the base branch carries no pin')
        caller = (ROOT / '.github/workflows/docker.yml').read_text()
        self.assertIn('pre-build: test ! -f scripts/php-image.py || python3 scripts/php-image.py >> "$GITHUB_ENV"', caller)
        branches = (ROOT / 'create-branches.sh').read_text()
        # every generated line builds on the PHP that scripts/php-image.py derives from its release
        self.assertNotIn('PHP_FPM_IMAGE', branches, 'the branch generator pins no PHP image')
        self.assertIn('ARG SOURCE_FILE=', branches)

    def test_the_real_versioncheck_of_nextcloud_gives_its_range(self):
        import importlib.util
        specification = importlib.util.spec_from_file_location('php_image', SCRIPT)
        module = importlib.util.module_from_spec(specification)
        specification.loader.exec_module(module)
        self.assertEqual(module.php_range(REAL_VERSIONCHECK), ((8, 3), (8, 7)))
        self.assertEqual(module.php_range('if (PHP_VERSION_ID <= 80199) {} if (PHP_VERSION_ID > 80399) {}'), ((8, 2), (8, 4)))
        self.assertEqual(module.php_range('if (PHP_VERSION_ID < 100000) {} if (PHP_VERSION_ID >= 110000) {}'), ((10, 0), (11, 0)))
        with self.assertRaises(ValueError):
            module.php_range("if (version_compare(PHP_VERSION, '8.3.0', '<')) {}")

    def test_the_build_script_gives_the_compose_build_the_derived_image(self):
        import importlib.util
        specification = importlib.util.spec_from_file_location('build_images', ROOT / 'scripts/build-images.py')
        module = importlib.util.module_from_spec(specification)
        specification.loader.exec_module(module)
        stand_ins = {'derived': "print('PHP_FPM_IMAGE=mwaeckerlin/php-fpm:8.5')",
                     'pinned': "pass", 'failing': "import sys\nsys.exit('no published tag')"}
        previous = os.environ.pop('PHP_FPM_IMAGE', None)
        try:
            with tempfile.TemporaryDirectory(prefix='php-image-build-') as folder:
                root = Path(folder)
                (root / 'scripts').mkdir()
                (root / 'php-fpm').mkdir()
                (root / 'php-fpm/Dockerfile').write_text(DOCKERFILE)
                self.assertIsNone(module.php_image(root), 'without the script and the variable nothing is derived')
                for name, expected in (('derived', 'mwaeckerlin/php-fpm:8.5'), ('pinned', None)):
                    (root / 'scripts/php-image.py').write_text(stand_ins[name] + '\n')
                    self.assertEqual(module.php_image(root), expected, name)
                (root / 'scripts/php-image.py').write_text(stand_ins['failing'] + '\n')
                with self.assertRaisesRegex(RuntimeError, r'(?s)cannot be chosen.*no published tag'):
                    module.php_image(root)
                os.environ['PHP_FPM_IMAGE'] = 'mwaeckerlin/php-fpm:8.4'
                self.assertEqual(module.php_image(root), 'mwaeckerlin/php-fpm:8.4', 'the exported value of the caller wins')
        finally:
            os.environ.pop('PHP_FPM_IMAGE', None)
            if previous is not None:
                os.environ['PHP_FPM_IMAGE'] = previous
        source = (ROOT / 'scripts/build-images.py').read_text()
        self.assertIn("environment['PHP_FPM_IMAGE'] = image", source, 'the derived value reaches the compose build')


if __name__ == '__main__':
    from regression import unittest_main
    unittest_main('php-image', sys.modules[__name__])
