"""Execute office and administration journeys with one persistent Chromium."""
import base64
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import re
import sys

import office_test
import admin_pages_test

RUNNERS = {'office': office_test.run, 'admin': admin_pages_test.run}


def configure(path=None):
    settings = {}
    if path is not None:
        path = Path(path).resolve()
        if not path.is_relative_to('/tmp'):
            raise ValueError('The office startup fixture must remain inside its private temporary directory')
        settings = json.loads(path.read_text())
        if not isinstance(settings, dict) or settings.get('isolated') is not True or any(
            not isinstance(settings.get(name), str) or not re.fullmatch(r'[A-Za-z0-9_.:-]+', settings[name])
            for name in ('owner', 'compose_project')):
            raise ValueError('The office startup fixture requires an isolated, attributed project')
    directory = Path(settings.get('output_directory', '/tmp/office-results')).resolve()
    if not directory.is_relative_to('/tmp') or directory == Path('/tmp'):
        raise ValueError('The office screenshots must remain inside their private temporary directory')
    directory.mkdir(parents=True, exist_ok=True)
    office_test.SCREENSHOT = str(directory / 'office-failure.png')
    admin_pages_test.SCREENSHOT = str(directory / 'admin-pages-failure.png')


def redact(text, settings):
    password = settings.get('NC_PASSWORD', '')
    if password:
        text = text.replace(password, '[synthetic credential]')
        authorization = base64.b64encode((settings.get('NC_USER', '') + ':' + password).encode()).decode()
        text = text.replace(authorization, '[synthetic authorization]')
    return text


def serve(playwright, browser, commands, output):
    print(json.dumps({'ready': True}), file=output, flush=True)
    for line in commands:
        selected = None
        settings = {}
        diagnostic = io.StringIO()
        try:
            command = json.loads(line)
            if not isinstance(command, dict):
                raise ValueError('The office worker requires a JSON command object')
            selected = command.get('case')
            if selected == 'close':
                return
            settings = command.get('settings', {})
            if not isinstance(settings, dict) or any(not isinstance(value, str) for value in settings.values()):
                settings = {}
                raise ValueError('The office worker requires string settings')
            if selected not in RUNNERS:
                raise ValueError('The office worker supports office, admin and close')
            required = {'NC_URL', 'NC_USER', 'NC_PASSWORD'}
            if selected == 'office':
                required.update(('FILE_ID', 'DAV_URL'))
            if any(not settings.get(name) for name in required):
                raise ValueError('The office journey lacks a required setting')
            with redirect_stdout(diagnostic), redirect_stderr(diagnostic):
                RUNNERS[selected](playwright, browser, settings)
            result = {'case': selected, 'passed': True, 'output': redact(diagnostic.getvalue(), settings)}
        except Exception as error:
            result = {'case': selected, 'passed': False,
                      'output': redact(diagnostic.getvalue(), settings),
                      'error': redact(type(error).__name__ + ': ' + str(error), settings)}
        print(json.dumps(result), file=output, flush=True)


def main(arguments=()):
    if len(arguments) > 1:
        raise ValueError('The office worker accepts one optional startup fixture file')
    configure(arguments[0] if arguments else None)
    from playwright.sync_api import sync_playwright
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            serve(playwright, browser, sys.stdin, sys.stdout)
        finally:
            browser.close()


if __name__ == '__main__':
    main(sys.argv[1:])
