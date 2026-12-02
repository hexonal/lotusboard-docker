#!/usr/bin/env python3
"""One-time migration of the original all-in-one service to the standalone Caddy gateway."""
from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
import urllib.request
import yaml
import manage as m


def render_updated_compose(old_text, gateway_name, service):
    block = yaml.safe_dump({gateway_name: service}, sort_keys=False)
    block = ''.join('  ' + line if line.strip() else line for line in block.splitlines(True))
    pattern = rf'(?ms)^  {re.escape(gateway_name)}:\n.*?(?=^  [\w-]+:|^[^\s#]|\Z)'
    updated, count = re.subn(pattern, block, old_text)
    if count != 1:
        raise RuntimeError(f'Expected 1 {gateway_name} block in compose file, found {count}')
    actual = yaml.safe_load(updated)
    assert actual['services'].pop(gateway_name) == service
    expected = yaml.safe_load(old_text)
    expected['services'].pop(gateway_name)
    assert actual == expected, 'Unrelated Compose configuration changed'
    return updated


def main():
    cfg = m.load_settings()
    gateway_name = cfg['LOTUSBOARD_GATEWAY_CONTAINER']
    gateway_port = cfg['LOTUSBOARD_GATEWAY_HOST_PORT']
    frontend_net = cfg['LOTUSBOARD_FRONTEND_NETWORK']
    compose_project = cfg['LOTUSBOARD_GATEWAY_COMPOSE_PROJECT']
    path = Path(cfg['LOTUSBOARD_GATEWAY_COMPOSE_FILE'])

    os.umask(0o027)
    lock_path = m.ROOT / '.deploy.lock'
    with lock_path.open('w') as lock:
        os.chmod(lock_path, 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = m.load()
        assert state['active'] is None and set(state['slots']) == {'blue', 'green'}
        for slot in m.SLOTS:
            m.healthy(m.name(slot, 'web'))
            m.verify(slot, False, cfg)
        original = json.loads(m.run('docker', 'inspect', gateway_name, capture_output=True).stdout)[0]
        network = original['NetworkSettings']['Networks'][frontend_net]
        assert network['IPAddress'] == cfg['LOTUSBOARD_GATEWAY_IPV4']
        if cfg['LOTUSBOARD_GATEWAY_IPV6'].strip():
            assert network['GlobalIPv6Address'] == cfg['LOTUSBOARD_GATEWAY_IPV6'].strip()
        old = path.read_text()
        config = yaml.safe_load(old)
        assert config['services'][gateway_name]['image'] == original['Config']['Image']
        backup = m.ROOT / 'backups' / time.strftime('%Y%m%dT%H%M%S')
        backup.mkdir(parents=True)
        os.chmod(m.ROOT / 'backups', 0o700)
        os.chmod(backup, 0o700)
        shutil.copy2(path, backup / 'docker-compose.yaml')
        m.atomic(backup / 'original-inspect.json', json.dumps(original, indent=2), mode=0o600)
        m.atomic(backup / 'location.txt', str(path), mode=0o600)
        gateway_dir = m.ROOT / 'gateway'
        gateway_dir.mkdir(exist_ok=True)
        os.chmod(gateway_dir, 0o755)
        m.atomic(gateway_dir / 'Caddyfile', m.gateway_config('blue', cfg), mode=0o644)
        service = m.gateway_service_spec(cfg)
        updated = render_updated_compose(old, gateway_name, service)
        candidate = path.with_name('bluegreen-candidate.yaml')
        m.atomic(candidate, updated, mode=0o600)
        m.run('docker', 'compose', '-p', compose_project, '-f', str(candidate), 'config', '--quiet')
        probes = []
        done = threading.Event()

        def probe():
            url = f'http://127.0.0.1:{gateway_port}/api/v1/guest/comm/config'
            while not done.is_set():
                started = time.time()
                try:
                    with urllib.request.urlopen(url, timeout=3) as response:
                        probes.append({'time': started, 'status': response.status})
                except Exception as exc:
                    probes.append({'time': started, 'error': type(exc).__name__})
                done.wait(.2)

        thread = threading.Thread(target=probe)
        thread.start()
        switched = False
        try:
            # Scheduler must stop creating work before existing invocations are drained.
            m.run('docker', 'exec', gateway_name, 'supervisorctl', '-c', '/etc/supervisor/lotusboard.conf', 'stop', 'cron')
            deadline = time.monotonic() + 120
            while subprocess.run(['docker', 'exec', gateway_name, 'pgrep', '-f', 'artisan schedule:run'], stdout=subprocess.DEVNULL).returncode == 0:
                if time.monotonic() > deadline:
                    raise RuntimeError('Legacy scheduler did not drain')
                time.sleep(1)
            m.run('docker', 'exec', gateway_name, 'supervisorctl', '-c', '/etc/supervisor/lotusboard.conf', 'stop', 'horizon', 'v2board:*')
            m.atomic(path, updated)
            switched = True
            m.run('docker', 'compose', '-p', compose_project, '-f', str(path), 'up', '-d', '--no-deps', gateway_name)
            m.healthy(gateway_name)
            m.run('docker', 'exec', 'nginx', 'nginx', '-t')
            m.run('docker', 'exec', 'nginx', 'nginx', '-s', 'reload')
            m.reload_gateway('blue', cfg)
            m.start_background('blue')
            m.verify('blue', True, cfg)
            state['active'] = 'blue'
            state['legacy_backup'] = str(backup)
            m.save(state)
            m.compose(state, cfg)
        except BaseException:
            try:
                m.stop_background('blue', force_on_error=True)
            except Exception:
                pass
            if switched:
                m.atomic(path, old)
                m.run('docker', 'compose', '-p', compose_project, '-f', str(path), 'up', '-d', '--no-deps', gateway_name)
            else:
                m.run('docker', 'exec', gateway_name, 'supervisorctl', '-c', '/etc/supervisor/lotusboard.conf', 'start', 'cron', 'horizon', 'v2board:*')
            raise
        finally:
            done.set()
            thread.join()
            candidate.unlink(missing_ok=True)
            evidence = {'stage': 'initial-migration', 'samples': len(probes), 'failures': sum(p.get('status') != 200 for p in probes), 'probes': probes}
            m.atomic(m.ROOT / 'migration-evidence.json', json.dumps(evidence, indent=2), mode=0o600)
            print(json.dumps({k: v for k, v in evidence.items() if k != 'probes'}), flush=True)


if __name__ == '__main__':
    main()
