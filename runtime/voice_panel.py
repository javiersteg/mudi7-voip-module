#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Private-LAN HTTPS console for the Mudi 7 community VoIP service."""

import argparse
from collections import deque
import hashlib
import hmac
import ipaddress
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import secrets
import signal
import socket
import ssl
import subprocess
import tempfile
import threading
import time

from configure import lan_interface, private_directory, private_write
from voice_admin import Busy, VoiceAdmin, fields

CONFIG = Path('/etc/mudi7-voip-panel')
STATIC = Path(__file__).resolve().parent / 'web'
PORT = 9443
COOKIE = '__Host-mudi_voip_session'
IDLE_SECONDS = 1800
ABSOLUTE_SECONDS = 28800
ITERATIONS = 600_000
ASSETS = {'/': ('index.html', 'text/html; charset=utf-8'),
          '/app.css': ('app.css', 'text/css; charset=utf-8'),
          '/app.js': ('app.js', 'text/javascript; charset=utf-8')}
SECURITY_HEADERS = {
    'Cache-Control': 'no-store',
    'Content-Security-Policy': ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
                                "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"),
    'Cross-Origin-Resource-Policy': 'same-origin',
    'X-Frame-Options': 'DENY',
    'X-Content-Type-Options': 'nosniff',
    'Referrer-Policy': 'no-referrer',
    'Permissions-Policy': 'camera=(), microphone=(), geolocation=()',
}


def password_record(password):
    salt = secrets.token_bytes(32)
    digest = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt, ITERATIONS)
    return {'salt': salt.hex(), 'digest': digest.hex()}


class Sessions:
    def __init__(self, record, clock=time.monotonic):
        self.salt, self.digest = (bytes.fromhex(record[key]) for key in ('salt', 'digest'))
        if len(self.salt) != 32 or len(self.digest) != 32:
            raise ValueError('invalid panel login record')
        self.clock = clock
        self.lock = threading.Lock()
        self.entries = {}
        self.attempts = deque(maxlen=12)

    def login(self, password, peer):
        now = self.clock()
        with self.lock:
            while self.attempts and now - self.attempts[0][0] >= 60:
                self.attempts.popleft()
            if len(self.attempts) >= 12 or sum(address == peer for _, address in self.attempts) >= 5:
                return None, True
            self.attempts.append((now, peer))
        if not isinstance(password, str) or not 1 <= len(password) <= 128:
            return None, False
        candidate = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), self.salt, ITERATIONS)
        if not hmac.compare_digest(self.digest, candidate):
            return None, False
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        with self.lock:
            self.entries = {key: value for key, value in self.entries.items() if self.valid(value, now)}
            if len(self.entries) >= 16:
                del self.entries[min(self.entries, key=lambda key: self.entries[key]['seen'])]
            self.entries[token] = {'csrf': csrf, 'created': now, 'seen': now, 'peer': peer}
            self.attempts = deque((row for row in self.attempts if row[1] != peer), maxlen=12)
        return token, False

    @staticmethod
    def valid(entry, now):
        return now - entry['seen'] < IDLE_SECONDS and now - entry['created'] < ABSOLUTE_SECONDS

    def get(self, token, peer, *, touch=False):
        with self.lock:
            entry = self.entries.get(token)
            if entry is None:
                return None
            now = self.clock()
            if not self.valid(entry, now):
                del self.entries[token]
                return None
            if entry['peer'] != peer:
                return None
            if touch:
                entry['seen'] = now
            return entry['csrf']

    def forget(self, token):
        with self.lock:
            self.entries.pop(token, None)


class PanelServer(ThreadingHTTPServer):
    daemon_threads = False
    request_queue_size = 12

    def __init__(self, address, network, device, context, sessions, admin):
        self.network = network
        self.tls = context
        self.sessions = sessions
        self.admin = admin
        self.slots = threading.BoundedSemaphore(8)
        self.assets = {url: ((STATIC / name).read_bytes(), content_type)
                       for url, (name, content_type) in ASSETS.items()}
        super().__init__(address, Handler, bind_and_activate=False)
        try:
            if device is not None:
                socket.if_nametoindex(device)
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, device.encode('ascii') + b'\0')
            self.socket.bind(self.server_address)
            self.server_address = self.socket.getsockname()
            self.server_name, self.server_port = self.server_address
            self.server_activate()
        except BaseException:
            self.server_close()
            raise
        self.authority = f'{address[0]}:{self.server_port}'
        self.origin = 'https://' + self.authority
        self.timeout = .5

    def verify_request(self, request, client_address):
        return ipaddress.IPv4Address(client_address[0]) in self.network

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            request.settimeout(5)
            with self.tls.wrap_socket(request, server_side=True) as secure:
                self.finish_request(secure, client_address)
        except (OSError, ssl.SSLError):
            pass
        finally:
            self.shutdown_request(request)
            self.slots.release()


class Handler(BaseHTTPRequestHandler):
    server_version = 'MudiVoIP'
    sys_version = ''

    def log_message(self, _format, *_args):
        # Requests can reveal session activity. Diagnostics are available in the UI.
        pass

    def respond(self, code, body, content_type='application/json', cookie=None):
        self.send_response(code)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Connection', 'close')
        for name, value in SECURITY_HEADERS.items():
            self.send_header(name, value)
        if cookie is not None:
            self.send_header('Set-Cookie', cookie)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)
        self.close_connection = True

    def data(self, code, value, cookie=None):
        self.respond(code, json.dumps(value, separators=(',', ':'), ensure_ascii=True).encode(), cookie=cookie)

    def send_error(self, code, message=None, explain=None):
        del message, explain
        self.error(code, self.responses.get(code, ('Invalid request',))[0])

    def error(self, code, message):
        self.data(code, {'error': message})

    def cookie_token(self):
        raw = self.headers.get('Cookie', '')
        if not raw or len(raw) > 2048:
            return ''
        cookie = SimpleCookie()
        try:
            cookie.load(raw)
        except CookieError:
            return ''
        return cookie[COOKIE].value if COOKIE in cookie else ''

    def get(self):
        if self.headers.get_all('Host') != [self.server.authority]:
            return self.error(400, 'Open the panel using the router LAN address shown during setup.')
        if self.path in self.server.assets:
            content, mime = self.server.assets[self.path]
            return self.respond(200, content, mime)
        token = self.cookie_token()
        csrf = self.server.sessions.get(token, self.client_address[0])
        if self.path == '/api/session':
            return self.data(200, {'authenticated': bool(csrf), **({'csrf': csrf} if csrf else {})})
        if self.path == '/api/state':
            if not csrf:
                return self.error(401, 'Sign in to continue.')
            try:
                return self.data(200, self.server.admin.snapshot())
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                return self.error(503, 'The voice service status is temporarily unavailable.')
        return self.error(404, 'Page not found.')

    do_GET = get
    do_HEAD = get

    def json_body(self):
        if (self.headers.get_all('Content-Type') != ['application/json'] or
                self.headers.get('Transfer-Encoding') is not None):
            raise ValueError('Expected a JSON request.')
        lengths = self.headers.get_all('Content-Length') or []
        if len(lengths) != 1 or not re.fullmatch(r'[0-9]{1,5}', lengths[0]):
            raise ValueError('Request size is invalid.')
        length = int(lengths[0])
        if not 0 < length <= 8192:
            raise ValueError('Request size is invalid.')
        try:
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError('incomplete request')
            return json.loads(raw)
        except (ValueError, RecursionError) as error:
            raise ValueError('The request body is not valid JSON.') from error

    def do_POST(self):
        # Read the bounded request before rejecting it so TLS can deliver the response.
        try:
            payload = self.json_body()
        except ValueError as error:
            return self.error(400, str(error))
        if (self.headers.get_all('Host') != [self.server.authority] or
                self.headers.get_all('Origin') != [self.server.origin]):
            return self.error(403, 'Use the panel on the router LAN address.')
        token = self.cookie_token()
        peer = self.client_address[0]
        if self.path != '/api/login':
            expected = self.server.sessions.get(token, peer)
            if not expected:
                return self.error(401, 'Sign in to continue.')
            supplied = self.headers.get('X-CSRF-Token', '')
            if not supplied.isascii() or not hmac.compare_digest(expected, supplied):
                return self.error(403, 'Reload the panel and try again.')
        try:
            if self.path == '/api/login':
                secret = fields(payload, ('password',))['password']
                approved, limited = self.server.sessions.login(secret, peer)
                if limited:
                    return self.error(429, 'Too many sign-in attempts. Try again in a minute.')
                if not approved:
                    return self.error(401, 'The panel password was not accepted.')
                self.server.sessions.forget(token)
                csrf = self.server.sessions.get(approved, peer)
                return self.data(200, {'csrf': csrf}, f'{COOKIE}={approved}; Path=/; Secure; HttpOnly; SameSite=Strict')
            if not self.server.sessions.get(token, peer, touch=True):
                return self.error(401, 'Sign in to continue.')
            if self.path == '/api/logout':
                fields(payload, ())
                self.server.sessions.forget(token)
                return self.data(200, {}, f'{COOKIE}=; Max-Age=0; Path=/; Secure; HttpOnly; SameSite=Strict')
            if self.path == '/api/touch':
                return self.data(200, fields(payload, ()))
            if self.path == '/api/settings':
                return self.data(200, self.server.admin.save(payload))
            if self.path == '/api/service':
                return self.data(200, self.server.admin.service(fields(payload, ('action',))['action']))
            if self.path == '/api/account':
                return self.data(200, self.server.admin.sip_account(fields(payload, ('line',))['line']))
            if self.path == '/api/diagnostics':
                fields(payload, ())
                return self.data(200, self.server.admin.diagnostics())
            return self.error(404, 'Page not found.')
        except Busy as error:
            return self.error(409, str(error))
        except ValueError as error:
            return self.error(400, str(error))
        except (OSError, RuntimeError, subprocess.SubprocessError):
            return self.error(503, 'The operation could not be completed. Check the router service status.')


def tls_context(directory):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(directory / 'certificate.pem', directory / 'certificate.key')
    return context


def certificate_fingerprint(path):
    raw = ssl.PEM_cert_to_DER_cert(path.read_text())
    return ':'.join(f'{byte:02X}' for byte in hashlib.sha256(raw).digest())


def provision(directory, address, *, reset_password=False):
    private_directory(directory)
    cert = directory / 'certificate.pem'
    key = directory / 'certificate.key'
    if cert.is_symlink() or key.is_symlink():
        raise ValueError('unsafe panel certificate files')
    if not cert.is_file() or not key.is_file() or not cert_matches(directory, address):
        with tempfile.TemporaryDirectory(dir=directory, prefix='.certificate-') as name:
            stage = Path(name)
            subprocess.run(['openssl', 'req', '-x509', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:prime256v1',
                            '-sha256', '-nodes', '-days', '825', '-subj', '/CN=Mudi 7 VoIP',
                            '-addext', f'subjectAltName=IP:{address}',
                            '-addext', 'basicConstraints=critical,CA:FALSE',
                            '-keyout', str(stage / 'certificate.key'), '-out', str(stage / 'certificate.pem')],
                           check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=12)
            tls_context(stage)
            (stage / 'certificate.key').chmod(0o600)
            (stage / 'certificate.pem').chmod(0o600)
            (stage / 'certificate.key').replace(key)
            (stage / 'certificate.pem').replace(cert)
            private_write(directory / 'certificate-address', str(address) + '\n')
    record = directory / 'login.json'
    if record.is_symlink():
        raise ValueError('unsafe panel login file')
    if not record.is_file() or reset_password:
        password = secrets.token_urlsafe(24)
        private_write(record, json.dumps(password_record(password)) + '\n')
        return password
    return None


def cert_matches(directory, address):
    try:
        saved = (directory / 'certificate-address').read_text().strip()
    except FileNotFoundError:
        return False
    return saved == str(address)


def listen():
    interface, device = lan_interface()
    if not interface.ip.is_private or interface.ip.is_loopback or interface.ip.is_link_local:
        raise RuntimeError('the panel requires a private LAN IPv4 address')
    if not cert_matches(CONFIG, interface.ip):
        raise RuntimeError('the LAN address changed; run mudi7-voip panel-init from SSH')
    login = json.loads((CONFIG / 'login.json').read_text())
    stopped = threading.Event()
    for event in (signal.SIGTERM, signal.SIGINT):
        signal.signal(event, lambda *_: stopped.set())
    with PanelServer((str(interface.ip), PORT), interface.network, device, tls_context(CONFIG),
                     Sessions(login), VoiceAdmin()) as server:
        print(f'VoIP panel listening on {server.origin}', flush=True)
        while not stopped.is_set():
            server.handle_request()


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('action', choices=('serve', 'init', 'certificate'))
    cli.add_argument('--reset-password', action='store_true')
    args = cli.parse_args()
    if args.action == 'serve':
        listen()
    elif args.action == 'certificate':
        print(certificate_fingerprint(CONFIG / 'certificate.pem'))
    else:
        interface, _ = lan_interface()
        password = provision(CONFIG, interface.ip, reset_password=args.reset_password)
        print(f'Panel address: https://{interface.ip}:{PORT}/')
        print(f'Certificate SHA-256: {certificate_fingerprint(CONFIG / "certificate.pem")}')
        if password:
            print(f'Panel password (shown once): {password}')
        else:
            print('Current panel password retained. Use --reset-password to generate a replacement.')


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as failure:
        raise SystemExit(f'VoIP panel: {failure}') from None
