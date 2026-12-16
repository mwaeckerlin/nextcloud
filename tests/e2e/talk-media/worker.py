"""Keep one real browser for Janus forwarding and an authenticated Talk call."""

import base64
import ipaddress
import json
from pathlib import Path
import re
import secrets
import socket
import sys
import time
from urllib.parse import quote, urlsplit

from playwright.sync_api import sync_playwright


DIRECTORY = Path(__file__).resolve().parent


class ProbeError(RuntimeError):
    pass


def private_endpoint(value, schemes):
    parts = urlsplit(value)
    if parts.scheme not in schemes or not parts.hostname or parts.username or parts.password:
        raise ProbeError('The media test requires a private fixture endpoint without credentials in its URL')
    addresses = {result[4][0] for result in socket.getaddrinfo(parts.hostname, parts.port)}
    if not addresses or any(not (ipaddress.ip_address(address).is_private
                                 or ipaddress.ip_address(address).is_loopback) for address in addresses):
        raise ProbeError('The media test refuses an endpoint outside the private fixture networks')
    return parts


def fixture_from(path):
    fixture = json.loads(path.read_text(encoding='utf-8'))
    if fixture.get('isolated') is not True or not fixture.get('owner') or not fixture.get('compose_project'):
        raise ProbeError('The media test requires an explicitly isolated, attributed Compose fixture')
    private_endpoint(fixture['nc_url'], {'http', 'https'})
    private_endpoint(fixture['janus_url'], {'ws', 'wss'})
    if not fixture.get('janus_ips'):
        raise ProbeError('The media test requires the inspected IP addresses of its Janus container')
    advertised = fixture.get('janus_advertised_ips', [])
    if not isinstance(advertised, list):
        raise ProbeError('The configured Janus media addresses must be an explicit list')
    try:
        if any(not isinstance(address, str) or '%' in address for address in advertised + fixture['janus_ips']):
            raise ValueError('Media addresses must be unscoped numeric strings')
        advertised = [str(ipaddress.ip_address(address)) for address in advertised]
        media = [ipaddress.ip_address(address) for address in fixture['janus_ips']]
    except (TypeError, ValueError) as error:
        raise ProbeError('The configured Janus media addresses must be numeric IPv4 or IPv6 addresses') from error
    if not set(advertised).issubset({str(address) for address in media}):
        raise ProbeError('An advertised Janus address is missing from the inspected media address list')
    for address in media:
        if not address.is_private and str(address) not in advertised:
            raise ProbeError('A public Janus media address must be explicitly configured by its owned container')
    fixture['janus_ips'] = [str(address) for address in media]
    fixture['janus_advertised_ips'] = advertised
    output = Path(fixture.get('output_directory', '/tmp/talk-media-results')).resolve()
    if not output.is_relative_to('/tmp') or output == Path('/tmp'):
        raise ProbeError('Media screenshots and results must remain in their private temporary directory')
    output.mkdir(parents=True, exist_ok=True)
    fixture['output_directory'] = output
    fixture['nc_url'] = fixture['nc_url'].rstrip('/')
    fixture['timeout_ms'] = int(fixture.get('timeout_ms', 120000))
    if fixture['timeout_ms'] <= 0:
        raise ProbeError('The media deadline must be positive')
    return fixture


INSTRUMENT_PEERS = """(forceRelay = false) => {
  const NativePeerConnection = window.RTCPeerConnection
  window.__talkMediaPeers = []
  // every creation, state change and close of a peer connection with its time, so that a call that delivered media and
  // lost it names the peer connection that was replaced and what ended it
  window.__talkMediaEvents = []
  const record = (peer, event, detail) => window.__talkMediaEvents.push({ at: new Date().toISOString(),
    peer: window.__talkMediaPeers.indexOf(peer), event, connection: peer.connectionState, ice: peer.iceConnectionState,
    signaling: peer.signalingState, detail })
  window.RTCPeerConnection = class extends NativePeerConnection {
    constructor(...args) {
      if (forceRelay) args[0] = { ...(args[0] ?? {}), iceTransportPolicy: 'relay' }
      super(...args)
      window.__talkMediaPeers.push(this)
      record(this, 'created', (args[0]?.iceServers ?? []).map(server => [].concat(server.urls ?? []).join(' ')).join(' | '))
      this.addEventListener('connectionstatechange', () => record(this, 'connectionstatechange'))
      this.addEventListener('iceconnectionstatechange', () => record(this, 'iceconnectionstatechange'))
      this.addEventListener('icegatheringstatechange', () => record(this, 'icegatheringstatechange'))
      this.addEventListener('icecandidateerror', event => record(this, 'icecandidateerror',
        [event.errorCode, event.errorText, event.url].join(' ')))
    }
    close() {
      record(this, 'close')
      return super.close()
    }
    setConfiguration(configuration) {
      super.setConfiguration(forceRelay ? { ...configuration, iceTransportPolicy: 'relay' } : configuration)
    }
  }
}"""

TALK_STATS = """async expected => {
  const result = { sentBytes: 0, receivedBytes: 0, receivedSamples: 0, audioEnergy: 0,
    sentVideoBytes: 0, receivedVideoBytes: 0, framesDecoded: 0, remoteAddresses: [], localCandidateTypes: [] }
  for (const peer of window.__talkMediaPeers ?? []) {
    if (peer.connectionState !== 'connected') continue
    const report = await peer.getStats()
    const values = [...report.values()]
    const selected = values.filter(stat => stat.type === 'transport' && stat.selectedCandidatePairId)
      .map(stat => report.get(stat.selectedCandidatePairId))
    const pairs = selected.length ? selected : values.filter(stat => stat.type === 'candidate-pair' && stat.nominated && stat.state === 'succeeded')
    const remote = pairs.map(pair => report.get(pair.remoteCandidateId))
      .map(candidate => candidate?.address ?? candidate?.ip).filter(Boolean)
    if (!remote.some(address => expected.includes(address))) continue
    result.remoteAddresses.push(...remote)
    result.localCandidateTypes.push(...pairs.map(pair => report.get(pair.localCandidateId)?.candidateType).filter(Boolean))
    values.filter(stat => stat.kind === 'audio').forEach(stat => {
      stat.type === 'outbound-rtp' && (result.sentBytes += stat.bytesSent ?? 0)
      if (stat.type === 'inbound-rtp') {
        result.receivedBytes += stat.bytesReceived ?? 0
        result.receivedSamples += stat.totalSamplesReceived ?? 0
        result.audioEnergy += stat.totalAudioEnergy ?? 0
      }
    })
    values.filter(stat => stat.kind === 'video').forEach(stat => {
      stat.type === 'outbound-rtp' && (result.sentVideoBytes += stat.bytesSent ?? 0)
      if (stat.type === 'inbound-rtp') {
        result.receivedVideoBytes += stat.bytesReceived ?? 0
        result.framesDecoded += stat.framesDecoded ?? 0
      }
    })
  }
  return result
}"""


# every peer connection of the page with its states, its selected candidate pair and the media it carries: the
# diagnostic of a call that did not deliver audio and video
PEER_STATES = """async () => {
  const result = []
  for (const peer of window.__talkMediaPeers ?? []) {
    const entry = { connection: peer.connectionState, ice: peer.iceConnectionState, signaling: peer.signalingState,
      pair: null, media: [] }
    if (peer.connectionState !== 'closed') {
      const report = await peer.getStats()
      const values = [...report.values()]
      const transport = values.find(stat => stat.type === 'transport' && stat.selectedCandidatePairId)
      const pair = transport ? report.get(transport.selectedCandidatePairId) : null
      if (pair) {
        const local = report.get(pair.localCandidateId)
        const remote = report.get(pair.remoteCandidateId)
        entry.pair = { state: pair.state, local: [local?.candidateType, local?.protocol, local?.address ?? local?.ip],
          remote: [remote?.candidateType, remote?.protocol, remote?.address ?? remote?.ip] }
      }
      values.filter(stat => stat.type === 'inbound-rtp' || stat.type === 'outbound-rtp').forEach(stat => entry.media.push(
        [stat.type, stat.kind, stat.bytesReceived ?? stat.bytesSent ?? 0, stat.framesDecoded ?? null, stat.totalAudioEnergy ?? null]))
    }
    result.push(entry)
  }
  return result
}"""


# the state of a button that took no click: whether it is disabled, its title and label, the element in front of its
# centre, which takes a click in its place, and the markup of its parent element
BUTTON_STATE = """button => {
  const box = button.getBoundingClientRect()
  const front = document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2)
  const name = element => element.tagName.toLowerCase() + (element.id ? '#' + element.id : '')
    + (typeof element.className === 'string' && element.className.trim()
      ? '.' + element.className.trim().split(/\\s+/).join('.') : '')
  return { disabled: button.disabled, ariaDisabled: button.getAttribute('aria-disabled'), title: button.title,
    label: button.getAttribute('aria-label') || button.innerText.trim(),
    box: [box.left, box.top, box.width, box.height].map(Math.round),
    coveredBy: front && !button.contains(front) ? name(front) + ' ' + (front.innerText || '').trim().slice(0, 200) : null,
    parentHtml: button.parentElement ? button.parentElement.outerHTML : null }
}"""

# each capture of a failed click waits at most this long, so the evidence adds a few seconds to the failure at most
CAPTURE_TIMEOUT_MS = 3000
# the part of the parent markup the failure message carries; the whole markup goes into its file
PARENT_EXCERPT = 2000


def ocs(context, method, url, form=None, absent_ok=False):
    response = context.fetch(url, method=method, form=form,
                             headers={'OCS-APIRequest': 'true', 'Accept': 'application/json'})
    if absent_ok and response.status == 404:
        return None
    if not response.ok:
        raise ProbeError(f'The isolated Nextcloud fixture rejected {method} with HTTP {response.status}')
    try:
        document = response.json()['ocs']
    except (ValueError, KeyError, TypeError) as error:
        raise ProbeError('Nextcloud returned no OCS result for the media fixture') from error
    if document['meta'].get('statuscode') not in (100, 200, 201):
        raise ProbeError(f"The media fixture returned OCS status {document['meta'].get('statuscode')}")
    return document.get('data')


class BrowserWorker:
    def __init__(self, fixture, playwright):
        self.fixture = fixture
        self.playwright = playwright
        self.redactions = [fixture['admin_password'], base64.b64encode(
            f"{fixture['admin_user']}:{fixture['admin_password']}".encode()).decode()]
        # the full Chromium in its new headless mode: the headless shell the default would start offers
        # no fake audio and video devices to a page
        self.browser = playwright.chromium.launch(channel='chromium', args=[
            '--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream',
            '--autoplay-policy=no-user-gesture-required', '--disable-background-timer-throttling',
            '--disable-renderer-backgrounding',
            # the container has the default 64 MB of shared memory, too little for decoded video
            '--disable-dev-shm-usage',
            # a newer Chromium asks for permission before a page reaches an address of the local network
            '--disable-features=LocalNetworkAccessChecks,BlockInsecurePrivateNetworkRequests,'
            'PrivateNetworkAccessSendPreflights,PrivateNetworkAccessRespectPreflightResults',
            '--unsafely-treat-insecure-origin-as-secure=' + fixture['nc_url'],
        ])

    def context(self):
        # Browser viewports are physical pixels in Playwright's API. The headless browser names itself
        # HeadlessChrome, which Talk reports as an unsupported browser and covers the call button with.
        agent = ('Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/'
                 + self.browser.version + ' Safari/537.36')
        return self.browser.new_context(permissions=['microphone', 'camera'], locale='en-US',
                                        viewport={'width': 1440, 'height': 1000}, user_agent=agent)

    def janus(self):
        context = self.context()
        page = context.new_page()
        console = []
        page.on('console', lambda message: console.append(message.text))
        try:
            page.route('http://127.0.0.1/media-client', lambda route: route.fulfill(
                content_type='text/html', body='<!doctype html><html lang="en"><title>Janus audio and video client</title><body></body></html>'))
            page.goto('http://127.0.0.1/media-client')
            page.add_script_tag(path=str(DIRECTORY / 'janus_client.js'))
            measurement = page.evaluate('settings => window.runJanusMediaProbe(settings)',
                                        {'url': self.fixture['janus_url'], 'timeout': self.fixture['timeout_ms']})
            if not all(measurement.get(name, 0) > 0 for name in
                       ('sentBytes', 'receivedBytes', 'receivedSamples', 'audioEnergy',
                        'sentVideoBytes', 'receivedVideoBytes', 'framesDecoded')):
                raise ProbeError('Janus did not deliver non-silent decoded audio and decoded video from publisher to subscriber')
            return measurement
        except Exception as error:
            try:
                page.screenshot(path=str(self.fixture['output_directory'] / 'janus-failure.png'), full_page=True)
            except Exception:
                pass
            raise ProbeError(str(error).splitlines()[0] + ' | console of the browser: '
                             + ' || '.join(console[-8:])) from error
        finally:
            context.close()

    def login(self, page, username, password):
        page.goto(self.fixture['nc_url'] + '/index.php/login', wait_until='domcontentloaded')
        page.locator('input[name="user"]').fill(username)
        page.locator('input[name="password"]').fill(password)
        page.locator('button[type="submit"]').click()
        page.wait_for_url(lambda address: '/login' not in address, timeout=self.fixture['timeout_ms'])
        # the id stands on the mount point and on the dialog; only the dialog takes the key
        wizard = page.locator('#firstrunwizard[role="dialog"]')
        if wizard.count() and wizard.is_visible():
            wizard.focus()
            page.keyboard.press('Escape')
            try:
                wizard.wait_for(state='hidden', timeout=10_000)
            except Exception:
                # the dialog stays on some runners: the route its close calls, then the page again
                page.evaluate("""async () => (await fetch(OC.generateUrl('/apps/firstrunwizard/wizard'),
                    {method: 'DELETE', headers: {requesttoken: OC.requestToken}})).status""")
                page.reload(wait_until='domcontentloaded')
                wizard.wait_for(state='hidden', timeout=self.fixture['timeout_ms'])

    def unclickable(self, page, button, error, name):
        """Why a visible button took no click: the messages of Talk, the state and title of the button, the element
        that covers its centre, what Playwright measured on each attempt, which its call log holds below the first
        line of the error, and the screenshot of the page and the markup of the button's parent element as files of
        the output directory, `<name>-call-button.png` and `<name>-call-button-parent.html`."""
        messages = ' | '.join(page.locator('.toastify').all_inner_texts())
        files = []
        parent = None
        try:
            # bounded, since the page default is the whole deadline of the journey
            state = button.evaluate(BUTTON_STATE, timeout=CAPTURE_TIMEOUT_MS)
            parent = state.pop('parentHtml', None)
            state = json.dumps(state)
        except Exception as problem:
            state = 'unreadable: ' + str(problem).splitlines()[0]
        if parent is not None:
            (self.fixture['output_directory'] / (name + '-call-button-parent.html')).write_text(parent, encoding='utf-8')
            files.append(name + '-call-button-parent.html')
        try:
            page.screenshot(path=str(self.fixture['output_directory'] / (name + '-call-button.png')), full_page=True,
                            timeout=CAPTURE_TIMEOUT_MS)
            files.append(name + '-call-button.png')
        except Exception as problem:
            files.append('no screenshot: ' + str(problem).splitlines()[0])
        lines = [line.strip().lstrip('- ').strip() for line in str(error).splitlines()] or [type(error).__name__]
        attempts = list(dict.fromkeys(line for line in lines[1:] if line and line != 'Call log:'))
        return ('messages on the page: ' + (messages or 'none') + '; ' + lines[0] + ' the button: ' + state
                + '; what Playwright measured: ' + (' / '.join(attempts)[-1500:] or 'nothing')
                + '; the parent element: ' + (parent[:PARENT_EXCERPT] if parent is not None else 'unreadable')
                + '; evidence in the output directory: ' + ', '.join(files))

    def join(self, page, name):
        initial = page.get_by_role('button', name=re.compile(r'^(Start|Join)( this)? call\b')).first
        initial.wait_for(state='visible', timeout=self.fixture['timeout_ms'])
        try:
            initial.click()
        except Exception as error:
            raise RuntimeError('The call button could not be clicked; '
                               + self.unclickable(page, initial, error, name)) from error
        page.wait_for_function("""() => [...document.querySelectorAll('.media-settings, button')].some(element =>
            element.getClientRects().length && (element.matches('.media-settings')
              || /^(Leave|End) call\\b/.test(element.getAttribute('aria-label') || element.innerText.trim())))""",
                               timeout=self.fixture['timeout_ms'])
        preview = page.locator('.media-settings').get_by_role(
            'button', name=re.compile(r'^(Start|Join)( this)? call\b')).first
        if preview.count() and preview.is_visible():
            preview.click()
        page.get_by_role('button', name=re.compile(r'^(Leave|End) call\b')).first.wait_for(
            state='visible', timeout=self.fixture['timeout_ms'])
        unmute = page.get_by_role('button', name=re.compile(
            r'(Enable|Unmute|Turn on).*microphone|microphone.*\bon\b', re.IGNORECASE)).first
        if unmute.count() and unmute.is_visible():
            unmute.click()
        enable_video = page.get_by_role('button', name=re.compile(
            r'^(Enable|Turn on|Start) (my |the )?(video|camera)(?:$|[ .(])', re.IGNORECASE)).first
        if enable_video.count() and enable_video.is_visible():
            enable_video.click()
        disable_video = page.get_by_role('button', name=re.compile(
            r'^(Disable|Turn off|Stop) (my |the )?(video|camera)(?:$|[ .(])', re.IGNORECASE)).first
        try:
            disable_video.wait_for(state='visible', timeout=self.fixture['timeout_ms'])
        except Exception as error:
            names = page.evaluate("""() => [...document.querySelectorAll('button, [role="button"]')]
                .filter(button => button.getClientRects().length)
                .map(button => button.getAttribute('aria-label') || button.innerText.trim()).filter(Boolean).slice(0, 120)""")
            devices = page.evaluate("""async () => {
                if (!navigator.mediaDevices) return 'no mediaDevices, secure context: ' + window.isSecureContext
                const listed = (await navigator.mediaDevices.enumerateDevices()).map(device => device.kind + ':' + device.label)
                let capture = 'capture works'
                try {
                  (await navigator.mediaDevices.getUserMedia({ audio: true, video: true })).getTracks().forEach(track => track.stop())
                } catch (problem) {
                  capture = 'capture fails: ' + problem.name
                }
                return listed.join(', ') + '; ' + capture + '; ' + navigator.userAgent
            }""")
            raise RuntimeError('The call has no button that switches the video off; the buttons of the page: '
                               + ' | '.join(names) + '; the media devices of the page: ' + devices) from error

    def stats(self, page):
        return page.evaluate(TALK_STATS, self.fixture['janus_ips'])

    def audible(self, page, relay=False):
        """Polls the statistics of the page until audio and video were delivered, and returns the measurement that
        showed it. The polling runs here: `page.wait_for_function` with an async function never polled, because the
        promise the function returns is truthy at once, so the old wait ended after its first evaluation and the
        measurement after it came a moment after the join, before any media had flowed (talk.media.calls and
        talk.media.relay-calls: the participant measured last had the audio samples of 0.3 seconds and no video)."""
        deadline = time.monotonic() + self.fixture['timeout_ms'] / 1000
        while True:
            measured = self.stats(page)
            if (measured['sentBytes'] > 0 and measured['receivedBytes'] > 0 and measured['receivedSamples'] > 0
                    and measured['audioEnergy'] > 0 and measured['sentVideoBytes'] > 0
                    and measured['receivedVideoBytes'] > 0 and measured['framesDecoded'] > 0
                    and (not relay or (measured['localCandidateTypes']
                                       and all(kind == 'relay' for kind in measured['localCandidateTypes'])))):
                return measured
            if time.monotonic() >= deadline:
                raise TimeoutError('The media did not arrive within ' + str(self.fixture['timeout_ms'])
                                   + ' ms; the last measurement: ' + json.dumps(measured))
            time.sleep(0.5)

    def diagnostic(self, page):
        """What the page knows of its peer connections: their states, the selected candidate pairs, the media they
        carry, and the events of every creation, state change and close with the time it happened."""
        try:
            return {'peers': page.evaluate(PEER_STATES), 'events': page.evaluate('() => window.__talkMediaEvents ?? []')}
        except Exception as problem:
            return {'unreadable': str(problem).splitlines()[0]}

    def talk(self, relay=False):
        variant = 'talk-relay' if relay else 'talk'
        base = self.fixture['nc_url']
        admin = self.playwright.request.new_context(http_credentials={
            'username': self.fixture['admin_user'], 'password': self.fixture['admin_password'], 'send': 'always'})
        suffix = secrets.token_hex(8)
        users = [('media-a-' + suffix, secrets.token_urlsafe(32) + 'Aa1!'),
                 ('media-b-' + suffix, secrets.token_urlsafe(32) + 'Aa1!')]
        self.redactions.extend(password for _, password in users)
        contexts = []
        pages = []
        room = None
        user_api = None
        outcomes = []
        cleanup_errors = []
        created_users = []
        try:
            for username, password in users:
                ocs(admin, 'POST', base + '/ocs/v1.php/cloud/users',
                    {'userid': username, 'password': password})
                created_users.append(username)
                ocs(admin, 'PUT', base + '/ocs/v1.php/cloud/users/' + quote(username, safe=''),
                    {'key': 'language', 'value': 'en'})
            user_api = self.playwright.request.new_context(http_credentials={
                'username': users[0][0], 'password': users[0][1], 'send': 'always'})
            room = ocs(user_api, 'POST', base + '/ocs/v2.php/apps/spreed/api/v4/room',
                       {'roomType': '2', 'roomName': 'Media verification ' + suffix})['token']
            ocs(user_api, 'POST', base + '/ocs/v2.php/apps/spreed/api/v4/room/' + room + '/participants',
                {'newParticipant': users[1][0], 'source': 'users'})
            handshakes = set()
            for participant, (username, password) in enumerate(users):
                context = self.context()
                context.add_init_script('(' + INSTRUMENT_PEERS + ')(' + json.dumps(relay) + ')')
                contexts.append(context)
                page = context.new_page()
                page.set_default_timeout(self.fixture['timeout_ms'])
                pages.append(page)

                def observe(socket, participant=participant):
                    if '/standalone-signaling/' not in socket.url:
                        return

                    def received(payload):
                        try:
                            frame = json.loads(payload)
                        except (ValueError, TypeError):
                            return
                        hello = frame.get('hello', {})
                        if frame.get('type') == 'hello' and 'mcu' in hello.get('server', {}).get('features', []):
                            handshakes.add(participant)

                    socket.on('framereceived', received)

                page.on('websocket', observe)
                self.login(page, username, password)
                page.goto(base + '/index.php/call/' + room, wait_until='domcontentloaded')
            for index, page in enumerate(pages):
                self.join(page, f'{variant}-participant-{index + 1}')
            for index, page in enumerate(pages):
                try:
                    measured = self.audible(page, relay=relay)
                except Exception as error:
                    raise ProbeError(str(error).splitlines()[0] + ' | participant ' + str(index + 1)
                                     + ' of the page, its peer connections and their events: '
                                     + json.dumps(self.diagnostic(page))) from error
                # what the peer connections of the page were doing at the moment of the measurement: a call that
                # delivered media and then reports none names the state change that ended it
                measured['diagnostic'] = self.diagnostic(page)
                if relay and (not measured.get('localCandidateTypes') or set(measured['localCandidateTypes']) != {'relay'}):
                    raise ProbeError('Both Talk participants must select a real TURN relay candidate; participant '
                                     + str(index + 1) + ' selected ' + json.dumps(measured.get('localCandidateTypes'))
                                     + ' | peer connections and their events: ' + json.dumps(measured['diagnostic']))
                outcomes.append(measured)
                page.screenshot(path=str(self.fixture['output_directory'] / f'{variant}-participant-{index + 1}.png'), full_page=True)
            if len(handshakes) < 2:
                raise ProbeError('Both Talk users must authenticate to the external signaling server with its media gateway enabled')
            for page in pages:
                page.get_by_role('button', name=re.compile(r'^(Leave|End) call\b')).first.click()
                page.wait_for_function("""() => (window.__talkMediaPeers ?? []).every(peer =>
                    !['connected', 'connecting'].includes(peer.connectionState))""",
                                       timeout=self.fixture['timeout_ms'])
            return {'participants': outcomes, 'authenticatedMediaHandshakes': len(handshakes), 'relayRequired': relay}
        except Exception:
            for index, page in enumerate(pages):
                page.screenshot(path=str(self.fixture['output_directory'] / f'{variant}-failure-{index + 1}.png'), full_page=True)
            raise
        finally:
            for context in contexts:
                context.close()
            if room is not None and user_api is not None:
                try:
                    ocs(user_api, 'DELETE', base + '/ocs/v2.php/apps/spreed/api/v4/room/' + room, absent_ok=True)
                except Exception as error:
                    cleanup_errors.append(str(error))
            if user_api is not None:
                user_api.dispose()
            for username in created_users:
                try:
                    ocs(admin, 'DELETE', base + '/ocs/v1.php/cloud/users/' + quote(username, safe=''), absent_ok=True)
                except Exception as error:
                    cleanup_errors.append(str(error))
            admin.dispose()
            if cleanup_errors:
                raise ProbeError('The owned Talk fixture could not be completely removed: ' + '; '.join(cleanup_errors))

    def close(self):
        self.browser.close()

    def redact(self, text):
        for value in self.redactions:
            text = text.replace(value, '[synthetic credential]')
        return text


def main(arguments):
    if len(arguments) != 1:
        raise ProbeError('Pass the isolated fixture JSON file to the media worker')
    fixture = fixture_from(Path(arguments[0]))
    with sync_playwright() as playwright:
        worker = BrowserWorker(fixture, playwright)
        try:
            print(json.dumps({'ready': True}), flush=True)
            for line in sys.stdin:
                command = json.loads(line)
                selected = command.get('case')
                if selected == 'close':
                    break
                try:
                    if selected not in ('janus', 'talk', 'talk-relay'):
                        raise ProbeError('The media case must be janus, talk or talk-relay')
                    result = worker.talk(relay=True) if selected == 'talk-relay' else getattr(worker, selected)()
                    print(json.dumps({'case': selected, 'passed': True, 'measurement': result}), flush=True)
                except Exception as error:
                    print(json.dumps({'case': selected, 'passed': False,
                                      'error': worker.redact(type(error).__name__ + ': ' + str(error))}), flush=True)
        finally:
            worker.close()


if __name__ == '__main__':
    try:
        main(sys.argv[1:])
    except Exception as error:
        print(json.dumps({'ready': False, 'error': type(error).__name__}), flush=True)
        raise SystemExit(1)
