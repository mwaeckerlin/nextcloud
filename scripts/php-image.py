#!/usr/bin/env python3
"""Name the PHP image that the php-fpm image builds on.

A Nextcloud release refuses the PHP versions outside the range that its file
lib/versioncheck.php names, so the image is the newest published
`<repository>:<major>.<minor>` that the release still accepts. The release is the
file `ARG SOURCE_FILE` of php-fpm/Dockerfile names, read from the Nextcloud download
server. A Dockerfile whose `ARG PHP_FPM_IMAGE` already carries a tag keeps that tag
(the pins of the old branches), and the script prints nothing for it.

Prints `PHP_FPM_IMAGE=<image>`, a line the pre-build command of the shared workflow
appends to $GITHUB_ENV and the compose file takes as a build argument.

Usage: scripts/php-image.py [--dockerfile FILE] [--source FILE-OR-URL] [--docker COMMAND]
"""
import argparse
import re
import subprocess
import sys
import tarfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RELEASES = 'https://download.nextcloud.com/server/releases/'
MEMBER = 'lib/versioncheck.php'
ABSENT = ('no such manifest', 'manifest unknown')
MEMBERS = ('nextcloud/' + MEMBER, MEMBER)


def argument(dockerfile, name):
    """The default of `ARG <name>=...` in the Dockerfile, None where it has none."""
    found = re.search(r'^ARG\s+' + re.escape(name) + r'="?([^"\s]*)"?\s*$', dockerfile, re.MULTILINE)
    return found[1] if found else None


def version_check(source):
    """The text of lib/versioncheck.php of the release archive `source` (a file or an address), read from the
    stream until the file is found."""
    stream = urllib.request.urlopen(source, timeout=120) if '://' in source else open(source, 'rb')
    with stream, tarfile.open(fileobj=stream, mode='r|bz2') as archive:
        for member in archive:
            if member.name in MEMBERS:
                return archive.extractfile(member).read().decode('utf-8', 'replace')
    raise ValueError(source + ' holds no ' + MEMBER)


def minor(identifier):
    """(8, 6) for the PHP_VERSION_ID 80600."""
    return identifier // 10000, identifier % 10000 // 100


def php_range(text):
    """The lowest accepted PHP version and the first refused one as (major, minor); the first refused one is None where
    the release names none. The release refuses with `PHP_VERSION_ID < N` below its range and `PHP_VERSION_ID >= N` from
    the end of it."""
    lower = upper = None
    for operator, number in re.findall(r'PHP_VERSION_ID\s*(<=|>=|<|>)\s*(\d{5,6})\b', text):
        number = int(number)
        if operator == '<':
            lower = max(lower or 0, number)
        elif operator == '<=':
            lower = max(lower or 0, number + 1)
        elif operator == '>=':
            upper = min(upper or number, number)
        else:
            upper = min(upper or number + 1, number + 1)
    if lower is None:
        raise ValueError('lib/versioncheck.php names no lowest PHP version: ' + text[:400])
    return minor(lower), (minor(upper) if upper is not None else None)


def published(image, docker):
    """True where the registry has the image; a lookup that fails for another reason than a missing tag is an error."""
    run = subprocess.run([docker, 'manifest', 'inspect', image], capture_output=True, text=True, timeout=120)
    if run.returncode == 0:
        return True
    error = (run.stdout + run.stderr).strip()
    if any(text in error.lower() for text in ABSENT):
        return False
    raise RuntimeError(image + ' cannot be looked up: ' + error)


def newest(repository, lowest, refused, docker):
    """The newest published `<repository>:<x.y>` from `lowest` up to, not including, `refused`."""
    if refused is None:
        return repository
    candidates = []
    major, number = refused
    while (major, number) > lowest:
        number -= 1
        if number < 0:
            major, number = major - 1, 30
        if (major, number) >= lowest:
            candidates.append((major, number))
    for major, number in candidates:
        image = f'{repository}:{major}.{number}'
        if published(image, docker):
            return image
    raise ValueError(f'{repository} has no published tag from PHP {lowest[0]}.{lowest[1]} to '
                     f'{refused[0]}.{refused[1]}, which the release refuses')


def choose(dockerfile, source=None, docker='docker'):
    """The image for the Dockerfile text: None where it keeps its own tag, else the newest published one in range."""
    image = argument(dockerfile, 'PHP_FPM_IMAGE')
    if image is None:
        raise ValueError('php-fpm/Dockerfile has no ARG PHP_FPM_IMAGE')
    if ':' in image.rsplit('/', 1)[-1]:
        return None
    if source is None:
        source_file = argument(dockerfile, 'SOURCE_FILE')
        if source_file is None:
            raise ValueError('php-fpm/Dockerfile has no ARG SOURCE_FILE')
        source = RELEASES + source_file
    lowest, refused = php_range(version_check(source))
    return newest(image, lowest, refused, docker)


def main(arguments=None):
    options = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    options.add_argument('--dockerfile', type=Path, default=ROOT / 'php-fpm/Dockerfile')
    options.add_argument('--source', help='the release archive, a file or an address; default: the download of its SOURCE_FILE')
    options.add_argument('--docker', default='docker')
    selected = options.parse_args(arguments)
    image = choose(selected.dockerfile.read_text(), selected.source, selected.docker)
    if image is None:
        print('php-fpm/Dockerfile names its PHP image itself', file=sys.stderr)
        return 0
    print('PHP_FPM_IMAGE=' + image)
    print('the PHP image of the php-fpm image is ' + image, file=sys.stderr)
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (ValueError, RuntimeError, OSError, tarfile.TarError, subprocess.TimeoutExpired) as error:
        print('php-image: ' + str(error), file=sys.stderr)
        raise SystemExit(1)
