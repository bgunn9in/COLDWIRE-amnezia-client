"""Stage the pinned administration backend before the client build."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

panel = Path('admin-panel').resolve()
output = Path(os.environ['RUNNER_TEMP']) / 'cw-admin'
output.mkdir(exist_ok=True)
binary = output / 'coldwire-spa-linux-amd64'


def run(*args, **kwargs):
    subprocess.run(args, cwd=panel, check=True, **kwargs)


def export(**values):
    with open(os.environ['GITHUB_ENV'], 'a', encoding='utf-8') as stream:
        for name, value in values.items():
            print(f'{name}={value.as_posix()}', file=stream)


def main():
    run('go', 'build', '-C', 'servers/spa', '-buildvcs=false', '-trimpath', '-ldflags=-s -w',
        '-o', binary, '.', env=dict(os.environ, GOOS='linux', GOARCH='amd64', CGO_ENABLED='0'))
    run(sys.executable, '-m', 'pip', 'install', '-r', 'requirements-deploy.txt')
    run(sys.executable, '-m', 'unittest', 'discover', '-s', 'tests', '-p', 'test_client_admin_helper.py')
    if sys.platform == 'linux':
        bundle = output / 'android'
        run(sys.executable, 'scripts/prepare_android_admin.py', '--output', bundle, '--spa-binary', binary)
        wheels = Path('admin-wheels').resolve()
        if len(list(wheels.glob('*arm64_v8a.whl'))) != 2:
            raise RuntimeError('Expected two ARM64 wheels')
        export(ORG_GRADLE_PROJECT_coldwireAdminBundle=bundle, ORG_GRADLE_PROJECT_coldwireAdminWheels=wheels)
        return
    run(sys.executable, '-m', 'pip', 'install', 'PyInstaller==6.22.3')
    run(sys.executable, 'scripts/build_admin_helper.py', '--output', output, '--spa-binary', binary)
    helper = output / ('coldwire-admin-helper.exe' if os.name == 'nt' else 'coldwire-admin-helper')
    with tempfile.TemporaryDirectory() as scratch:
        response = subprocess.check_output([helper, '--state', Path(scratch) / 'operator.bin'],
                                           input=json.dumps({'action': 'state', 'stateKey': '0' * 64}),
                                           text=True, timeout=60)
        if json.loads(response) != {'ok': True, 'installed': False}:
            raise RuntimeError('Unexpected helper state')
    export(COLDWIRE_ADMIN_HELPER=helper)


if __name__ == '__main__':
    main()
