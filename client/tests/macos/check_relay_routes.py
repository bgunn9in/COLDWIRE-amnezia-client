from ipaddress import IPv4Address, IPv6Address
import json
import os
from pathlib import Path
import plistlib
import re
import secrets
import signal
import socket
import subprocess
import sys
import time

APP = '/Applications/AmneziaVPN.app/Contents/MacOS/AmneziaVPN'
DAEMON = ('/var/run/amneziavpn/daemon.socket', '/tmp/amneziavpn.socket')
PREFERENCES = ('/usr/bin/defaults', 'write', 'org.amneziavpn.AmneziaVPN')
IPV6_OBSERVER = '2001:db8:91::2'


def route(address):
    family = '-inet6' if ':' in address else '-inet'
    output = subprocess.check_output(['/sbin/route', '-n', 'get', family, address], text=True, timeout=4)
    return dict(re.findall(r'^\s*(destination|gateway|interface|flags):[ \t]+(\S+)', output, flags=re.MULTILINE))


def privileged(*args, **kwargs):
    return subprocess.run(['sudo', '-n', *args], timeout=8, **kwargs)


def daemon_pid():
    state = privileged('/bin/launchctl', 'print', 'system/AmneziaVPN-service', text=True,
                       capture_output=True, check=True).stdout
    pid = re.search(r'^\s*pid = (\d+)$', state, re.MULTILINE)
    if 'state = running' not in state or not pid:
        raise RuntimeError('The installed COLDWIRE service is not running')
    return int(pid[1])


def lab_tunnel():
    status = subprocess.check_output(['/sbin/ifconfig', '-a'], text=True, timeout=5)
    match = re.search(r'^(utun\d+):[^\n]*(?:\n\t[^\n]*)*?\n\tinet 10\.8\.1\.2 ', status, re.MULTILINE)
    return match[1] if match else None


def deactivate():
    path = next((path for path in DAEMON if Path(path).is_socket()), None)
    if path:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as control:
            control.settimeout(15)
            control.connect(path)
            control.sendall(b'{"type":"deactivate"}\n')
            with control.makefile('rb') as reply:
                line = reply.readline(65536)
                if not line or json.loads(line).get('type') != 'disconnected':
                    raise RuntimeError('The daemon did not acknowledge disconnect')
                # The signal precedes DNS and route cleanup. Process a follow-up command
                # on the same connection before terminating the GUI.
                control.sendall(b'{"type":"status"}\n')
                line = reply.readline(65536)
                if not line or json.loads(line).get('type') != 'status':
                    raise RuntimeError('The daemon did not finish disconnecting')
            deadline = time.monotonic() + 15
            while lab_tunnel():
                if time.monotonic() >= deadline:
                    raise RuntimeError('The tunnel was still up after disconnect')
                time.sleep(.25)


def check_service(expected, phase):
    if expected is None:
        return
    actual = daemon_pid()
    print(f'Mac service {phase}: PID {actual}', flush=True)
    if actual != expected:
        state = privileged('/bin/launchctl', 'print', 'system/AmneziaVPN-service', text=True,
                           capture_output=True, check=True).stdout
        for line in state.splitlines():
            if re.match(r'\s*(runs|last exit code|last terminating signal) = ', line):
                print(line.strip(), flush=True)
        for directory in (Path('/Library/Logs/DiagnosticReports'), Path.home() / 'Library/Logs/DiagnosticReports'):
            for report in sorted(directory.glob('AmneziaVPN-service*.ips'))[-2:]:
                try:
                    crash = json.loads(report.read_text().split('\n', 1)[-1])
                    thread = crash['threads'][crash['faultingThread']]
                    print('Mac service fault:', crash.get('exception', {}).get('type'),
                          [(f.get('symbol', '?')[:100], f.get('imageOffset')) for f in thread['frames'][:15]], flush=True)
                except (KeyError, ValueError, OSError, IndexError):
                    print('Could not read the macOS service crash summary', flush=True)
        raise AssertionError(f'Service restarted {phase} ({expected} -> {actual})')


def prepare_keychain(root):
    keychain = root / 'coldwire-test.keychain-db'
    password = secrets.token_hex(16)
    security = '/usr/bin/security'
    chain = subprocess.run([security, 'list-keychains', '-d', 'user'], check=True, text=True, capture_output=True)
    old = re.findall(r'^\s*"([^"]+)"\s*$', chain.stdout, re.MULTILINE)
    for args in [('create-keychain', '-p', password, keychain), ('unlock-keychain', '-p', password, keychain),
                 ('list-keychains', '-d', 'user', '-s', keychain, *old)]:
        subprocess.run([security, *args], check=True, capture_output=True)
    trusted_apps = ['-T', APP]
    candidate_identity = os.environ.get('CW_UPGRADE_APP_IDENTITY')
    if candidate_identity:
        trusted_apps += ['-T', candidate_identity]
    for account in ('settingsKeyTag', 'settingsIvTag'):
        subprocess.run([security, 'add-generic-password', '-s', 'AmneziaVPN-Keychain', '-a', account,
                        *trusted_apps, '-X', secrets.token_hex(32), keychain], check=True, capture_output=True)


def protect_existing_sockets(old, targets):
    sockets = privileged('/usr/sbin/lsof', '-nP', '-iTCP', '-sTCP:ESTABLISHED', '-Fn',
                         capture_output=True, text=True).stdout
    installed = []
    for address in sorted(set(re.findall(r'->((?:\d+\.){3}\d+):\d+\b', sockets))):
        if address in targets or route(address).get('gateway') != old:
            continue
        result = privileged('/sbin/route', '-n', 'add', '-host', address, old, capture_output=True)
        if result.returncode == 0:
            installed.append(address)
    return installed


def sample(ip, expected, physical, allowed_tunnel=None):
    interface = route(ip).get('interface', '')
    if interface != physical and interface != allowed_tunnel:
        raise RuntimeError(f'Probe route left the isolated lab: {interface}')
    found = subprocess.check_output(['/usr/bin/curl', '--noproxy', '*', '--fail', '--silent',
                                     '--show-error', '--connect-timeout', '5', '--max-time', '7',
                                     f'http://{ip}:18080/'], text=True, timeout=9)
    if str(IPv4Address(found)) != expected:
        raise AssertionError(f'{ip}: observer saw {found}, expected {expected}')
    return found


def ipv6_blocked_packets():
    rules = privileged('/sbin/pfctl', '-a', 'amn/250.blockIPv6', '-vvsr', text=True,
                       capture_output=True, check=True).stdout
    count = re.search(r'Packets:\s*(\d+)', rules)
    assert 'block return out inet6' in rules and count, rules
    return int(count[1])


def sample_ipv6(physical, tunnel=None):
    assert route(IPV6_OBSERVER).get('interface') == physical
    before = ipv6_blocked_packets() if tunnel else None
    result = subprocess.run(['/usr/bin/curl', '-6', '--noproxy', '*', '--fail', '--silent',
                             '--show-error', '--connect-timeout', '4', '--max-time', '5',
                             f'http://[{IPV6_OBSERVER}]:18081/'], timeout=7, capture_output=True, text=True)
    if tunnel:
        assert result.returncode and ipv6_blocked_packets() > before, 'The IPv6 firewall did not block the lab probe'
    else:
        result.check_returncode()
        assert IPv6Address(result.stdout) == IPv6Address('2001:db8:91::1')


def sample_dns(resolvers, expected_source, expected_interface, mode):
    settings_output = subprocess.check_output(['/usr/sbin/scutil', '--dns'], text=True, timeout=5)
    active = set(re.findall(r'^\s*nameserver\[\d+\]\s*:\s*(\S+)', settings_output, re.MULTILINE))
    assert set(resolvers) <= active, f'AdGuard resolvers not set for {mode}'
    for resolver in resolvers:
        assert route(resolver).get('interface') == expected_interface, f'DNS route for {resolver} left {mode} lab path'
        hostname = f'{secrets.token_hex(8)}.cw-dns.test.'
        answer = subprocess.check_output(['/usr/bin/dig', '@' + resolver, hostname, 'A', '+short',
                                          '+notcp', '+time=3', '+tries=1'], text=True, timeout=6)
        assert answer.strip() == expected_source, f'Unexpected DNS source {answer!r} in {mode}'
    hostname = f'{secrets.token_hex(8)}.cw-dns.test.'
    answer = subprocess.check_output([sys.executable, '-c', 'import socket, sys; print(socket.gethostbyname(sys.argv[1]))',
                                      hostname], text=True, timeout=9)
    assert answer.strip() == expected_source, f'System DNS did not use the expected {mode} path'
    print(f'PASS macOS AdGuard {mode}: both DNS destinations and the system resolver used {expected_source}', flush=True)


def set_gateway(address, interface, source=None):
    try:
        current = route('default')
        if (current.get('gateway'), current.get('interface')) == (address, interface):
            return
    except subprocess.CalledProcessError:
        pass
    privileged('/sbin/route', '-qn', 'delete', '-inet', 'default', capture_output=True)
    options = ['-ifa', source] if source else []
    privileged('/sbin/route', '-qn', 'add', '-inet', 'default', '-gateway', address,
               '-ifp', interface, *options, check=True)


def restore_gateway(address, interface, marker):
    try:
        if lab_tunnel():
            deactivate()
            deadline = time.monotonic() + 8
            while lab_tunnel():
                if time.monotonic() >= deadline:
                    raise RuntimeError('The test tunnel remained active after disconnect')
                time.sleep(.25)
    finally:
        set_gateway(address, interface)
        restored = route('default')
        assert (restored.get('gateway'), restored.get('interface')) == (address, interface), restored
        marker.touch()


def stop_client(client):
    if client.poll() is None:
        client.terminate()
        try:
            client.wait(timeout=4)
        except subprocess.TimeoutExpired:
            client.kill()
            client.wait()


def import_profile(root):
    profile = (root / 'client.vpn').read_text().strip()
    assert re.fullmatch(r'vpn://[A-Za-z0-9_-]+', profile)
    log_path = root / 'import.log'
    with log_path.open('wb') as log:
        client = subprocess.Popen([APP, '--import', profile], stdout=log, stderr=subprocess.STDOUT)
        try:
            for _ in range(90):
                if 'Started COLDWIRE version' in log_path.read_text(errors='replace'):
                    saved = subprocess.run(['/usr/bin/defaults', 'read', PREFERENCES[-1], 'Servers.serversList'],
                                           capture_output=True)
                    if saved.returncode == 0:
                        print('Imported the temporary COLDWIRE client profile', flush=True)
                        return
                if client.poll() is not None:
                    break
                time.sleep(.5)
            notes = re.sub(r'[A-Za-z0-9+/_=-]{40,}', '[redacted]', log_path.read_text(errors='replace'))
            print('\n'.join(notes.splitlines()[-20:]), flush=True)
            raise RuntimeError('The client did not finish importing the lab profile')
        finally:
            stop_client(client)


def settings():
    return plistlib.loads(subprocess.check_output(['/usr/bin/defaults', 'export', PREFERENCES[-1], '-']))


def write_sites(mode, key):
    rows = json.loads((Path('client/resources/site-lists') / f'{mode}.amnezia.json').read_text())
    sites = {row['ip']: [] for row in rows}
    pairs = [arg for prefix in sites for arg in (prefix, '()')]
    subprocess.run([*PREFERENCES, key, '-dict', *pairs], check=True)
    assert settings()[key] == sites, mode


def upgrade(package):
    write_sites('ru-direct', 'Conf.ExceptSites')
    write_sites('ru-services', 'Conf.ForwardSites')
    subprocess.run([*PREFERENCES, 'Conf.routeMode', '-int', '2'], check=True)
    subprocess.run([*PREFERENCES, 'Conf.sitesSplitTunnelingEnabled', '-bool', 'true'], check=True)
    keys = ('Servers.serversList', 'Conf.ExceptSites', 'Conf.ForwardSites', 'Conf.routeMode',
            'Conf.sitesSplitTunnelingEnabled')
    before = settings()
    assert before['Servers.serversList']
    try:
        subprocess.run(['sudo', '-n', '/usr/sbin/installer', '-dumplog', '-verboseR', '-pkg', package, '-target', '/'],
                       check=True, timeout=420)
    finally:
        privileged('/usr/bin/tail', '-n', '35', '/var/log/AmneziaVPN/post-install.log', check=False)
    pid = daemon_pid()
    assert subprocess.check_output(['/usr/bin/lipo', '-archs', APP], text=True).strip() == 'arm64'
    after = settings()
    for key in keys:
        assert after.get(key) == before[key], key
    subprocess.run(['/usr/bin/pkill', '-TERM', '-x', 'AmneziaVPN'], check=False)
    print('PASS macOS upgrade preserved the encrypted profile and both saved route lists', flush=True)
    return pid


def main(root, physical, outer):
    assert sys.platform == 'darwin' and os.environ.get('RUNNER_ENVIRONMENT') == 'github-hosted'
    lab = json.loads((root / 'lab.json').read_text())
    provider, exit_ip, gateway = lab['provider'], lab['exit'], lab['gateway']
    assert (provider, exit_ip, gateway) == ('192.168.94.1', '192.168.92.2', '192.168.94.2')
    targets = tuple(lab['targets'])
    dns_targets = tuple(lab['dns_targets'])
    assert len(set(targets)) == 3
    for address in targets:
        IPv4Address(address)
    original = route('default')
    assert re.fullmatch(r'gif\d+', physical) and route(gateway)['interface'] == physical
    assert f'inet {provider} ' in subprocess.check_output(['/sbin/ifconfig', physical], text=True), physical
    subprocess.run(['/sbin/ping', '-c', '1', '-W', '1800', gateway], check=True, timeout=5)

    subprocess.run(['/usr/bin/pkill', '-TERM', '-x', 'AmneziaVPN'], check=False)
    time.sleep(2)
    deactivate()
    prepare_keychain(root)
    for key, value in (('autoUpdateCheck', 'false'), ('saveLogs', 'true'), ('autoConnect', 'false')):
        subprocess.run([*PREFERENCES, f'Conf.{key}', '-bool', value], check=True)
    import_profile(root)
    package = os.environ.get('CW_UPGRADE_PACKAGE')
    pid = None
    if package:
        pid = upgrade(package)
        subprocess.run([*PREFERENCES, 'Conf.useAdGuardDns', '-bool', 'true'], check=True)
    previous = original['gateway']
    IPv4Address(previous)
    preserved = protect_existing_sockets(previous, targets + dns_targets)
    restored = root / 'gateway-restored'
    subprocess.Popen([sys.executable, __file__, '--restore', previous, original['interface'], restored],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
    try:
        set_gateway(gateway, physical, provider)
        selected = route(targets[-1])
        assert (selected.get('interface'), selected.get('gateway')) == (physical, gateway), selected
        print(f'Isolated provider route active on {physical}: {selected}', flush=True)
        sample_ipv6(outer)
        print('PASS macOS IPv6 without VPN: observer reachable', flush=True)
        baseline = [sample(target, provider, physical) for target in targets]
        print(f'PASS macOS IPv4 without VPN: observer={baseline}', flush=True)
        modes = [('all', (exit_ip, exit_ip, exit_ip)),
                 ('ru-services', (provider, exit_ip, exit_ip)),
                 ('ru-direct', (provider, provider, exit_ip))]
        if package:
            modes.insert(0, modes.pop())
        for mode, expected in modes:
            check_service(pid, f'before {mode}')
            enabled = mode != 'all'
            if not (package and mode == 'ru-direct'):
                if enabled:
                    write_sites(mode, 'Conf.ExceptSites')
                    subprocess.run([*PREFERENCES, 'Conf.routeMode', '-int', '2'], check=True)
                subprocess.run([*PREFERENCES, 'Conf.sitesSplitTunnelingEnabled', '-bool', str(enabled).lower()], check=True)
            with (root / f'client-{mode}.log').open('wb') as log:
                client = subprocess.Popen([APP, '--connect', '0'],
                                          stdout=log, stderr=subprocess.STDOUT,
                                          env=dict(os.environ, QT_LOGGING_RULES='*.debug=true;qt.*.debug=false'))
                try:
                    for _ in range(120):
                        if client.poll() is not None:
                            raise RuntimeError('The COLDWIRE client exited before connecting')
                        iface = lab_tunnel()
                        if iface and route(targets[-1]).get('interface') == iface:
                            tunnel = iface
                            break
                        time.sleep(.5)
                    else:
                        raise RuntimeError(f'No AWG route appeared in mode {mode}: {route(targets[-1])}')
                    for attempt in range(3):
                        try:
                            seen = [sample(target, want, physical, tunnel) for target, want in zip(targets, expected)]
                            break
                        except subprocess.CalledProcessError:
                            if attempt == 2:
                                raise RuntimeError(f'The observer did not answer in mode {mode}') from None
                            time.sleep(1)
                    print(f'PASS macOS IPv4 {mode}: observer={seen}', flush=True)
                    if package and enabled:
                        dns_source, dns_interface = (provider, physical) if mode == 'ru-direct' else (exit_ip, tunnel)
                        sample_dns(dns_targets, dns_source, dns_interface, mode)
                    sample_ipv6(outer, tunnel)
                    print(f'PASS macOS IPv6 {mode}: the firewall blocked the isolated probe', flush=True)
                    if mode == 'ru-direct':
                        client.send_signal(signal.SIGSTOP)
                        try:
                            time.sleep(125)
                            assert sample(targets[-1], exit_ip, physical, tunnel) == exit_ip
                        finally:
                            client.send_signal(signal.SIGCONT)
                        print('PASS macOS SPA renewal after 125 seconds without the user interface', flush=True)
                except Exception:
                    lines = (root / f'client-{mode}.log').read_text(errors='replace').splitlines()
                    notes = [line for line in lines if re.search(r'connect|import|split tunneling|error|failed|handshake|started', line, re.I)]
                    for note in notes[-25:]:
                        print(re.sub(r'[A-Za-z0-9+/_=-]{40,}', '[redacted]', note), flush=True)
                    interfaces = subprocess.check_output(['/sbin/ifconfig', '-a'], text=True, timeout=5)
                    for line in interfaces.splitlines():
                        if line.startswith('utun') or 'inet 10.8.1.' in line:
                            print(line, flush=True)
                    if client.poll() is None:
                        stack = root / 'coldwire-stacks.txt'
                        subprocess.run(['/usr/bin/sample', str(client.pid), '2', '10', '-file', stack],
                                       timeout=8, capture_output=True, check=False)
                        if stack.is_file():
                            lines = stack.read_text(errors='replace').splitlines()
                            main_thread = next((i for i, line in enumerate(lines) if 'DispatchQueue_1:' in line), 0)
                            print('\n'.join(lines[main_thread:main_thread + 38]), flush=True)
                    log = privileged('/usr/bin/log', 'show', '--last', '2m', '--style', 'compact',
                                     '--predicate', 'process == "AmneziaVPN-service" OR process == "amneziawg-go"',
                                     capture_output=True, text=True, check=False).stdout
                    notes = [line for line in log.splitlines() if re.search(r'activate|tunnel|failed|error', line, re.I)]
                    for note in notes[-12:]:
                        print(re.sub(r'[A-Za-z0-9+/_=-]{40,}', '[redacted]', note), flush=True)
                    raise
                finally:
                    try:
                        check_service(pid, f'connected {mode}')
                        if lab_tunnel():
                            deactivate()
                        check_service(pid, f'disconnected {mode}')
                    finally:
                        stop_client(client)
                    time.sleep(1)
                    check_service(pid, f'after GUI close {mode}')
    finally:
        restore_gateway(previous, original['interface'], restored)
        print('Restored the runner default route', flush=True)
        for address in preserved:
            privileged('/sbin/route', '-qn', 'delete', '-host', address, previous, capture_output=True)
    if pid is not None:
        current_pid = daemon_pid()
        assert current_pid == pid, f'The installed COLDWIRE service restarted ({pid} -> {current_pid})'
        print(f'PASS macOS service stayed running through the route tests (PID {pid})', flush=True)


if __name__ == '__main__':
    if sys.argv[1] == '--restore':
        assert sys.platform == 'darwin' and os.environ.get('RUNNER_ENVIRONMENT') == 'github-hosted'
        marker = Path(sys.argv[4])
        time.sleep(360)
        if not marker.exists():
            restore_gateway(sys.argv[2], sys.argv[3], marker)
    else:
        main(Path(sys.argv[1]), sys.argv[2], sys.argv[3])
