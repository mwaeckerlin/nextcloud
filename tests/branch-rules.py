#!/usr/bin/env python3
"""Apply the workflow's branch rules and inspect every published image."""
import fnmatch
import json
from pathlib import Path
import re
import sys

import regression
from regression_cycle import Case

ROOT = Path(__file__).resolve().parent.parent


def rules_from(workflow):
    text = regression.workflow_source(workflow).read_text()
    line = next(line for line in text.splitlines() if line.strip().startswith('branch-tags:'))
    rules = json.loads(line.split(':', 1)[1].strip().strip("'"))
    push = next(line for line in text.splitlines() if line.strip().startswith('branches:'))
    patterns = [value.strip().strip('"') for value in push.split(':', 1)[1].strip().strip('[]').split(',')]
    return rules, patterns


def rule_of(rules, branch):
    for rule in rules:
        match = re.fullmatch(rule['branch'], branch)
        if match:
            return match, rule
    return None, None


def tags(rules, branch, tag, version='1.2.3', date='20261026'):
    match, rule = rule_of(rules, branch)
    named_version = (rule or {}).get('version', '') + version
    end = match.expand(rule['suffix']) if match else ''
    base = tag + end if tag != 'latest' else (end.lstrip('-') or 'latest')
    named = named_version if base == 'latest' else f'{base}-{named_version}'
    result = [base, date if base == 'latest' else f'{base}-{date}', named, f'{named}-{date}']
    for alias in (rule or {}).get('aliases', []):
        alias_base = tag + match.expand(alias)
        alias_named = f'{alias_base}-{named_version}'
        result.extend([alias_base, f'{alias_base}-{date}', alias_named, f'{alias_named}-{date}'])
    return result


def assertion_case(identity, action, expected):
    def execute():
        actual = action()
        if actual != expected:
            raise AssertionError(f'Expected {expected!r}, got {actual!r}')
        return 1, []
    return Case(identity, execute, definition=json.dumps({'id': identity, 'expected': expected}, sort_keys=True))


def generated_lines():
    """The major versions create-branches.sh generates, START_VERSION to END_VERSION."""
    source = (ROOT / 'create-branches.sh').read_text()
    first, last = (int(re.search(rf'^{name}="\$\{{{name}:-(\d+)\}}"$', source, re.MULTILINE)[1])
                   for name in ('START_VERSION', 'END_VERSION'))
    return range(first, last + 1)


def build_cases(options):
    workflow = options.workflow or ROOT / '.github/workflows/docker.yml'
    rules, patterns = rules_from(workflow)
    lines = generated_lines()
    built = {'new': '', **{f'new-{version}': f'-nc{version}' for version in lines},
             'master': '', **{str(version): f'-{version}' for version in range(13, 36)}}
    cases = []
    for branch, expected in built.items():
        def suffix(branch=branch):
            match, rule = rule_of(rules, branch)
            return match.expand(rule['suffix']) if match else None
        cases.append(assertion_case('branch.suffix.' + branch, suffix, expected))
    expected_tags = {
        'new': ['nginx', 'nginx-20261026', 'nginx-v1.2.3', 'nginx-v1.2.3-20261026'],
        **{f'new-{version}': [f'nginx-nc{version}', f'nginx-nc{version}-20261026',
            f'nginx-nc{version}-v1.2.3', f'nginx-nc{version}-v1.2.3-20261026',
            f'nginx-{version}', f'nginx-{version}-20261026', f'nginx-{version}-v1.2.3',
            f'nginx-{version}-v1.2.3-20261026'] for version in lines},
        'master': ['latest', '20261026', 'v1.2.3', 'v1.2.3-20261026'],
    }
    for branch, expected in expected_tags.items():
        cases.append(assertion_case('branch.tags.' + branch,
            lambda branch=branch: tags(rules, branch, 'latest' if branch == 'master' else 'nginx'), expected))
    for branch in built:
        cases.append(assertion_case('branch.named-version.' + branch,
            lambda branch=branch: [tag for tag in tags(rules, branch, 'nginx') if re.search(r'(^|-)\d+\.\d+\.\d+', tag)], []))
        cases.append(assertion_case('branch.push.' + branch,
            lambda branch=branch: any(fnmatch.fnmatchcase(branch, pattern) for pattern in patterns), True))
    # the hourly check of the shared workflow builds every branch a rule names, so a line
    # below the generated ones, such as an old new-30 still on the remote, matches none
    for branch in (*(f'new-{version}' for version in range(lines.start - 3, lines.start)), 'new-29', 'new-33-cve', '12', '33-cve'):
        cases.append(assertion_case('branch.unbuilt.' + branch,
            lambda branch=branch: rule_of(rules, branch)[1], None))

    def deployment_images():
        import importlib.util
        path = ROOT / 'tests/backend-compose-contract.py'
        spec = importlib.util.spec_from_file_location('nextcloud_compose_for_branch', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.ROOT = ROOT
        config = module.compose_config()
        images = sorted(name for name, service in config['services'].items() if 'build' in service and service.get('image'))
        pushed = json.loads((ROOT / 'package.json').read_text())['scripts']['deploy'].split()
        missing = [name for name in images if name not in pushed]
        if missing:
            raise AssertionError('deploy does not push: ' + ', '.join(missing))
        return len(images), []
    cases.append(Case('branch.deploy-images', deployment_images, definition='Every built image is pushed by deploy'))
    return cases


if __name__ == '__main__':
    from regression import main
    arguments = sys.argv[1:]
    if arguments and not arguments[0].startswith('-'):
        arguments = ['--workflow', arguments[0], *arguments[1:]]
    raise SystemExit(main(['--suite', 'branch', *arguments]))
