"""Office in a real browser: opens a document in Collabora through Nextcloud,
types a text, saves it, and reads the saved file back over WebDAV.

The browser runs in the network of the host and opens Nextcloud under the
address a user types (NC_URL, e.g. http://localhost:8824/nextcloud), so the
public WOPI URL, the Collabora iframe and its WebSocket /cool/.../ws all go
through nginx the way they do for a user.

Environment: NC_URL, NC_USER, NC_PASSWORD, FILE_ID, DAV_URL (the document).
"""

import base64
import io
import os
import sys
import time
import urllib.request
import zipfile

SCREENSHOT = '/tmp/office-failure.png'


def fail(page, reason):
    page.screenshot(path=SCREENSHOT, full_page=True)
    print(f'office: {reason}', file=sys.stderr)
    raise OfficeFailure(reason)


def saved_text(settings):
    """Text of content.xml in the document as WebDAV delivers it now."""
    USER = settings['NC_USER']
    PASSWORD = settings['NC_PASSWORD']
    DAV_URL = settings['DAV_URL']
    auth = base64.b64encode(f'{USER}:{PASSWORD}'.encode()).decode()
    request = urllib.request.Request(DAV_URL, headers={'Authorization': f'Basic {auth}'})
    data = urllib.request.urlopen(request, timeout=20).read()
    if not data.startswith(b'PK'):
        return ''
    return zipfile.ZipFile(io.BytesIO(data)).read('content.xml').decode('utf-8', 'replace')

class OfficeFailure(RuntimeError):
    pass


def run(playwright, browser, settings):
    NC_URL = settings['NC_URL'].rstrip('/')
    USER = settings['NC_USER']
    PASSWORD = settings['NC_PASSWORD']
    FILE_ID = settings['FILE_ID']
    TEXT = f'Office e2e {int(time.time())}'
    context = browser.new_context(viewport={'width': 1400, 'height': 900})
    page = context.new_page()
    try:
        page.goto(f'{NC_URL}/index.php/login', wait_until='domcontentloaded', timeout=120_000)
        page.fill('input[name="user"]', USER)
        page.fill('input[name="password"]', PASSWORD)
        page.click('button[type="submit"]')
        page.wait_for_url(lambda url: '/login' not in url, timeout=60_000)

        # Nextcloud 30 and 31 greet the first login of a user with the first-run
        # wizard over the whole page, which takes every click. Its own close button
        # is hidden, so the user closes it with Escape, and the wizard stores that
        # it was seen; this happens before Collabora takes the keyboard focus
        try:
            page.wait_for_selector('#firstrunwizard[role="dialog"]', state='visible', timeout=15_000)
        except Exception:
            pass
        else:
            page.locator('#firstrunwizard[role="dialog"]').focus()
            page.keyboard.press('Escape')
            try:
                page.wait_for_selector('#firstrunwizard[role="dialog"]', state='detached', timeout=15_000)
            except Exception:
                # the route the close of the wizard calls, then the page again
                status = page.evaluate("""async () => (await fetch(OC.generateUrl('/apps/firstrunwizard/wizard'),
                    {method: 'DELETE', headers: {requesttoken: OC.requestToken}})).status""")
                print(f'office: the first-run wizard did not close on Escape; its close route answered {status}')
                page.reload(wait_until='domcontentloaded')
                page.wait_for_timeout(5000)
                if page.locator('#firstrunwizard[role="dialog"]').is_visible():
                    fail(page, 'the first-run wizard of Nextcloud stays open after Escape and its close route')

        # the page loads Collabora into an iframe, so its load event can take
        # long; the frame is awaited below
        try:
            page.goto(f'{NC_URL}/index.php/f/{FILE_ID}', wait_until='domcontentloaded', timeout=120_000)
        except Exception as error:
            fail(page, f'/f/{FILE_ID} delivered no page within 120s: {error}')
        deadline = time.time() + 120
        frame = None
        while True:
            frame = next((f for f in page.frames if '/browser/' in f.url and 'cool.html' in f.url), None)
            if frame is not None or time.time() >= deadline:
                break
            page.wait_for_timeout(1000)
        if frame is None:
            fail(page, 'no Collabora frame (cool.html) within 120s; frames: '
                 + ', '.join(f.url for f in page.frames))

        # the document canvas appears once the WebSocket to Collabora is up and
        # the document is loaded
        try:
            canvas = frame.wait_for_selector('#document-canvas', state='visible', timeout=120_000)
        except Exception as error:
            fail(page, f'Collabora shows no document within 120s: {error}')
        # Collabora greets a first-time user with a welcome dialog over the
        # document; close it as the user would
        try:
            frame.wait_for_selector('.iframe-welcome-wrap', state='visible', timeout=15_000)
            page.keyboard.press('Escape')
            frame.wait_for_selector('.iframe-welcome-wrap', state='detached', timeout=5_000)
        except Exception:
            frame.evaluate("document.querySelectorAll('.iframe-welcome-wrap').forEach(e => e.remove())")
        # newer releases show an onboarding tour instead, whose overlay takes every
        # click on the document until the user presses «Skip»
        try:
            frame.click('#onboarding-skip-button', timeout=15_000)
            frame.wait_for_selector('#modal-dialog-onboarding-tour-overlay', state='detached', timeout=10_000)
        except Exception:
            pass
        page.wait_for_timeout(2000)
        canvas.click()
        page.keyboard.type(TEXT, delay=50)
        page.keyboard.press('Control+s')

        deadline = time.time() + 90
        while TEXT not in saved_text(settings):
            if time.time() > deadline:
                fail(page, f'the saved document does not contain "{TEXT}" within 90s')
            page.wait_for_timeout(3000)

        print(f'office: Collabora opened, edited and saved the document: "{TEXT}"')
    finally:
        context.close()


def main():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            run(playwright, browser, dict(os.environ))
        except OfficeFailure:
            return 1
        finally:
            browser.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
