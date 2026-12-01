#!/usr/bin/env python3
"""Keep published example image references aligned with this release."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile


def snapshot(path: Path):
    """Read a regular file and retain its identity for the write comparison."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode):
            raise ValueError('The updater requires a regular file: ' + str(path))
        with os.fdopen(descriptor, 'rb', closefd=False) as source:
            content = source.read()
        after = os.fstat(descriptor)
        identity = lambda value: (value.st_dev, value.st_ino, value.st_size,
                                  value.st_mtime_ns, value.st_ctime_ns, value.st_mode)
        if identity(before) != identity(after):
            raise ValueError('A file changed while the updater read it: ' + str(path))
        return content, identity(after)
    finally:
        os.close(descriptor)


def unchanged(path: Path, previous):
    if snapshot(path) != previous:
        raise ValueError('A concurrent file change was preserved: ' + str(path))


def git_output(root: Path, arguments):
    try:
        result = subprocess.run(['git', '-C', str(root), *arguments],
                                capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return ''
    return result.stdout.strip() if result.returncode == 0 else ''


def source_branch(root: Path) -> str:
    """Resolve the checkout branch or a proven detached publication reference."""
    branch = git_output(root, ['branch', '--show-current'])
    if branch:
        return branch
    current = git_output(root, ['rev-parse', 'HEAD'])
    if current and os.environ.get('GITHUB_SHA') == current and os.environ.get('GITHUB_REF_NAME'):
        return os.environ['GITHUB_REF_NAME']
    tag = git_output(root, ['describe', '--tags', '--exact-match', 'HEAD'])
    if tag:
        return tag
    references = git_output(root, ['for-each-ref', '--format=%(refname)', '--points-at=HEAD', 'refs/heads', 'refs/remotes'])
    lines = set()
    for reference in references.splitlines():
        if reference.startswith('refs/heads/'):
            name = reference.removeprefix('refs/heads/')
        elif reference.startswith('refs/remotes/') and '/' in reference.removeprefix('refs/remotes/'):
            name = reference.removeprefix('refs/remotes/').split('/', 1)[1]
        else:
            continue
        match = re.fullmatch(r'(?:new-|nc)(\d+)', name)
        if match:
            lines.add(match.group(1))
    return 'nc' + next(iter(lines)) if len(lines) == 1 else ''


def line_suffix(root: Path, branch: str, inputs=None) -> str:
    major = re.fullmatch(r'(?:new-|nc)(\d+)(?:-v\d+\.\d+\.\d+)?', branch)
    if major:
        return '-nc' + major.group(1)
    if branch in ('new', 'master') or re.fullmatch(r'v\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?', branch):
        return ''
    directory = root / 'php-fpm'
    if directory.is_symlink():
        raise ValueError('The PHP image source directory must not be a symbolic link')
    path = directory / 'Dockerfile'
    if not path.exists():
        return ''
    source = snapshot(path)
    if inputs is not None:
        inputs[path] = source
    matches = re.findall(r'^\s*ARG\s+SOURCE_FILE\s*=\s*["\']?latest-(\d+)\.tar\.bz2["\']?\s*$',
                         source[0].decode('utf-8'), re.MULTILINE)
    return '-nc' + matches[-1] if matches else ''


def synchronize(root: Path, branch: str, check: bool, stage: bool = False) -> bool:
    root = root.resolve(strict=True)
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        if (root / 'example').is_symlink():
            raise ValueError('The example directory must not be a symbolic link')
        return synchronize_locked(root, branch, check, stage)
    finally:
        os.close(descriptor)


def synchronize_locked(root: Path, branch: str, check: bool, stage: bool) -> bool:
    if branch is None:
        branch = source_branch(root)
    version_path = root / 'package.json'
    inputs = {version_path: snapshot(version_path)}
    version = json.loads(inputs[version_path][0])['version']
    if not isinstance(version, str) or not re.fullmatch(r'\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?', version):
        raise ValueError('package.json version must be a semantic version')
    suffix = line_suffix(root, branch, inputs)
    pattern = re.compile(
        r'(?m)^(\s*image:\s*["\']?mwaeckerlin/nextcloud:)'
        r'(nginx|php-fpm|notify-push|signaling|janus|coturn|appapi-harp)'
        r'(?:-nc\d+)?(?:-v[0-9A-Za-z.+-]+)?(?=["\']?\s*(?:#.*)?$)'
    )
    files = [root / 'example/docker-compose.yml', *sorted((root / 'example').glob('docker-compose.*.yml'))]
    updates = []
    total = 0
    for path in files:
        previous = snapshot(path)
        inputs[path] = previous
        content = previous[0].decode('utf-8')
        updated, count = pattern.subn(lambda match: match[1] + match[2] + suffix + '-v' + version, content)
        total += count
        if content != updated:
            updates.append((path, previous, updated))
    if total == 0:
        raise ValueError('The example contains no Nextcloud component images')
    for path, previous in inputs.items():
        unchanged(path, previous)
    if not updates:
        print(f'Example images match {branch}, version {version}')
        return True
    if check:
        print(f'Example image tags differ from {branch}, version {version}. Run npm run sync:examples.', file=sys.stderr)
        return False
    for path, previous, updated in updates:
        descriptor, temporary = tempfile.mkstemp(prefix=path.name + '.', dir=path.parent)
        try:
            with os.fdopen(descriptor, 'w') as output:
                output.write(updated)
                output.flush()
                os.fsync(output.fileno())
            os.chmod(temporary, stat.S_IMODE(previous[1][-1]))
            for source, expected in inputs.items():
                unchanged(source, expected)
            os.replace(temporary, path)
            inputs[path] = snapshot(path)
            if inputs[path][0] != updated.encode('utf-8'):
                raise ValueError('A concurrent change to the updated example was preserved: ' + str(path))
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    if stage and os.environ.get('npm_config_git_tag_version', 'true').lower() not in ('', 'false') \
            and git_output(root, ['rev-parse', '--is-inside-work-tree']) == 'true':
        for path, previous in inputs.items():
            unchanged(path, previous)
        result = subprocess.run(['git', '-C', str(root), 'add', '--',
                                 *[str(path.relative_to(root)) for path, _, _ in updates]],
                                capture_output=True, text=True, timeout=10)
        if result.returncode:
            raise ValueError('Cannot stage the updated own example files: ' + result.stderr.strip())
    print(f'Updated {total} example images for {branch}, version {version}')
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--branch')
    parser.add_argument('--check', action='store_true')
    parser.add_argument('--stage', action='store_true', help='Stage only updated own examples for npm version')
    args = parser.parse_args()
    try:
        return 0 if synchronize(args.root, args.branch, args.check, args.stage) else 1
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print(f'Cannot synchronize example image tags: {error}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
