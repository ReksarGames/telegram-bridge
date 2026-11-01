import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

PWSH = shutil.which('pwsh')
pytestmark = pytest.mark.skipif(not PWSH or os.name == 'nt', reason='POSIX mock launcher requires pwsh')
SCRIPT = Path(__file__).resolve().parents[2]/'scripts/windows.ps1'


@pytest.mark.parametrize('action,project,expected', [
    ('doctor', None, ['doctor']),
    ('start', None, ['windows-run']),
    ('status', 'game', ['status', 'game']),
    ('terminal', 'game', ['attach', '--direct', 'game']),
])
def test_powershell_routes_native_commands_and_preserves_exit_code(tmp_path, action, project, expected):
    local = tmp_path/'local data with spaces'
    binary = local/'CodexTelegramBridge/data/venv/Scripts/codex-bridge.exe'
    binary.parent.mkdir(parents=True)
    binary.write_text(f'#!{sys.executable}\nimport sys,json,os\nfrom pathlib import Path\n'
                      'Path(os.environ["BRIDGE_TEST_ARGS"]).write_text(json.dumps(sys.argv[1:]))\n'
                      'sys.exit(7)\n')
    binary.chmod(0o700)
    output = tmp_path/'args.json'
    env = dict(os.environ, OS='Windows_NT', LOCALAPPDATA=str(local), BRIDGE_TEST_ARGS=str(output))
    args = [PWSH, '-NoProfile', '-File', str(SCRIPT), '-Action', action]
    if project:
        args.extend(['-Project', project])
    result = subprocess.run(args, env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 7, result.stderr
    assert json.loads(output.read_text()) == expected


@pytest.mark.parametrize('args', [['-Action', 'terminal'], ['-Action', 'status', '-Project', 'bad;id']])
def test_powershell_rejects_missing_or_invalid_project(tmp_path, args):
    result = subprocess.run([PWSH, '-NoProfile', '-File', str(SCRIPT), *args],
                            env=dict(os.environ, OS='Windows_NT', LOCALAPPDATA=str(tmp_path)),
                            capture_output=True, text=True, timeout=30)
    assert result.returncode != 0
