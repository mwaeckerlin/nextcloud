"""OpenID Connect journeys in a real browser against Nextcloud and Authentik.

One journey per call. Standard input carries one JSON object with the case
and its settings, standard output one JSON line with the observed result.
"""
import json
import re
import sys

from playwright.sync_api import sync_playwright

TIMEOUT = 90_000


class JourneyFailure(RuntimeError):
    pass


def authenticate(page, settings):
    """Sign in at the identity provider with the test user."""
    page.wait_for_url(lambda url: settings['authentik'] in url, timeout=TIMEOUT)
    field = page.locator('input[name="uidField"]')
    field.wait_for(state='visible', timeout=TIMEOUT)
    field.fill(settings['user'])
    submit = page.get_by_role('button', name=re.compile(r'^(Continue|Log in)$'))
    submit.click()
    # the identification page keeps an invisible password field for password managers, so the field of
    # the password stage is the one with its label
    page.get_by_text('Not you?').wait_for(state='visible', timeout=TIMEOUT)
    password = page.get_by_label('Password', exact=True)
    password.wait_for(state='visible', timeout=TIMEOUT)
    password.fill(settings['password'])
    password.press('Enter')


def visible_text(page):
    """The text of the page including the shadow DOM of the identity provider's flow."""
    return re.sub(r'\s+', ' ', page.evaluate("""() => {
        const out = []
        const walk = (node) => {
            if (node.nodeType === 3 && node.textContent.trim()) out.push(node.textContent.trim())
            if (node.shadowRoot) walk(node.shadowRoot)
            node.childNodes.forEach(walk)
        }
        walk(document.body)
        return out.join(' ')
    }""")).strip()


def close_wizard(page):
    """The first login of a user opens a welcome dialog that takes every click."""
    # the id stands on the mount point and on the dialog; only the dialog takes the key
    dialog = '#firstrunwizard[role="dialog"]'
    try:
        page.wait_for_selector(dialog, state='visible', timeout=8_000)
    except Exception:
        return
    page.locator(dialog).focus()
    page.keyboard.press('Escape')
    try:
        page.wait_for_selector(dialog, state='detached', timeout=10_000)
    except Exception:
        # the dialog stays on some runners: the route its close calls, then the page again
        page.evaluate("""async () => (await fetch(OC.generateUrl('/apps/firstrunwizard/wizard'),
            {method: 'DELETE', headers: {requesttoken: OC.requestToken}})).status""")
        page.reload(wait_until='domcontentloaded')
        page.wait_for_selector(dialog, state='detached', timeout=15_000)


def identity(page):
    """The user the session cookie of this page authenticates, as OCS reports it."""
    answer = page.evaluate("""async () => {
        const response = await fetch('/ocs/v2.php/cloud/user?format=json',
            {headers: {'OCS-APIRequest': 'true'}, credentials: 'same-origin'})
        return {status: response.status, body: response.ok ? await response.json() : null}
    }""")
    if answer['status'] != 200:
        return None
    data = answer['body']['ocs']['data']
    return {'uid': data['id'], 'displayname': data.get('displayname'), 'email': data.get('email'),
            'groups': sorted(data.get('groups', []))}


def provider_link(page, settings):
    return page.locator('a', has_text=settings['provider'])


def in_files(page):
    page.wait_for_url(re.compile(r'/apps/files'), timeout=TIMEOUT)
    close_wizard(page)
    page.wait_for_selector('#app-content-vue, .files-list', state='visible', timeout=TIMEOUT)


def open_login(page, settings, target='/index.php/apps/files/'):
    page.goto(settings['nextcloud'] + target, wait_until='domcontentloaded', timeout=TIMEOUT)
    page.wait_for_url(re.compile(r'/login'), timeout=TIMEOUT)


def login_page(page, settings):
    open_login(page, settings)
    page.wait_for_selector('input[name="user"]', state='visible', timeout=TIMEOUT)
    return {'oidc_link': provider_link(page, settings).count() > 0,
            'local_form': page.locator('input[name="user"]').is_visible()}


def oidc_login(page, settings):
    open_login(page, settings)
    link = provider_link(page, settings)
    link.first.wait_for(state='visible', timeout=TIMEOUT)
    link.first.click()
    authenticate(page, settings)
    in_files(page)
    # the address the journey started with, with its scheme: a login over plain http stays on http
    if not page.url.startswith(settings['nextcloud'] + '/'):
        raise JourneyFailure('the login ended at another address than ' + settings['nextcloud'] + ': ' + page.url)
    session = identity(page)
    if session is None:
        raise JourneyFailure('the session of the OpenID Connect login is not accepted by the OCS API')
    return session


def local_login(page, settings):
    open_login(page, settings)
    page.fill('input[name="user"]', 'admin')
    page.fill('input[name="password"]', settings['admin_password'])
    page.click('button[type="submit"]')
    in_files(page)
    session = identity(page)
    if session is None or session['uid'] != 'admin':
        raise JourneyFailure('the local login of the administrator is not accepted: ' + json.dumps(session))
    return session


def only_login(page, settings):
    page.goto(settings['nextcloud'] + '/index.php/apps/files/', wait_until='domcontentloaded', timeout=TIMEOUT)
    page.wait_for_url(lambda url: settings['authentik'] in url, timeout=TIMEOUT)
    page.goto(settings['nextcloud'] + '/index.php/login?direct=1', wait_until='domcontentloaded', timeout=TIMEOUT)
    page.wait_for_selector('input[name="user"]', state='visible', timeout=TIMEOUT)
    if settings['authentik'] in page.url:
        raise JourneyFailure('login?direct=1 was redirected to the identity provider')
    page.fill('input[name="user"]', 'admin')
    page.fill('input[name="password"]', settings['admin_password'])
    page.click('button[type="submit"]')
    page.wait_for_url(lambda url: '/login' not in url and settings['nextcloud'] in url, timeout=TIMEOUT)
    close_wizard(page)
    session = identity(page)
    if session is None or session['uid'] != 'admin':
        raise JourneyFailure('the direct login of the administrator is not accepted: ' + json.dumps(session))
    return {'session': session}


def refused_login(page, settings):
    open_login(page, settings)
    link = provider_link(page, settings)
    link.first.wait_for(state='visible', timeout=TIMEOUT)
    link.first.click()
    authenticate(page, settings)
    page.wait_for_url(lambda url: settings['nextcloud'] in url, timeout=TIMEOUT)
    page.wait_for_load_state('domcontentloaded')
    text = re.sub(r'\s+', ' ', page.inner_text('body')).strip()
    if identity(page) is not None:
        raise JourneyFailure('a login with a wrong client secret created a session')
    return {'url': page.url, 'text': text[:600]}


def insecure_refused(page, settings):
    """A login over plain http that user_oidc refuses before it forwards to the identity provider."""
    open_login(page, settings)
    link = provider_link(page, settings)
    link.first.wait_for(state='visible', timeout=TIMEOUT)
    link.first.click()
    page.get_by_text('You must access Nextcloud with HTTPS to use OpenID Connect').first.wait_for(state='visible', timeout=TIMEOUT)
    if not page.url.startswith(settings['nextcloud'] + '/'):
        raise JourneyFailure('the refused login left ' + settings['nextcloud'] + ': ' + page.url)
    if identity(page) is not None:
        raise JourneyFailure('a login over plain http without the setting created a session')
    return {'url': page.url, 'text': re.sub(r'\s+', ' ', page.inner_text('body')).strip()[:600]}


JOURNEYS = {'login-page': login_page, 'oidc-login': oidc_login, 'local-login': local_login,
            'only-login': only_login, 'refused-login': refused_login, 'insecure-refused': insecure_refused}


def main():
    settings = json.load(sys.stdin)
    journey = JOURNEYS[settings['case']]
    with sync_playwright() as playwright:
        # Chromium would otherwise try https first for an http address, and the TLS front answers there
        browser = playwright.chromium.launch(args=['--ignore-certificate-errors-spki-list=' + settings['spki'],
                                                   '--disable-features=HttpsUpgrades'])
        try:
            context = browser.new_context(viewport={'width': 1400, 'height': 900})
            context.set_default_timeout(TIMEOUT)
            page = context.new_page()
            try:
                result = journey(page, settings)
            except Exception as error:
                excerpt = visible_text(page)[:600] if not page.is_closed() else ''
                raise JourneyFailure(f'{type(error).__name__}: {str(error)[:300]} at {page.url[:120]}: {excerpt[-300:]}') from error
        finally:
            browser.close()
    print(json.dumps({'case': settings['case'], 'passed': True, 'result': result}))


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        print(json.dumps({'passed': False, 'error': str(error)}))
        raise SystemExit(1)
