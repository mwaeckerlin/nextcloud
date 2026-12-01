"""Evaluate the selected administration warning selector in actual Chromium."""
import hashlib
import json
import os
from pathlib import Path
import sys

from playwright.sync_api import sync_playwright

HTML = '''<!doctype html><html lang="en"><title>Administration selector fixture</title><body>
<ul>
  <li class="settings-setup-checks-item settings-setup-checks-item--warning">Modern warning</li>
  <li class="settings-setup-checks-item settings-setup-checks-item--error">Modern error</li>
</ul>
<div class="notecard--warning">Legacy hyphen warning</div>
<div class="notecard--error">Legacy hyphen error</div>
<div class="notecard warning">Legacy card warning</div>
<div class="notecard error">Legacy card error</div>
<div class="toast-error">Toast error</div>
<div class="toast-warning">Toast warning</div>
<div class="toastify toast-error">Toastify error</div>
<ul id="security-warning"><li class="warning">Legacy overview warning</li><li class="error">Legacy overview error</li></ul>
<div class="setup-check--warning">Legacy setup warning</div>
<div class="setup-check--error">Legacy setup error</div>
<section hidden>
  <div class="settings-setup-checks-item--warning">Hidden modern warning</div>
  <div class="settings-setup-checks-item--error">Hidden modern error</div>
  <div class="notecard--warning">Hidden legacy warning</div>
  <div class="setup-check--error">Hidden legacy error</div>
</section>
</body></html>'''
EXPECTED = ['Modern warning', 'Modern error', 'Legacy hyphen warning', 'Legacy hyphen error',
            'Legacy card warning', 'Legacy card error', 'Toast error', 'Toast warning', 'Toastify error',
            'Legacy overview warning', 'Legacy overview error', 'Legacy setup warning', 'Legacy setup error']


def main():
    fixture = json.loads(Path(sys.argv[1]).read_text())
    if (fixture.get('isolated') is not True or not fixture.get('owner')
            or fixture['owner'] != os.environ.get('NEXTCLOUD_TEST_OWNER')):
        raise RuntimeError('The selector probe requires its attributed isolated browser fixture')
    if hashlib.sha256(fixture['findings'].encode()).hexdigest() != fixture['findings_sha256']:
        raise RuntimeError('The selected warning expression differs from its recorded source')
    if os.getuid() == 0:
        raise RuntimeError('The selector probe requires the non-root browser user')
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            page = browser.new_page()
            page.set_content(HTML)
            observed = page.evaluate(fixture['findings'])
            if observed != EXPECTED:
                raise AssertionError('The actual administration selector missed or added findings: '
                                     + json.dumps({'expected': EXPECTED, 'observed': observed}))
            print('Office selector DOM verified: ' + json.dumps({
                'source_sha256': fixture['source_sha256'], 'uid': os.getuid(),
                'findings': len(observed), 'hidden_findings': 0}), flush=True)
        finally:
            browser.close()


if __name__ == '__main__':
    main()
