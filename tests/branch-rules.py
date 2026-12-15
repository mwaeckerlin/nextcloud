#!/usr/bin/env python3
"""Branch contract: which branches the workflow builds.

The scheduled run of the default branch starts `docker.yml` on every branch a
rule of `branch-tags` matches (shared workflow of mwaeckerlin/scratch, matched
in full with Python's re.fullmatch). Every version branch must be built, so
its image gets the PHP fixes of its base: new-33 to new-35, the lines that
create-branches.sh of the branch new generates, and the legacy branches 13
to 35, those of 13 to 23 too, whose Nextcloud refuses the PHP of jammy. The
lines new-30 to new-32 are no longer built, and a branch that only resembles
a version branch, such as new-29 or new-33-cve, matches no rule either.
Branch new-NN publishes nginx-ncNN and nginx-ncNN-vX.Y.Z, branch new nginx
and nginx-vX.Y.Z, each also with the day of the build; no tag carries a
version without its leading «v».
The script `deploy` of package.json must push every image the compose file
builds.
"""
import fnmatch, json, pathlib, re, subprocess, sys

root = pathlib.Path(__file__).resolve().parent.parent
# another workflow file as argument checks its rules, such as the one of an
# earlier commit
workflow = pathlib.Path(sys.argv[1]) if len(sys.argv) > 1 else root / '.github' / 'workflows' / 'docker.yml'
line = next(l for l in workflow.read_text().splitlines() if l.strip().startswith('branch-tags:'))
rules = json.loads(line.split(':', 1)[1].strip().strip("'"))

def rule_of(branch):
    for rule in rules:
        found = re.fullmatch(rule['branch'], branch)
        if found:
            return found, rule
    return None, None

def suffix(branch):
    found, rule = rule_of(branch)
    return found.expand(rule['suffix']) if found else None

def tags(branch, tag, version='1.2.3', date='20261026'):
    """The tags the shared workflow publishes for image tag `tag` on `branch`."""
    found, rule = rule_of(branch)
    # without a matching rule the shared workflow appends nothing
    named_version = (rule or {}).get('version', '') + version
    end = found.expand(rule['suffix']) if found else ''
    base = tag + end if tag != 'latest' else (end.lstrip('-') or 'latest')
    named = named_version if base == 'latest' else f'{base}-{named_version}'
    result = [base, date if base == 'latest' else f'{base}-{date}', named, f'{named}-{date}']
    # every alias publishes the same image once more with its suffix in place of the suffix
    for alias in (rule or {}).get('aliases', []):
        alias_base = tag + found.expand(alias)
        alias_named = f'{alias_base}-{named_version}'
        result += [alias_base, f'{alias_base}-{date}', alias_named, f'{alias_named}-{date}']
    return result

built = {'new': '', **{f'new-{v}': f'-nc{v}' for v in range(33, 36)}, 'master': '', **{str(v): f'-{v}' for v in range(13, 36)}}
unbuilt = ['new-29', 'new-30', 'new-31', 'new-32', 'new-33-cve', '12', '33-cve']
# a version never stands without its leading «v»: nginx-v1.2.3, nginx-nc35-v1.2.3
expected_tags = {
    'new': ['nginx', 'nginx-20261026', 'nginx-v1.2.3', 'nginx-v1.2.3-20261026'],
    # the names before nc stay an alias of the same build, so whoever pulls
    # php-fpm-35 gets the image of new-35 with its PHP
    **{f'new-{v}': [f'nginx-nc{v}', f'nginx-nc{v}-20261026', f'nginx-nc{v}-v1.2.3', f'nginx-nc{v}-v1.2.3-20261026',
                    f'nginx-{v}', f'nginx-{v}-20261026', f'nginx-{v}-v1.2.3', f'nginx-{v}-v1.2.3-20261026']
       for v in range(33, 36)},
    'master': ['latest', '20261026', 'v1.2.3', 'v1.2.3-20261026'],
}

failed = 0
for branch, expected in built.items():
    got = suffix(branch)
    ok = got == expected
    failed += not ok
    print(f"  {'PASS' if ok else 'FAIL'}  built {branch} -> suffix {got!r}" + ('' if ok else f', expected {expected!r}'))
for branch, expected in expected_tags.items():
    got = tags(branch, 'latest' if branch == 'master' else 'nginx')
    ok = got == expected
    failed += not ok
    print(f"  {'PASS' if ok else 'FAIL'}  {branch} publishes {' '.join(got)}" + ('' if ok else f', expected {" ".join(expected)}'))
for branch in built:
    got = [t for t in tags(branch, 'nginx') if re.search(r'(^|-)\d+\.\d+\.\d+', t)]
    ok = not got
    failed += not ok
    print(f"  {'PASS' if ok else 'FAIL'}  {branch} publishes no version without «v»" + ('' if ok else f': {" ".join(got)}'))
# a push to a built branch starts the workflow on it: `on.push.branches`
# lists glob patterns, which fnmatch reads the same way for these names
push = next(l for l in workflow.read_text().splitlines() if l.strip().startswith('branches:'))
patterns = [p.strip().strip('"') for p in push.split(':', 1)[1].strip().strip('[]').split(',')]
for branch in built:
    ok = any(fnmatch.fnmatchcase(branch, p) for p in patterns)
    failed += not ok
    print(f"  {'PASS' if ok else 'FAIL'}  a push to {branch} starts the workflow" + ('' if ok else f', on.push.branches is {patterns}'))
for branch in unbuilt:
    got = suffix(branch)
    ok = got is None
    failed += not ok
    print(f"  {'PASS' if ok else 'FAIL'}  {branch} is no version branch" + ('' if ok else f', matches a rule (suffix {got!r})'))
# the build job pushes the architecture tags with `npm run deploy`, and the
# deploy job joins every image of the compose file from them; an image the
# script leaves out fails there with «<image>-<arch>: not found»
config = json.loads(subprocess.run(['docker', 'compose', 'config', '--format', 'json'], cwd=root,
                                   check=True, capture_output=True, text=True).stdout)
images = sorted(name for name, service in config['services'].items() if 'build' in service and service.get('image'))
pushed = json.loads((root / 'package.json').read_text())['scripts']['deploy'].split()
for name in images:
    ok = name in pushed
    failed += not ok
    print(f"  {'PASS' if ok else 'FAIL'}  deploy pushes {name}")
total = 3 * len(built) + len(expected_tags) + len(unbuilt) + len(images)
print(f'==> Branch contract: {total - failed} passed, {failed} failed')
sys.exit(1 if failed else 0)
