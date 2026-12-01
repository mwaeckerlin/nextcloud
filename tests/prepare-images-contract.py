"""Exercise browser fixture preparation without reaching the shared Docker daemon."""
import hashlib
import json
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
DEFINITION_INPUTS = ('tests/prepare_images.py', 'tests/checkout_images.py', 'tests/office_runtime.py')


def private_tags(root):
    """The browser and media tags a checkout at `root` builds: the product name, the role and the path hash."""
    owner = hashlib.sha256(str(Path(root).resolve()).encode()).hexdigest()[:8]
    return ('mwaeckerlin/nextcloud:office-test-' + owner, 'mwaeckerlin/nextcloud:talk-media-test-' + owner)
FAKE = '''#!/usr/bin/env python3
import hashlib
import json
import os
from pathlib import Path
import sys
ROOT = Path(__file__).resolve().parent
args = sys.argv[1:]
path = ROOT / 'images.json'
images = json.loads(path.read_text()) if path.exists() else {}
if args[:2] == ['image', 'inspect']:
    if args[-1] not in images:
        print('Error: No such image: ' + args[-1], file=sys.stderr)
        sys.exit(1)
    print(images[args[-1]])
elif args[0] == 'compose' and 'build' in args:
    with (ROOT / 'build-commands.jsonl').open('a') as output:
        output.write(json.dumps(args) + '\\n')
    target = os.environ['NEXTCLOUD_TEST_BROWSER_IMAGE' if args[-1] == 'office-browser' else 'NEXTCLOUD_TEST_MEDIA_IMAGE']
    with (ROOT / 'builds.log').open('a') as output:
        output.write(target + '\\n')
    generation = len((ROOT / 'builds.log').read_text().splitlines())
    images[target] = 'sha256:' + hashlib.sha256((target + str(generation)).encode()).hexdigest()
    path.write_text(json.dumps(images))
else:
    print('Unexpected recording Docker request', file=sys.stderr)
    sys.exit(8)
'''


class RuntimeImagePreparation(unittest.TestCase):
    def verify_office_consumer(self, root, record):
        import media_runtime
        import prepare_images
        import regression
        source = regression.inside_root(ROOT / 'tests/office_runtime.py', ROOT)
        spec = importlib.util.spec_from_file_location('prepared_office_consumer', source)
        module = importlib.util.module_from_spec(spec)
        exec(compile(source.read_bytes(), str(source), 'exec'), module.__dict__)
        fixture = object.__new__(module.OfficeFixture)
        # the record belongs to the copy of the checkout, whose path hash names its tags
        fixture.image = private_tags(root)[0]
        identity = record['components']['browser']['image']
        calls = []

        def docker(*arguments):
            calls.append(arguments)
            self.assertEqual(arguments, ('image', 'inspect', '--format', '{{.Id}}', fixture.image))
            return identity

        fixture.docker = docker
        with patch.object(module, 'ROOT', root), patch.object(media_runtime, 'ROOT', root), patch.object(prepare_images, 'ROOT', root):
            self.assertEqual(fixture.verify_image(), identity)
            self.assertEqual(len(calls), 1)
            path = root / '.test-results/runtime-images.json'
            for changed in ('source', 'pull', 'component-image', 'active-image'):
                invalid = json.loads(json.dumps(record))
                if changed in ('source', 'pull'):
                    invalid['components']['browser']['definition'][changed] = 'different' if changed == 'source' else False
                elif changed == 'component-image':
                    invalid['components']['browser']['image'] = 'sha256:another-image'
                else:
                    invalid['images'][fixture.image] = 'sha256:another-image'
                path.write_text(json.dumps(invalid))
                with self.assertRaisesRegex(AssertionError, 'current preparation record'):
                    fixture.verify_image()
            path.write_text(json.dumps(record))

    def test_read_only_check_rejects_stale_active_mapping_without_rewriting(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-runtime-stale-active-') as folder:
            root, fake = self.fixture(folder)
            prepared = self.invoke(root, fake)
            self.assertEqual(prepared.returncode, 0, prepared.stdout + prepared.stderr)
            record_path = root / '.test-results/runtime-images.json'
            record = json.loads(record_path.read_text())
            stale = 'mwaeckerlin/nextcloud:appapi-vm-test-' + 'b' * 12
            record['images'][stale] = 'sha256:' + 'b' * 64
            before = json.dumps(record).encode()
            record_path.write_bytes(before)
            checked = self.invoke(root, fake, '--check')
            self.assertNotEqual(checked.returncode, 0, checked.stdout + checked.stderr)
            self.assertIn('active runtime image', checked.stderr.lower())
            self.assertEqual(record_path.read_bytes(), before)
            corrected = self.invoke(root, fake)
            self.assertEqual(corrected.returncode, 0, corrected.stdout + corrected.stderr)
            current = json.loads(record_path.read_text())
            self.assertEqual(set(current['images']),
                             set(private_tags(root)))
            self.assertEqual(current['components'], record['components'])

    def test_vm_guest_stages_run_no_command_of_the_guest_architecture(self):
        # A RUN inside a stage of the guest platform needs emulation on a host of
        # another architecture and fails there with an exec format error.
        guest_stage = False
        runs = []
        for line in (ROOT / 'tests/appapi/Dockerfile.vm').read_text().splitlines():
            if line.startswith('FROM '):
                guest_stage = '--platform=${GUEST_PLATFORM}' in line
            elif guest_stage and line.startswith('RUN '):
                runs.append(line)
        self.assertEqual(runs, [])

    def test_vm_replacement_retains_only_current_active_images_and_historical_evidence(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-runtime-vm-replacement-') as folder:
            root, fake = self.fixture(folder)
            browser = self.invoke(root, fake)
            self.assertEqual(browser.returncode, 0, browser.stdout + browser.stderr)
            docker = root / 'docker'
            docker.write_text(FAKE)
            docker.chmod(0o755)
            appapi = root / 'tests/appapi'
            appapi.mkdir()
            source = appapi / 'Dockerfile.vm'
            source.write_text('FROM synthetic-original-guest\n')
            (root / 'tests/appapi_runtime.py').write_text('''import json
from pathlib import Path
def prepare_images(options):
    root = Path(__file__).resolve().parent.parent
    return json.loads((root / 'appapi-counterparts.json').read_text())
''')
            observer = 'mwaeckerlin/nextcloud:appapi-observer-test-' + 'a' * 12
            old_vm = 'mwaeckerlin/nextcloud:appapi-vm-test-' + 'b' * 12
            new_vm = 'mwaeckerlin/nextcloud:appapi-vm-test-' + 'c' * 12
            catalog_path = root / 'images.json'
            catalog = json.loads(catalog_path.read_text())
            catalog.update({
                'mwaeckerlin/nextcloud:appapi-harp': 'sha256:' + 'd' * 64,
                observer: 'sha256:' + 'a' * 64,
                old_vm: 'sha256:' + 'b' * 64,
                new_vm: 'sha256:' + 'c' * 64,
            })
            catalog_path.write_text(json.dumps(catalog))
            counterparts = root / 'appapi-counterparts.json'
            counterparts.write_text(json.dumps({'observer': observer, 'vm': old_vm}))
            journal = root / '.test-results/retained-runtime.json'
            historical = json.dumps({'passed': {'appapi.runtime.private-engine': {
                'images': {old_vm: catalog[old_vm]}, 'observation': 'earlier actual runtime'}}}).encode()
            journal.write_bytes(historical)

            def prepare(*extra):
                environment = dict(os.environ, PATH=str(root) + os.pathsep + os.environ.get('PATH', os.defpath))
                return subprocess.run([sys.executable, str(root / 'tests/prepare_images.py'),
                                       '--only', 'appapi', '--journal', str(journal), *extra],
                                      env=environment, capture_output=True, text=True, timeout=30)

            original = prepare()
            self.assertEqual(original.returncode, 0, original.stdout + original.stderr)
            record_path = root / '.test-results/runtime-images.json'
            previous = json.loads(record_path.read_text())
            self.assertEqual(len(previous['images']), 4)
            self.assertIn(old_vm, previous['images'])
            source.write_text('FROM synthetic-replaced-guest\n')
            counterparts.write_text(json.dumps({'observer': observer, 'vm': new_vm}))
            replaced = prepare()
            self.assertEqual(replaced.returncode, 0, replaced.stdout + replaced.stderr)
            current = json.loads(record_path.read_text())
            expected = {**{name: catalog[name] for name in private_tags(root)},
                        observer: catalog[observer], new_vm: catalog[new_vm]}
            self.assertEqual(current['images'], expected)
            self.assertEqual(current['components']['appapi']['images'],
                             {observer: catalog[observer], new_vm: catalog[new_vm]})
            for component in ('browser', 'media'):
                self.assertEqual(current['components'][component], previous['components'][component])
            self.assertEqual(journal.read_bytes(), historical)
            self.assertEqual(json.loads(catalog_path.read_text())[old_vm], catalog[old_vm])
            checked = prepare('--check')
            self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
            self.assertIn('Runtime images verified: 4', checked.stdout)

    def fixture(self, folder):
        root = Path(folder)
        (root / 'tests').mkdir()
        shutil.copy2(ROOT / 'tests/prepare_images.py', root / 'tests/prepare_images.py')
        shutil.copy2(ROOT / 'tests/checkout_images.py', root / 'tests/checkout_images.py')
        for name in ['office', 'talk-media']:
            directory = root / 'tests/e2e' / name
            directory.mkdir(parents=True)
            (directory / 'Dockerfile').write_text('FROM mwaeckerlin/scratch\n')
            (directory / 'worker.py').write_text('print("fixture")\n')
            (directory / 'docker-compose.yml').write_text('services: {}\n')
        (root / 'tests/e2e/docker-compose.office.yml').write_text('services: {}\n')
        (root / 'docker-compose.yml').write_text('services: {}\n')
        (root / '.env.sample').write_text('HOST=cloud.example.test\n')
        fake = root / 'docker-fixture'
        fake.write_text(FAKE)
        fake.chmod(0o755)
        return root, fake

    def invoke(self, root, fake, *arguments):
        return subprocess.run([sys.executable, str(root / 'tests/prepare_images.py'),
                               '--docker', str(fake), '--only', 'browser', '--only', 'media', *arguments],
                              capture_output=True, text=True, timeout=30)

    def test_builds_browser_then_media_once_and_reuses_the_same_inputs(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-runtime-preparation-') as folder:
            root, fake = self.fixture(folder)
            prepared = self.invoke(root, fake)
            self.assertEqual(prepared.returncode, 0, prepared.stdout + prepared.stderr)
            expected = list(private_tags(root))
            self.assertEqual((root / 'builds.log').read_text().splitlines(), expected)
            commands = [json.loads(line) for line in (root / 'build-commands.jsonl').read_text().splitlines()]
            self.assertEqual(commands[0][commands[0].index('build'):], ['build', '--pull', 'office-browser'])
            self.assertEqual(commands[1][commands[1].index('build'):], ['build', 'talk-media-browser'])
            self.assertTrue(all('--no-cache' not in command for command in commands))
            record_path = root / '.test-results/runtime-images.json'
            initial = json.loads(record_path.read_text())
            self.assertTrue(initial['components']['browser']['definition']['pull'])
            self.assertEqual(initial['components']['media']['definition']['browser'],
                             initial['images'][expected[0]])
            historical = json.loads(record_path.read_text())
            historical['components']['browser']['definition'].pop('pull', None)
            record_path.write_text(json.dumps(historical))
            migrated = self.invoke(root, fake)
            self.assertEqual(migrated.returncode, 0, migrated.stdout + migrated.stderr)
            self.assertEqual((root / 'builds.log').read_text().splitlines(), expected * 2)
            commands = [json.loads(line) for line in (root / 'build-commands.jsonl').read_text().splitlines()]
            self.assertEqual(commands[2][commands[2].index('build'):], ['build', '--pull', 'office-browser'])
            self.assertEqual(commands[3][commands[3].index('build'):], ['build', 'talk-media-browser'])
            migrated_record = json.loads(record_path.read_text())
            self.assertNotEqual(migrated_record['images'][expected[0]], initial['images'][expected[0]])
            self.assertEqual(migrated_record['components']['media']['definition']['browser'],
                             migrated_record['images'][expected[0]])
            repeated = self.invoke(root, fake)
            self.assertEqual(repeated.returncode, 0, repeated.stdout + repeated.stderr)
            self.assertEqual((root / 'builds.log').read_text().splitlines(), expected * 2)
            checked = self.invoke(root, fake, '--check')
            self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
            record = json.loads((root / '.test-results/runtime-images.json').read_text())
            self.assertEqual(set(record['images']), set(expected))
            self.assertEqual(record, migrated_record)
            self.verify_office_consumer(root, record)

    def test_changed_worker_rebuilds_only_its_image(self):
        with tempfile.TemporaryDirectory(prefix='nextcloud-runtime-inputs-') as folder:
            root, fake = self.fixture(folder)
            prepared = self.invoke(root, fake)
            self.assertEqual(prepared.returncode, 0, prepared.stdout + prepared.stderr)
            (root / 'tests/e2e/talk-media/worker.py').write_text('print("changed fixture")\n')
            stale = self.invoke(root, fake, '--check')
            self.assertNotEqual(stale.returncode, 0)
            updated = self.invoke(root, fake)
            self.assertEqual(updated.returncode, 0, updated.stdout + updated.stderr)
            self.assertEqual((root / 'builds.log').read_text().splitlines(),
                             [*private_tags(root), private_tags(root)[1]])


if __name__ == '__main__':
    from regression import unittest_main
    unittest_main('prepare-images', sys.modules[__name__])
