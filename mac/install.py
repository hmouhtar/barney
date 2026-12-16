#!/usr/bin/env python3
"""Install the native Claude Code project and its session supervisor."""
from __future__ import annotations
import json
import os
import plistlib
import shutil
import subprocess
import sys
import time
import urllib.error
from pathlib import Path
from host import HOME, SHARED, SOURCE, prepare, status

LABEL = 'com.barney.mac-bridge'


def install():
    if sys.platform != 'darwin':
        raise RuntimeError('Run this installer on the Mac.')
    if not shutil.which('tmux'):
        raise RuntimeError('Install tmux before starting the persistent native session.')
    try:
        current = status()
    except urllib.error.HTTPError:
        raise RuntimeError('The existing bridge rejected authentication. Check its token before migration.') from None
    except (OSError, ValueError):
        current = None
    if current and current.get('busy'):
        raise RuntimeError('Mac work is active. Finish it before migration.')
    project = prepare()
    agents = Path.home() / 'Library/LaunchAgents'
    agents.mkdir(parents=True, exist_ok=True)
    domain = f'gui/{os.getuid()}'
    old = agents / 'com.barney.mac-helper.plist'
    if old.exists():
        plist = plistlib.loads(old.read_bytes())
        if plist.get('Label') != 'com.barney.mac-helper':
            raise RuntimeError('Unexpected legacy LaunchAgent identity. Left it unchanged.')
        subprocess.run(['launchctl', 'bootout', domain + '/com.barney.mac-helper'], capture_output=True)
        old.rename(old.with_suffix('.plist.disabled'))
        for _ in range(30):
            try:
                previous = status()
                if previous.get('service') != 'barney-mac-helper': break
            except OSError:
                break
            time.sleep(.2)
        else:
            raise RuntimeError('Old helper is still listening. Quit it before starting the native session.')
    logs = HOME / 'logs'
    logs.mkdir(exist_ok=True)
    agent = agents / (LABEL + '.plist')
    data = {'Label': LABEL, 'ProgramArguments': [sys.executable, str(SOURCE / 'host.py'), 'supervise'],
            'WorkingDirectory': str(project), 'RunAtLoad': True, 'KeepAlive': True, 'ThrottleInterval': 15,
            'EnvironmentVariables': {'HOME': str(Path.home()), 'PATH': '/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin'},
            'StandardOutPath': str(logs / 'supervisor.log'), 'StandardErrorPath': str(logs / 'supervisor.err')}
    subprocess.run(['launchctl', 'bootout', domain + '/' + LABEL], capture_output=True)
    agent.write_bytes(plistlib.dumps(data))
    for attempt in range(21):
        result = subprocess.run(['launchctl', 'bootstrap', domain, str(agent)], capture_output=True)
        if result.returncode == 0: break
        if result.returncode != 5 or attempt == 20:
            raise RuntimeError('Could not start the session supervisor. Inspect its LaunchAgent.')
        time.sleep(.5)
    print('Native Claude Code project:', project)
    print('The supervisor keeps its tmux session alive. Open mac/host.sh for native startup consent and computer-use setup.')


if __name__ == '__main__':
    install()
