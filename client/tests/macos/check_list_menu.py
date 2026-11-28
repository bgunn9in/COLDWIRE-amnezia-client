from hashlib import sha1
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import ssl
import subprocess
import sys
import time

FEED_HOST = 'raw.githubusercontent.com'
FEED_PATH = '/bgunn9in/coldwire/refs/heads/ru-lists/ru-services-cdn.amnezia.json'
CHOICE = 'Russian services and dedicated CDNs'
SYSTEM_KEYCHAIN = '/Library/Keychains/System.keychain'


def serve(temporary):
    rows = (temporary / 'ru-services-cdn.amnezia.json').read_bytes()

    class Feed(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == '/healthz':
                self.send_response(204)
                self.end_headers()
                return
            if self.path != FEED_PATH or not (temporary / 'list-ready').exists():
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(rows)))
            self.end_headers()
            self.wfile.write(rows)

    with ThreadingHTTPServer(('127.0.0.1', 443), Feed) as server:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(temporary / 'server.pem', temporary / 'server.key')
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        server.serve_forever()


def setup_certificates(root):
    config = root / 'fixture-tls.cnf'
    config.write_text('''
[req]
distinguished_name = subject
[subject]
[ca]
basicConstraints = critical,CA:TRUE
keyUsage = critical,keyCertSign,cRLSign
[server]
basicConstraints = critical,CA:FALSE
keyUsage = critical,digitalSignature,keyEncipherment
extendedKeyUsage = serverAuth
subjectAltName = DNS:raw.githubusercontent.com
''')
    commands = [
        ('req', '-x509', '-nodes', '-newkey', 'rsa:2048', '-sha256', '-days', '2',
         '-subj', '/CN=COLDWIRE disposable macOS CI CA', '-config', config, '-extensions', 'ca',
         '-keyout', 'ca.key', '-out', 'ca.pem'),
        ('req', '-nodes', '-newkey', 'rsa:2048', '-subj', f'/CN={FEED_HOST}', '-config', config,
         '-keyout', 'server.key', '-out', 'server.csr'),
        ('x509', '-req', '-in', 'server.csr', '-CA', 'ca.pem', '-CAkey', 'ca.key',
         '-set_serial', '1', '-sha256', '-days', '2', '-extfile', config, '-extensions', 'server',
         '-out', 'server.pem'),
    ]
    for args in commands:
        subprocess.run(['/usr/bin/openssl', *args], cwd=root, check=True, capture_output=True, timeout=15)
    (root / 'ca.key').unlink()
    return root / 'ca.pem'


def check_list_menu(root, executable, saved_settings, stop_process, rows):
    assert sys.platform == 'darwin' and os.environ.get('RUNNER_ENVIRONMENT') == 'github-hosted'
    driver = Path(os.environ['CW_MAC_MENU_DRIVER'])
    assert driver.is_file() and executable == '/Applications/AmneziaVPN.app/Contents/MacOS/AmneziaVPN'
    root = root / 'menu'
    root.mkdir(mode=0o700)
    (root / 'ru-services-cdn.amnezia.json').write_text(json.dumps(rows))
    ca = setup_certificates(root)
    digest = sha1(ssl.PEM_cert_to_DER_cert(ca.read_text())).hexdigest().upper()
    host_file = Path('/etc/hosts')
    original_hosts = host_file.read_bytes()
    updated = original_hosts + f'\n127.0.0.1 {FEED_HOST}\n'.encode()
    assert FEED_HOST.encode() not in original_hosts
    feed, client = None, None
    feed_log = root / 'requests.log'
    screenshots = Path(os.environ['RUNNER_TEMP'])
    before = saved_settings()
    keys = ('Conf.ExceptSites', 'Conf.routeMode', 'Conf.sitesSplitTunnelingEnabled')
    expected = {entry['hostname']: [entry['ip']] for entry in rows}
    assert before.get(keys[0]) != expected
    try:
        with feed_log.open('wb') as stream:
            feed = subprocess.Popen(['sudo', '-n', sys.executable, __file__, str(root)],
                                    stdout=stream, stderr=subprocess.STDOUT)
        subprocess.run(['sudo', '-n', '/usr/bin/tee', host_file], input=updated,
                       stdout=subprocess.DEVNULL, check=True, timeout=8)
        subprocess.run(['sudo', '-n', '/usr/bin/dscacheutil', '-flushcache'], check=True, timeout=8)
        subprocess.run(['sudo', '-n', '/usr/bin/security', 'add-trusted-cert', '-d', '-r', 'trustRoot',
                        '-p', 'ssl', '-k', SYSTEM_KEYCHAIN, ca], check=True, timeout=12)
        subprocess.run(['/usr/bin/curl', '--fail', '--silent', '--show-error', '--noproxy', '*',
                        '--retry', '3', '--retry-connrefused', '--max-time', '8',
                        f'https://{FEED_HOST}/healthz'], check=True, timeout=18)
        print('PASS macOS temporary HTTPS feed, including hostname and certificate validation', flush=True)
        with (root / 'client.log').open('wb') as log:
            client = subprocess.Popen([executable], stdout=log, stderr=subprocess.STDOUT)

        def ui(operation, label=''):
            subprocess.run([driver, str(client.pid), operation, label], check=True, timeout=55)
            time.sleep(.8)

        def present(label):
            return subprocess.run([driver, str(client.pid), 'present', label],
                                  capture_output=True, timeout=12).returncode == 0

        def choose():
            request = f'GET {FEED_PATH} '
            before_click = feed_log.read_text().count(request)
            for _ in range(4):
                if present(CHOICE):
                    break
                ui('click', 'Additional options')
            for _ in range(4):
                ui('visible', CHOICE)
                if feed_log.read_text().count(request) > before_click:
                    return
                ui('click', CHOICE)
                for _ in range(10):
                    if feed_log.read_text().count(request) > before_click:
                        return
                    time.sleep(.4)
            raise AssertionError('No HTTPS request after choosing the dedicated CDN menu item')

        def screenshot(name):
            subprocess.run(['/usr/sbin/screencapture', '-x', screenshots / name], check=False, timeout=10)

        ui('deny-automation')
        ui('visible', 'Settings')
        screenshot('coldwire-cdn-start.png')
        ui('click', 'Settings')
        screenshot('coldwire-cdn-settings.png')
        for name in ('Connection', 'Site-based split tunneling'):
            ui('click', name)
        choose()
        assert f'GET {FEED_PATH} HTTP/1.1" 404' in feed_log.read_text()
        time.sleep(1)
        assert all(saved_settings().get(key) == before.get(key) for key in keys)
        screenshot('coldwire-cdn-404.png')
        print('PASS macOS missing CDN list retained saved rules', flush=True)
        ui('escape')

        (root / 'list-ready').touch()
        choose()
        ui('visible', 'Cancel')
        for _ in range(4):
            if not present('Cancel'):
                break
            ui('click', 'Cancel')
        assert not present('Cancel'), 'The cancel dialog remained open'
        assert all(saved_settings().get(key) == before.get(key) for key in keys)
        print('PASS macOS cancelling the CDN list retained saved rules', flush=True)

        choose()
        ui('visible', 'Cancel')
        screenshot('coldwire-cdn-confirm.png')
        for _ in range(4):
            if not present('Cancel'):
                break
            ui('click', 'Replace site list')
        for _ in range(20):
            current = saved_settings()
            if current.get(keys[0]) == expected and current.get(keys[1]) == 2 and current.get(keys[2]) is True:
                break
            time.sleep(.5)
        else:
            raise AssertionError('The saved rules did not match every CDN hostname and prefix')
        events = feed_log.read_text()
        assert events.count(f'GET {FEED_PATH} HTTP/1.1" 404') == 1
        assert events.count(f'GET {FEED_PATH} HTTP/1.1" 200') == 2
        print(f'PASS macOS menu saved all {len(expected)} exact hostname/prefix pairs', flush=True)
        return expected
    except Exception:
        subprocess.run(['/usr/sbin/screencapture', '-x', screenshots / 'coldwire-cdn-failure.png'],
                       check=False, timeout=10)
        raise
    finally:
        if client is not None:
            stop_process(client)
        if host_file.read_bytes() == updated:
            subprocess.run(['sudo', '-n', '/usr/bin/tee', host_file], input=original_hosts,
                           stdout=subprocess.DEVNULL, check=True, timeout=8)
            subprocess.run(['sudo', '-n', '/usr/bin/dscacheutil', '-flushcache'], check=False, timeout=8)
        if feed is not None:
            stop_process(feed)
        if feed_log.exists():
            print(feed_log.read_text(), flush=True)
        try:
            subprocess.run(['sudo', '-n', '/usr/bin/security', 'delete-certificate', '-t', '-Z', digest, SYSTEM_KEYCHAIN],
                           capture_output=True, check=False, timeout=8)
        except subprocess.TimeoutExpired:
            print('Trust cleanup timed out. This runner is discarded after the job.', flush=True)


if __name__ == '__main__':
    serve(Path(sys.argv[1]))
