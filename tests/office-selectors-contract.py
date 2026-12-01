"""Check the selected administration selector with the prepared browser runtime."""
import ast
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import uuid

import regression
from prepare_images import IMAGES, inspect_image
from regression_cycle import Case

TEST_ROOT = Path(__file__).resolve().parent.parent
ROOT = TEST_ROOT
DEFINITION_INPUTS = ('tests/e2e/office/admin_pages_test.py', 'tests/office-selectors-contract.py', 'tests/office-selectors-probe.py',
                     'tests/image_docker.py', 'tests/cleanup_runtime.py', 'tests/prepare_images.py')
SOURCE = 'tests/e2e/office/admin_pages_test.py'


def selected_source():
    root = ROOT.resolve()
    path = (root / SOURCE).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError('The selected administration source must remain inside its product root')
    source = path.read_bytes()
    expressions = [ast.literal_eval(node.value) for node in ast.parse(source, filename=str(path)).body
                   if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name)
                   and target.id == 'FINDINGS' for target in node.targets)]
    if len(expressions) != 1 or not isinstance(expressions[0], str):
        raise ValueError('The selected administration source must declare one literal FINDINGS expression')
    return source, expressions[0]


def prepared_runtime():
    path = TEST_ROOT / '.test-results/runtime-images.json'
    record = json.loads(path.read_text())
    image = IMAGES['browser']
    identity = record['components']['browser']['image']
    if (not identity.startswith('sha256:') or record['images'].get(image) != identity
            or inspect_image('docker', image) != identity):
        raise ValueError('The selector counterpart differs from its prepared browser image')
    return image, identity


def command(arguments, environment):
    admission = (arguments[:2] == [sys.executable, str(TEST_ROOT / 'tests/image_docker.py')]
                 and arguments[2:3] in (['run'], ['start']))
    result = subprocess.run(arguments, cwd=TEST_ROOT, env=environment, capture_output=True,
                            text=True, timeout=None if admission else 120)
    if result.returncode:
        raise RuntimeError('Office selector runtime failed: ' + result.stdout + result.stderr)
    return result.stdout.strip()


def probe():
    source, expression = selected_source()
    image, image_id = prepared_runtime()
    owner = os.environ.get('PACTA_LOCK_HOLDER_MACHINE') or 'local-office-selectors-' + uuid.uuid4().hex
    variant = 'office-selectors:' + image_id
    suffix = hashlib.sha256((owner + variant).encode()).hexdigest()[:16]
    record = TEST_ROOT / '.test-results' / ('image-resources-' + suffix + '.json')
    environment = dict(os.environ, NEXTCLOUD_TEST_OWNER=owner, NEXTCLOUD_CONTRACT_IMAGE=variant)
    helper = [sys.executable, str(TEST_ROOT / 'tests/image_docker.py')]
    identity = None
    try:
        identity = command([*helper, 'create', '--pull=never', '--network', 'none',
                            '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges:true',
                            '--memory', '1g', '--pids-limit', '256',
                            '--env', 'NEXTCLOUD_TEST_OWNER=' + owner, '--entrypoint', 'python3',
                            image, '/tmp/office-selectors-probe.py', '/tmp/office-selectors-fixture.json'], environment)
        facts = json.loads(command([*helper, 'inspect', '--format',
            '{"Image":{{json .Image}},"Labels":{{json .Config.Labels}}}', identity], environment))
        labels = facts['Labels']
        if (facts['Image'] != image_id or labels.get('claude.machine-run') != owner
                or labels.get('com.docker.compose.project') != 'nextcloud-image-' + suffix
                or Path(labels.get('com.docker.compose.project.working_dir', '')).resolve() != TEST_ROOT):
            raise ValueError('The stopped selector container differs from its recorded caller or image')
        with tempfile.TemporaryDirectory(prefix='office-selectors-', dir=TEST_ROOT / '.test-results') as folder:
            fixture = Path(folder) / 'fixture.json'
            fixture.write_text(json.dumps({'isolated': True, 'owner': owner, 'findings': expression,
                'findings_sha256': hashlib.sha256(expression.encode()).hexdigest(),
                'source_sha256': hashlib.sha256(source).hexdigest()}))
            fixture.chmod(0o644)
            command([*helper, 'cp', str(TEST_ROOT / 'tests/office-selectors-probe.py'),
                     identity + ':/tmp/office-selectors-probe.py'], environment)
            command([*helper, 'cp', str(fixture), identity + ':/tmp/office-selectors-fixture.json'], environment)
            output = command([*helper, 'start', '--attach', identity], environment)
        code = command([*helper, 'inspect', '--format', '{{.State.ExitCode}}', identity], environment)
        if code != '0' or 'Office selector DOM verified:' not in output:
            raise AssertionError('The real Chromium selector probe failed with exit ' + code + ': ' + output)
        print(output, flush=True)
        return 1, []
    finally:
        if identity and record.is_file():
            from cleanup_runtime import clean_image_record
            clean_image_record(record, owner)


def build_cases(options):
    source, expression = selected_source()
    runtime = TEST_ROOT / '.test-results/runtime-images.json'
    prepared = json.loads(runtime.read_text()).get('images', {}).get(IMAGES['browser']) if runtime.is_file() else None
    definition = json.dumps({'source': hashlib.sha256(source).hexdigest(),
        'findings': hashlib.sha256(expression.encode()).hexdigest(), 'browser': prepared,
        'helpers': {name: hashlib.sha256((TEST_ROOT / name).read_bytes()).hexdigest()
                    for name in DEFINITION_INPUTS if name != SOURCE}})

    def ready():
        image, identity = prepared_runtime()
        print('Prepared selector browser runtime verified: ' + image + ' ' + identity, flush=True)
        return 1, []

    return [Case('office-selectors.runtime', ready, definition=definition),
            Case('office-selectors.dom', probe, requires=('office-selectors.runtime',), definition=definition)]


if __name__ == '__main__':
    from regression import unittest_main
    unittest_main('office-selectors', sys.modules[__name__])
