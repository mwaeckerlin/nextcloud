#!/usr/bin/env python3
"""Run independently selectable cases with durable failure and resume records."""
import argparse
import hashlib
import importlib.util
import importlib.abc
import importlib.machinery
import inspect
import linecache
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
import stat
import uuid

ROOT = Path(__file__).resolve().parent.parent
LOADED_SOURCES = {}
_ACTUAL_MODULE_CODE = sys._getframe().f_code
_MAIN_PATH = Path(__file__).resolve()
_MAIN_BYTES = _MAIN_PATH.read_bytes()
if compile(_MAIN_BYTES, _ACTUAL_MODULE_CODE.co_filename, 'exec') != _ACTUAL_MODULE_CODE:
    raise RuntimeError('The running regression entry differs from its selected source bytes')
LOADED_SOURCES[str(_MAIN_PATH.relative_to(ROOT))] = hashlib.sha256(_MAIN_BYTES).hexdigest()
sys.modules.setdefault('regression', sys.modules[__name__])
SUITES = ('integrity', 'branch', 'log-filter', 'backend-compose', 'appapi-compose',
          'example-tags', 'php-image', 'runner', 'build', 'ownership', 'runtime-refresh', 'polling', 'prepare-images',
          'cleanup', 'appapi-binding', 'media-binding', 'office-worker', 'office-selectors', 'office-process', 'e2e-fixture', 'e2e-state', 'talk-settings', 'appapi-process', 'appapi-patch', 'image', 'appapi-runtime', 'oidc-contract', 'oidc', 'db-auth', 'startup', 'e2e')
MODULES = {'integrity': 'integrity-contract.py', 'branch': 'branch-rules.py', 'log-filter': 'e2e/known-log-errors.py',
           'backend-compose': 'backend-compose-contract.py',
           'appapi-compose': 'appapi-compose-contract.py',
           'example-tags': 'example-tags-contract.py', 'php-image': 'php-image-contract.py', 'runner': 'runner-contract.py',
           'build': 'build-contract.py', 'appapi-runtime': 'appapi_runtime.py',
           'ownership': 'ownership-contract.py', 'prepare-images': 'prepare-images-contract.py',
           'runtime-refresh': 'runtime_refresh_contract.py',
           'polling': 'polling_contract.py',
           'cleanup': 'cleanup-contract.py', 'appapi-binding': 'appapi_binding_contract.py',
           'media-binding': 'media_binding_contract.py',
           'office-worker': 'e2e/office/worker_contract.py',
           'office-selectors': 'office-selectors-contract.py',
           'office-process': 'office-process-contract.py',
           'e2e-fixture': 'e2e_fixture_contract.py',
           'e2e-state': 'e2e_state_contract.py', 'appapi-process': 'appapi_process_contract.py',
           'appapi-patch': 'appapi_patch_contract.py',
           'talk-settings': 'talk-settings-contract.py', 'turn-transport': 'e2e/talk_transport.py',
           'oidc': 'oidc_runtime.py', 'oidc-contract': 'oidc-contract.py', 'db-auth': 'db_auth_runtime.py',
           'startup': 'startup_runtime.py'}


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def inside_root(path, base=ROOT):
    resolved = Path(path).resolve()
    if not resolved.is_relative_to(base):
        raise ValueError('The test source must remain inside the project: ' + str(path))
    for part in resolved.relative_to(base).parts:
        if part in {'danger', 'secrets', '.aws', 'ansible-vault-password.txt'}:
            raise ValueError('A test source resolves to protected material')
        if part.startswith('.env') and not part.endswith(('.sample', '.example')):
            raise ValueError('A test source resolves to protected environment settings')
        if Path(part).suffix.lower() == '.key':
            raise ValueError('A test source resolves to a protected private key file')
    return resolved


def workflow_source(path):
    resolved = Path(path).resolve()
    base = next((base for base in (ROOT, checkout_images.SCRATCHPAD) if resolved.is_relative_to(base)), None)
    if base is None:
        raise ValueError('The workflow fixture must remain in the project or session scratchpad')
    return inside_root(resolved, base)


def capture(path):
    path = inside_root(path)
    content = path.read_bytes()
    relative = str(path.relative_to(ROOT))
    identity = hashlib.sha256(content).hexdigest()
    if relative in LOADED_SOURCES and LOADED_SOURCES[relative] != identity:
        raise ValueError('A selected source changed between captures: ' + relative)
    LOADED_SOURCES[relative] = identity
    linecache.cache[str(path)] = (len(content), None, content.decode('utf-8').splitlines(keepends=True), str(path))
    return path, content


class ProjectLoader(importlib.abc.Loader):
    def __init__(self, path):
        self.path = path

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        path, content = capture(self.path)
        exec(compile(content, str(path), 'exec'), module.__dict__)


class ProjectFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        spec = importlib.machinery.PathFinder.find_spec(fullname, path)
        if spec is None or not spec.origin or not str(spec.origin).endswith('.py'):
            return None
        origin = Path(spec.origin).absolute()
        if not origin.is_relative_to(ROOT):
            return None
        inside_root(origin)
        spec.loader = ProjectLoader(origin)
        return spec


sys.meta_path.insert(0, ProjectFinder())
from regression_cycle import Case, Cycle, exclusive, write_atomic
import checkout_images

# the browser and media images of this checkout, for every script the runner starts
for _name, _value in checkout_images.ENVIRONMENT.items():
    os.environ.setdefault(_name, _value)


def load(path):
    path = inside_root(path)
    module_name = 'nextcloud_test_' + hashlib.sha256(str(path).encode()).hexdigest()[:12]
    for name in (module_name, path.stem if path.stem.isidentifier() else ''):
        existing = sys.modules.get(name)
        if existing is not None and getattr(existing, '__file__', None) and Path(existing.__file__).resolve() == path:
            if str(path.relative_to(ROOT)) not in LOADED_SOURCES:
                raise ValueError('An already loaded test module has no captured source: ' + str(path))
            sys.modules[module_name] = existing
            return existing
    path, content = capture(path)
    spec = importlib.util.spec_from_file_location(module_name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    if path.stem.isidentifier() and path.stem not in sys.modules:
        sys.modules[path.stem] = module
    exec(compile(content, str(path), 'exec'), module.__dict__)
    return module


def individual(suite):
    for child in suite:
        if isinstance(child, unittest.TestSuite):
            yield from individual(child)
        else:
            yield child


def captured_definition(function, module, test_type=None):
    captured = {}
    pending = [function]
    while pending:
        current = pending.pop()
        name = current.__qualname__
        if name in captured:
            continue
        captured[name] = inspect.getsource(current)
        for reference in current.__code__.co_names:
            candidate = getattr(test_type, reference, None) if test_type else None
            if not inspect.isfunction(candidate):
                candidate = current.__globals__.get(reference)
            if inspect.isfunction(candidate) and candidate.__module__ == current.__module__:
                pending.append(candidate)
            binding = current.__globals__.get(reference)
            if isinstance(binding, Path):
                captured['global:' + reference] = {'path': str(binding)}
            elif isinstance(binding, (str, int, float, bool, list, tuple, dict)) or binding is None and reference in current.__globals__:
                try:
                    encoded = json.dumps(binding, sort_keys=True).encode()
                except (TypeError, ValueError):
                    continue
                captured['global:' + reference] = {'sha256': hashlib.sha256(encoded).hexdigest()}
    if hasattr(module, 'UPDATER'):
        path = inside_root(module.UPDATER, Path(module.ROOT).resolve())
        captured['UPDATER'] = {'path': str(path), 'sha256': digest(path) if path.is_file() else None}
    artifacts = getattr(module, 'DEFINITION_INPUTS', ())
    if isinstance(artifacts, dict):
        artifacts = artifacts.get(function.__name__, artifacts.get('*', ()))
    for entry in artifacts:
        path = inside_root(Path(module.ROOT) / entry, Path(module.ROOT).resolve())
        captured['input:' + entry] = digest(path) if path.is_file() else None
    return json.dumps(captured, sort_keys=True)


def unittest_cases(namespace, module):
    cases = []
    for test in individual(unittest.defaultTestLoader.loadTestsFromModule(module)):
        identity = namespace + '.' + type(test).__name__ + '.' + test._testMethodName
        method = getattr(type(test), test._testMethodName)
        definition = captured_definition(method, module, type(test))
        helpers = [inspect.getsource(getattr(type(test), name))
                   for name in ('setUp', 'tearDown') if name in type(test).__dict__]
        definition += ''.join(helpers)

        def execute(test_type=type(test), name=test._testMethodName):
            selected = test_type(name)
            result = unittest.TestResult()
            selected.run(result)
            errors = [text for _, text in result.errors + result.failures]
            errors.extend('Skipped case: ' + reason for _, reason in result.skipped)
            errors.extend('Unexpected success' for _ in result.unexpectedSuccesses)
            errors.extend('Expected failure remains unresolved:\n' + text for _, text in result.expectedFailures)
            return result.testsRun, errors

        cases.append(Case(identity, execute, definition=definition))
    return cases


def action_case(identity, action, definition):
    def execute():
        result = action()
        if isinstance(result, tuple) and len(result) == 2:
            return result
        return 1, []
    return Case(identity, execute, definition=definition)


def command_case(identity, command, expected, timeout, requires=()):
    def execute():
        result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=timeout)
        sys.stdout.write(result.stdout)
        if result.stderr:
            sys.stderr.write(result.stderr)
        errors = []
        if result.returncode:
            errors.append('Exit ' + str(result.returncode) + ':\n' + result.stdout + result.stderr)
        if not expected(result.stdout):
            errors.append('The command produced no positive test result:\n' + result.stdout + result.stderr)
        return 1, errors
    definition = {'command': command}
    if identity == 'build.current-images':
        builder = load(ROOT / 'scripts/build-images.py')
        names = ('nginx', 'php-fpm', 'notify-push', 'janus', 'coturn', 'signaling', 'appapi-harp')
        contexts = {'services': {name: {'image': name, 'build': {'context': str(ROOT / name)}} for name in names}}
        definition['sources'] = builder.source_snapshot(ROOT, contexts)
        definition['builder'] = digest(inside_root(ROOT / 'scripts/build-images.py'))
    elif identity == 'build.current-runtime-images':
        preparer = load(ROOT / 'tests/prepare_images.py')
        definition['contexts'] = {name: preparer.source_hash(ROOT / name) for name in
                                  ('tests/e2e/office', 'tests/e2e/talk-media', 'tests/appapi')}
        definition['sources'] = {name: digest(inside_root(ROOT / name)) for name in
                                 ('tests/prepare_images.py', 'tests/appapi_runtime.py',
                                  'tests/e2e/docker-compose.office.yml', 'docker-compose.yml', '.env.sample')}
    elif identity.startswith('image.'):
        definition['sources'] = {name: digest(inside_root(ROOT / name)) for name in
                                 ('tests/image-contract.sh', 'create-branches.sh', 'tests/image_docker.py',
                                  'tests/owned_compose.py', 'tests/signaling-session-contract.py',
                                  'tests/janus-runtime-contract.py')
                                 if (ROOT / name).is_file()}
    return Case(identity, execute, requires=requires, definition=json.dumps(definition, sort_keys=True))


ADMIN_FILTER_CASE = 'e2e-fixture.E2EConfiguration.test_admin_findings_accept_only_the_verified_latest_mariadb_warning'


def inventory(names, options, supplied_module=None):
    cases = []
    built_suites = {'talk-settings', 'appapi-patch', 'image', 'e2e', 'appapi-runtime', 'oidc-contract', 'oidc', 'db-auth',
                    'startup'}
    if set(names).intersection(built_suites | {'appapi-process', 'e2e-fixture'}):
        cases.append(command_case('build.current-images',
            [sys.executable, str(ROOT / 'scripts/build-images.py'), '--check'],
            lambda output: 'Build verified:' in output, 120))
    if set(names).intersection({'e2e', 'appapi-runtime'}):
        cases.append(command_case('build.current-runtime-images',
            [sys.executable, str(ROOT / 'tests/prepare_images.py'), '--check'],
            lambda output: 'Runtime images verified:' in output, 120,
            requires=('build.current-images',)))
    for name in names:
        if name == 'e2e':
            module = load(ROOT / 'tests/e2e_cases.py')
            produced = module.build_cases(options)
            produced[0].requires = ('build.current-runtime-images',)
            cases.extend(produced)
            continue
        if name in ('image', 'e2e'):
            if name == 'image':
                images = options.images or ['mwaeckerlin/nextcloud:nginx',
                                           'mwaeckerlin/nextcloud:php-fpm',
                                           'mwaeckerlin/nextcloud:notify-push',
                                           'mwaeckerlin/nextcloud:janus',
                                           'mwaeckerlin/nextcloud:coturn',
                                           'mwaeckerlin/nextcloud:signaling',
                                           'mwaeckerlin/nextcloud:appapi-harp']
                for image in images:
                    cases.append(command_case('image.' + image.rsplit(':', 1)[-1],
                        ['bash', str(ROOT / 'tests/image-contract.sh'), '--internal-run', image],
                        lambda output: 'Image contract results:' in output and '0 failed' in output, None,
                        requires=('build.current-images',)))
            else:
                cases.append(command_case('e2e.complete-user-journey',
                    ['bash', str(ROOT / 'tests/e2e/run-compose-e2e.sh'), '--internal-run'],
                    lambda output: 'E2E succeeded:' in output, 7200))
            continue
        path = ROOT / 'tests' / MODULES.get(name, name + '-contract.py')
        module = supplied_module if supplied_module is not None and len(names) == 1 else load(path)
        if options.product_root:
            module.ROOT = options.product_root.resolve()
            if hasattr(module, 'UPDATER'):
                module.UPDATER = module.ROOT / 'scripts/sync-example-images.py'
        if hasattr(module, 'build_cases'):
            produced = module.build_cases(options)
            if name in built_suites:
                for case in produced:
                    if not case.requires:
                        case.requires = ('build.current-runtime-images' if name == 'appapi-runtime' else 'build.current-images',)
            cases.extend(produced)
        elif hasattr(module, 'CASES'):
            for identity, action in module.CASES.items():
                cases.append(action_case(identity, action, captured_definition(action, module)))
        else:
            produced = unittest_cases(name, module)
            if name in built_suites:
                for case in produced:
                    case.requires = ('build.current-images',)
            if name == 'e2e-fixture':
                for case in produced:
                    if case.id == ADMIN_FILTER_CASE:
                        case.requires = ('build.current-images',)
            cases.extend(produced)
    if not cases:
        raise ValueError('The selected suites contain no tests')
    return cases


def source_identity(base=ROOT, excluded=()):
    result = {}
    for directory, subdirectories, filenames in os.walk(base):
        subdirectories[:] = [name for name in subdirectories if name not in
                             ('.git', 'node_modules', 'vendor', 'build', 'dist', '.test-results',
                              'out', '__pycache__', '.claude', '.codex', '.Codex', 'danger', 'secrets')]
        for filename in filenames:
            path = Path(directory) / filename
            # The task record changes when work completes; no product or test reads it.
            if filename == 'TODO.md':
                continue
            if path.absolute() in excluded:
                continue
            if (filename.startswith('.env') and not filename.endswith(('.sample', '.example'))) or path.suffix.lower() in ('.svg', '.png', '.jpg', '.pdf'):
                continue
            if path.suffix.lower() not in ('.py', '.php', '.json', '.sh', '.yml', '.yaml', '.conf', '.md',
                                          '.cpp', '.c', '.h', '.hpp', '.jcfg', '.js', '.mjs', '.ini', '.toml',
                                          '.sample', '.example', '.asc') and not filename.startswith('Dockerfile') and filename not in ('.dockerignore', '.gitignore'):
                continue
            path = inside_root(path, base)
            result[str(path.relative_to(base))] = {'sha256': digest(path), 'mode': path.stat().st_mode}
    return result


# the external images the runtime suites use; the workflow pulls each before the run, because one pulled during the
# run differs from its identity at the start; the AppAPI runtime test loads the last one into its private guest
RUNTIME_COUNTERPARTS = ('mwaeckerlin/redis', 'mwaeckerlin/smtp-relay', 'mariadb:latest', 'collabora/code', 'nats',
                        'axllent/mailpit', 'python:latest', 'mysql:8.4', 'curlimages/curl:latest',
                        'mwaeckerlin/allow-write-access', 'ghcr.io/nextcloud/test-deploy:release')


def runtime_identity(names, options):
    result = {'python': {'path': sys.executable, 'version': sys.version,
                         'sha256': digest(Path(sys.executable).resolve())},
              'platform': sys.platform, 'project_root': str(ROOT)}
    for executable in ('bash', 'docker'):
        resolved = shutil.which(executable)
        result[executable] = {'path': resolved, 'sha256': digest(Path(resolved).resolve()) if resolved else None}
    if set(names).intersection(('talk-settings', 'appapi-process', 'appapi-patch', 'image', 'e2e', 'e2e-fixture', 'turn-transport', 'janus-media', 'appapi-runtime', 'oidc', 'oidc-contract', 'db-auth', 'startup', 'office-selectors', 'office-process')):
        images = [os.environ.get('NEXTCLOUD_TEST_PHP_IMAGE', 'mwaeckerlin/nextcloud:php-fpm'),
                                   'mwaeckerlin/nextcloud:nginx', 'mwaeckerlin/nextcloud:notify-push',
                                   'mwaeckerlin/nextcloud:janus', 'mwaeckerlin/nextcloud:coturn',
                                   'mwaeckerlin/nextcloud:signaling', 'mwaeckerlin/nextcloud:appapi-harp',
                                   os.environ.get('NEXTCLOUD_TEST_BROWSER_IMAGE', 'mwaeckerlin/nextcloud:office-test'),
                                   *RUNTIME_COUNTERPARTS]
        images.extend(options.images or [])
        images.extend(image.replace(':php-fpm', ':nginx') for image in options.images or [] if ':php-fpm' in image)
        prepared = inside_root(ROOT / '.test-results/runtime-images.json')
        if prepared.is_file():
            recorded_images = json.loads(prepared.read_text()).get('images', {})
            if not isinstance(recorded_images, dict):
                raise ValueError('The runtime image record contains no image mapping')
            images = list(dict.fromkeys([*images, *recorded_images]))
        result['images'] = {}
        for image in images:
            observed = subprocess.run(['docker', 'image', 'inspect', '--format', '{{.Id}}', image],
                                      capture_output=True, text=True, timeout=30)
            result['images'][image] = observed.stdout.strip() if observed.returncode == 0 else {'error': observed.stderr.strip()}
    return result


def bind_runtime(cases, environment, options):
    images = environment.get('images', {})
    php = (options.images or [os.environ.get('NEXTCLOUD_TEST_PHP_IMAGE', 'mwaeckerlin/nextcloud:php-fpm')])[0]
    for case in cases:
        runtime = {name: environment.get(name) for name in ('python', 'platform', 'project_root')}
        selected = []
        tools = []
        if case.id.startswith('image.'):
            component = case.id.removeprefix('image.')
            image = next((value for value in options.images or [] if value.rsplit(':', 1)[-1] == component),
                         'mwaeckerlin/nextcloud:' + component)
            selected = [image]
            if ':php-fpm' in image:
                selected.extend([image.replace(':php-fpm', ':nginx'), 'mysql:8.4'])
            elif ':nginx' in image:
                selected.append('curlimages/curl:latest')
            tools = ['docker', 'bash']
        elif case.id.startswith('talk-settings.'):
            selected, tools = [os.environ.get('NEXTCLOUD_TEST_PHP_IMAGE', 'mwaeckerlin/nextcloud:php-fpm')], ['docker']
        elif case.id.startswith(('appapi.process.', 'appapi.patch.', 'office.process.', 'oidc.contract.')):
            selected, tools = [php], ['docker']
        elif case.id.startswith('db-auth.'):
            selected, tools = [php, 'mysql:8.4', 'mariadb:latest', 'mwaeckerlin/allow-write-access'], ['docker']
        elif case.id.startswith('startup.'):
            selected, tools = [php, 'mwaeckerlin/nextcloud:nginx', 'mariadb:latest', 'mwaeckerlin/redis', 'python:latest',
                               'mwaeckerlin/allow-write-access'], ['docker']
        elif case.id == ADMIN_FILTER_CASE:
            selected, tools = [os.environ.get('NEXTCLOUD_TEST_PHP_IMAGE', 'mwaeckerlin/nextcloud:php-fpm')], ['docker']
        elif case.id.startswith('office-selectors.'):
            selected, tools = [os.environ.get('NEXTCLOUD_TEST_BROWSER_IMAGE', 'mwaeckerlin/nextcloud:office-test')], ['docker']
        elif case.id.startswith(('e2e.', 'talk.media.', 'talk.turn.', 'appapi.runtime.', 'oidc.')):
            selected, tools = sorted(images), ['docker', 'bash']
        elif case.id == 'build.current-images':
            selected = ['mwaeckerlin/nextcloud:' + component for component in
                        ('nginx', 'php-fpm', 'notify-push', 'janus', 'coturn', 'signaling', 'appapi-harp')]
            tools = ['docker']
        elif case.id == 'build.current-runtime-images':
            selected = [image for image in images if image.startswith('mwaeckerlin/nextcloud:') and
                        any(role in image for role in ('office-test', 'talk-media-test', 'appapi-'))]
            tools = ['docker']
        elif case.id.startswith(('compose.', 'appapi.optional-compose', 'e2e-fixture.')):
            tools = ['docker']
        elif case.id.endswith('.test_image_auth_configuration_uses_the_selected_database_container_name'):
            tools = ['bash']
        runtime.update({name: environment.get(name) for name in tools})
        if selected:
            runtime['images'] = {image: images.get(image) for image in selected}
        case.definition = json.dumps({'source': case.definition, 'runtime': runtime}, sort_keys=True)


def private_record(path):
    path = inside_root(path)
    facts = path.stat()
    if (not stat.S_ISREG(facts.st_mode) or facts.st_uid != os.getuid()
            or facts.st_mode & 0o022 or facts.st_nlink != 1):
        raise ValueError('The test control record must belong to this user and refuse external writes')
    value = json.loads(path.read_text())
    if not isinstance(value, dict):
        raise ValueError('The test control record must contain an object')
    return value


def control_paths(journal):
    paths = [journal.with_suffix('.stop.json'), journal.with_suffix('.stop.lock')]
    for path in paths:
        if path.resolve() != path.absolute():
            raise ValueError('The test stop control refuses symbolic aliases')
        inside_root(path)
    return paths


def stop_record(journal, run_id):
    path, _ = control_paths(journal)
    if not path.exists():
        return None
    record = private_record(path)
    if (record.get('schema') != 1 or record.get('uid') != os.getuid()
            or record.get('journal') != str(journal) or record.get('run_id') != run_id):
        raise ValueError('The stop request identifies another user or logical test run')
    return record


def request_stop(journal):
    path, lock = control_paths(journal)
    state = private_record(journal)
    if state.get('uid', os.getuid()) != os.getuid():
        raise ValueError('The result journal belongs to another user')
    if state.get('schema') != 1 or state.get('environment', {}).get('project_root') != str(ROOT):
        raise ValueError('The result journal belongs to another test project')
    try:
        uuid.UUID(state['id'])
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError('The result journal has no valid logical test identity') from error
    with exclusive(lock):
        if stop_record(journal, state['id']) is None:
            write_atomic(inside_root(path), {'schema': 1, 'uid': os.getuid(),
                         'journal': str(journal), 'run_id': state['id']})
        print(json.dumps({'stop_requested': True, 'journal': str(journal), 'run_id': state['id']}, sort_keys=True))
    return 0


def clear_stop(journal, run_id):
    path, lock = control_paths(journal)
    with exclusive(lock):
        if stop_record(journal, run_id) is not None:
            path.unlink()
            descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)


def parser():
    options = argparse.ArgumentParser(description=__doc__)
    options.add_argument('--suite', action='append')
    options.add_argument('--list', action='store_true')
    options.add_argument('--resume', action='store_true')
    options.add_argument('--stop', action='store_true', help='Request a checkpointed stop after the active case')
    options.add_argument('--from', dest='lower')
    options.add_argument('--to', dest='upper')
    options.add_argument('--only', action='append', default=[])
    options.add_argument('--journal', type=Path)
    options.add_argument('--workflow', type=Path)
    options.add_argument('--product-root', type=Path)
    options.add_argument('--images', nargs='+')
    options.add_argument('-v', '--verbose', action='store_true')
    options.add_argument('-q', '--quiet', action='store_true')
    options.add_argument('legacy_selection', nargs='*')
    return options


def main(arguments=None, supplied_module=None):
    options = parser().parse_args(arguments)
    if options.stop and options.journal is None:
        raise ValueError('A stop request requires its explicit existing --journal')
    if options.product_root:
        product_root = options.product_root.resolve()
        if not any(product_root.is_relative_to(base) for base in (ROOT, checkout_images.SCRATCHPAD)):
            raise ValueError('The product fixture must be inside the project or the session scratchpad')
        options.product_root = product_root
    if options.workflow:
        options.workflow = workflow_source(options.workflow)
    names = list(options.suite or SUITES)
    if 'e2e' in names and 'appapi-runtime' not in names:
        names.insert(names.index('e2e'), 'appapi-runtime')
    default_name = '-'.join(names) if options.suite else 'complete'
    journal = inside_root((options.journal or ROOT / '.test-results' / (default_name + '.json')).absolute())
    if journal.suffix != '.json':
        raise ValueError('The result journal must be a JSON file inside this project')
    options.journal = journal
    if options.stop:
        if options.resume or options.list or options.lower or options.upper or options.only or options.legacy_selection:
            raise ValueError('Use --stop with its existing --journal independently of test selection')
        return request_stop(journal)
    stop_path, stop_lock = control_paths(journal)
    os.environ['NEXTCLOUD_RUNTIME_JOURNAL'] = str(journal)
    cases = inventory(names, options, supplied_module)
    records = [case.record() for case in cases]
    if options.list:
        print(json.dumps(records, indent=2))
        return 0
    chosen = options.only + options.legacy_selection
    if chosen:
        def selected(case):
            return any(case.id == identity or case.id.endswith('.' + identity) or case.id.startswith(identity + '.')
                       for identity in chosen)
        positions = [index for index, case in enumerate(cases) if selected(case)]
        if not positions:
            raise ValueError('The direct selection matches no test')
        if positions != list(range(min(positions), max(positions) + 1)):
            raise ValueError('Use an inclusive range for a contiguous direct selection')
        options.lower, options.upper = cases[min(positions)].id, cases[max(positions)].id
    source = source_identity(excluded=(journal, stop_path, stop_lock))
    for name, captured in LOADED_SOURCES.items():
        if source.get(name, {}).get('sha256') != captured:
            raise ValueError('A selected test source changed during inventory construction: ' + name)
    if options.product_root:
        product_root = options.product_root.resolve()
        if not any(product_root.is_relative_to(base) for base in (ROOT, checkout_images.SCRATCHPAD)):
            raise ValueError('The product fixture must be inside the project or the session scratchpad')
        source['product-root'] = str(product_root)
        source['product-files'] = source_identity(product_root)
    environment = runtime_identity(names, options)
    bind_runtime(cases, environment, options)
    lock = inside_root(journal.with_suffix('.lock'))
    with exclusive(lock):
        if journal.exists() and not options.resume:
            raise ValueError('A result journal already exists; use --resume or a separate --journal')
        if not journal.exists() and stop_path.exists():
            raise ValueError('A retained stop request requires its original result journal')
        cycle = Cycle(journal, cases, source, environment,
                      initial_full=not (options.lower or options.upper),
                      stop_requested=lambda: stop_record(journal, cycle.state['id']) is not None)
        if options.resume:
            clear_stop(journal, cycle.state['id'])
        summary = cycle.run(options.lower, options.upper, auto_final=False)
        after = runtime_identity(names, options)
        after_source = source_identity(excluded=(journal, stop_path, stop_lock))
        if options.product_root:
            after_source['product-root'] = str(options.product_root)
            after_source['product-files'] = source_identity(options.product_root)
        if after_source != source:
            summary['approved'] = False
            summary['source_changed'] = True
            cycle.state['phase'] = 'repair'
            cycle.save()
        if after != environment:
            summary['approved'] = False
            summary['runtime_changed'] = {'before': environment, 'after': after}
            cycle.state['phase'] = 'repair'
            cycle.save()
        print(json.dumps(summary, sort_keys=True))
        return 1 if summary['failed_count'] or summary.get('runtime_changed') or summary.get('source_changed') or summary.get('stopped') else 0


def unittest_main(namespace, module):
    try:
        path, content = capture(Path(module.__file__))
        actual = sys._getframe(1).f_code
        if compile(content, actual.co_filename, 'exec') != actual:
            raise ValueError('The running direct test entry differs from its selected source bytes')
        for imported in tuple(sys.modules.values()):
            origin = getattr(imported, '__file__', None)
            if not origin:
                continue
            candidate = Path(origin).absolute()
            if candidate.suffix != '.py' or not candidate.is_relative_to(ROOT):
                continue
            candidate = inside_root(candidate)
            if str(candidate.relative_to(ROOT)) not in LOADED_SOURCES:
                raise ValueError('A project module loaded before source capture: ' + str(candidate))
        result = main(['--suite', namespace, *sys.argv[1:]], supplied_module=module)
    except (ValueError, OSError) as error:
        print('Test entry refused: ' + str(error), file=sys.stderr)
        result = 2
    raise SystemExit(result)


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (ValueError, OSError) as error:
        print('Test entry refused: ' + str(error), file=sys.stderr)
        raise SystemExit(2)
