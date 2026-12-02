#!/usr/bin/env python3
"""Host-side blue/green release manager. No database migrations or live vendor writes."""
from __future__ import annotations

import argparse
import copy
import fcntl
import gzip
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import urllib.request

ROOT = Path(__file__).resolve().parent
CONF_DIR = ROOT / 'conf'
STATE = ROOT / 'state.json'
CONFIG_ENV = ROOT / 'config.env'
SOURCE = ROOT.parent / 'lotusboard'
SLOTS = ('blue', 'green')

DEFAULTS = {
    'LOTUSBOARD_HOST': 'v2-proxy.996icu.wiki',
    'LOTUSBOARD_PUBLIC_TUNNEL_URL': 'https://v2-proxy.996icu.wiki',
    'LOTUSBOARD_PUBLIC_NGINX_URL': 'https://v2.996icu.wiki',
    'LOTUSBOARD_GATEWAY_CONTAINER': 'v2board-new',
    'LOTUSBOARD_GATEWAY_HOST_PORT': '84',
    'LOTUSBOARD_GATEWAY_IMAGE': 'caddy:2.11.9-alpine',
    'LOTUSBOARD_GATEWAY_IMAGE_DIGEST': '',
    'LOTUSBOARD_GATEWAY_COMPOSE_FILE': '/root/docker-compose/docker-compose.yaml',
    'LOTUSBOARD_GATEWAY_COMPOSE_PROJECT': 'docker-compose',
    'LOTUSBOARD_GATEWAY_H2C': 'true',
    'LOTUSBOARD_FRONTEND_NETWORK': 'docker-compose_frontend',
    'LOTUSBOARD_GATEWAY_IPV4': '172.18.0.9',
    # Legacy RFC 3849 address kept as default for backward compatibility with existing host network;
    # override via config.env after migrating docker-compose_frontend to a ULA fd00::/8 subnet.
    'LOTUSBOARD_GATEWAY_IPV6': '2001:db8::9',
    'LOTUSBOARD_SYSCTL_SOMAXCONN': '4096',
    'LOTUSBOARD_TRUSTED_PROXIES': 'private_ranges 2001:db8::/32',
    'LOTUSBOARD_LARAVEL_TRUSTED_PROXIES': '',
    'LOTUSBOARD_DEPLOYMENT_PROBE_TOKEN': '',
    'LOTUSBOARD_APP_IMAGE': 'ix-lotusboard:php84-20261109',
    'REDIS_PERSISTENT': '',
    'REDIS_SERIALIZER': '',
    'REDIS_COMPRESSION': '',
    'LOTUSBOARD_FPM_USER': 'root',
    'LOTUSBOARD_FPM_GROUP': 'root',
    'LOTUSBOARD_FPM_MAX_CHILDREN': '32',
    'LOTUSBOARD_GATEWAY_MEM_LIMIT': '256m',
    'LOTUSBOARD_GATEWAY_CPUS': '1.0',
    'LOTUSBOARD_GATEWAY_PIDS_LIMIT': '128',
    'LOTUSBOARD_WEB_MEM_LIMIT': '1536m',
    'LOTUSBOARD_WEB_CPUS': '2.0',
    'LOTUSBOARD_WEB_PIDS_LIMIT': '256',
    'LOTUSBOARD_WORKER_MEM_LIMIT': '1024m',
    'LOTUSBOARD_WORKER_CPUS': '2.0',
    'LOTUSBOARD_WORKER_PIDS_LIMIT': '256',
    'LOTUSBOARD_SCHEDULER_MEM_LIMIT': '512m',
    'LOTUSBOARD_SCHEDULER_CPUS': '1.0',
    'LOTUSBOARD_SCHEDULER_PIDS_LIMIT': '128',
    'LOTUSBOARD_LOG_MAX_SIZE': '50m',
    'LOTUSBOARD_LOG_MAX_FILE': '5',
    'LOTUSBOARD_KEEP_RELEASES': '5',
}

# Match ESTABLISHED (01) and CLOSE_WAIT (08) connections on container port 80 (:0050)
# while ignoring local loopback healthcheck peers (127.0.0.1 / ::1 / ::ffff:127.0.0.1).
DRAIN_PROBE_CMD = (
    "awk '($4 == \"01\" || $4 == \"08\") && $2 ~ /:0050$/ && "
    "$3 !~ /^(0100007F|00000000000000000000000001000000|"
    "00000000000000000000000000000001|0000000000000000FFFF00000100007F):/ "
    "{n++} END {exit n>0}' /proc/net/tcp /proc/net/tcp6"
)

GATEWAY_HEALTHCHECK_CMD = (
    '(command -v curl >/dev/null 2>&1 && '
    'curl -fsS --max-time 5 http://127.0.0.1/api/v1/guest/comm/config >/dev/null) || '
    'wget -q -T 5 -O /dev/null http://127.0.0.1/api/v1/guest/comm/config'
)


def parse_env_file(path):
    values = {}
    if not path.exists():
        return values
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = line.split('=', 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        values[key] = value
    return values


def load_settings(env_file=None, environ=None):
    cfg = dict(DEFAULTS)
    cfg.update(parse_env_file(env_file if env_file is not None else CONFIG_ENV))
    env = os.environ if environ is None else environ
    for key in DEFAULTS:
        if key in env:
            cfg[key] = env[key]
    return cfg


def resolved_gateway_image(settings=None):
    cfg = settings if settings is not None else load_settings()
    image = cfg['LOTUSBOARD_GATEWAY_IMAGE'].strip()
    digest = cfg['LOTUSBOARD_GATEWAY_IMAGE_DIGEST'].strip()
    if digest and '@sha256:' not in image:
        if not digest.startswith('sha256:'):
            digest = f'sha256:{digest}'
        image = f'{image}@{digest}'
    return image


def run(*args, **kwargs):
    return subprocess.run(list(args), check=True, text=True, **kwargs)


def atomic(path, value, mode=None):
    temp = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
    try:
        temp.write_text(value)
        if mode is not None:
            os.chmod(temp, mode)
        os.replace(temp, path)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


def save(state):
    atomic(STATE, json.dumps(state, indent=2) + '\n', mode=0o600)


def load():
    return json.loads(STATE.read_text())


def name(slot, role):
    return f'v2board-{role}-{slot}'


def _logging_config(cfg):
    return {
        'driver': 'json-file',
        'options': {
            'max-size': cfg['LOTUSBOARD_LOG_MAX_SIZE'],
            'max-file': cfg['LOTUSBOARD_LOG_MAX_FILE'],
        },
    }


LARAVEL_PRIVATE_RANGES = (
    '127.0.0.1',
    '10.0.0.0/8',
    '172.16.0.0/12',
    '192.168.0.0/16',
    'fc00::/7',
    '::1',
)


def laravel_trusted_proxies(settings=None):
    """Build comma-separated TRUSTED_PROXIES for lotusboard/config/trustedproxy.php."""
    cfg = settings if settings is not None else load_settings()
    explicit = cfg['LOTUSBOARD_LARAVEL_TRUSTED_PROXIES'].strip()
    if explicit:
        return explicit

    entries = []

    def add(item):
        if item and item not in entries:
            entries.append(item)

    raw_tokens = re.split(r'[\s,]+', cfg['LOTUSBOARD_TRUSTED_PROXIES'].strip())
    for token in raw_tokens:
        if not token:
            continue
        if token == 'private_ranges':
            for cidr in LARAVEL_PRIVATE_RANGES:
                add(cidr)
        else:
            add(token)
    if not entries:
        for cidr in LARAVEL_PRIVATE_RANGES:
            add(cidr)

    networks = []
    for item in entries:
        try:
            networks.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            pass

    for key in ('LOTUSBOARD_GATEWAY_IPV4', 'LOTUSBOARD_GATEWAY_IPV6'):
        raw_ip = cfg[key].strip()
        if not raw_ip:
            continue
        try:
            addr = ipaddress.ip_address(raw_ip)
        except ValueError:
            add(raw_ip)
            continue
        if not any(addr in net for net in networks):
            add(raw_ip)
            networks.append(ipaddress.ip_network(addr))

    return ','.join(entries)


def _validate_caddy_token(value, field_name):
    if any(ch in value for ch in ('\n', '\r', '{', '}', '"', ';')):
        raise ValueError(f'Unsafe characters in {field_name}')


def gateway_service_spec(settings=None, root=None):
    cfg = settings if settings is not None else load_settings()
    base = root if root is not None else ROOT
    gateway_name = cfg['LOTUSBOARD_GATEWAY_CONTAINER']
    net_cfg = {'ipv4_address': cfg['LOTUSBOARD_GATEWAY_IPV4']}
    if cfg['LOTUSBOARD_GATEWAY_IPV6'].strip():
        net_cfg['ipv6_address'] = cfg['LOTUSBOARD_GATEWAY_IPV6'].strip()
    return {
        'image': resolved_gateway_image(cfg),
        'container_name': gateway_name,
        'hostname': gateway_name,
        'restart': 'always',
        'entrypoint': ['caddy'],
        'command': ['run', '--config', '/etc/caddy/Caddyfile', '--adapter', 'caddyfile'],
        'ports': [f"{cfg['LOTUSBOARD_GATEWAY_HOST_PORT']}:80"],
        'volumes': [f'{base / "gateway"}:/etc/caddy:ro'],
        'networks': {'frontend': net_cfg},
        'read_only': True,
        'tmpfs': ['/tmp', '/config', '/data'],
        'cap_drop': ['ALL'],
        'cap_add': ['NET_BIND_SERVICE'],
        'security_opt': ['no-new-privileges:true'],
        'sysctls': {'net.core.somaxconn': int(cfg['LOTUSBOARD_SYSCTL_SOMAXCONN'])},
        'dns_opt': ['ndots:1', 'single-request-reopen'],
        'mem_limit': cfg['LOTUSBOARD_GATEWAY_MEM_LIMIT'],
        'cpus': float(cfg['LOTUSBOARD_GATEWAY_CPUS']),
        'pids_limit': int(cfg['LOTUSBOARD_GATEWAY_PIDS_LIMIT']),
        'logging': _logging_config(cfg),
        'stop_grace_period': '150s',
        'stop_signal': 'SIGTERM',
        'healthcheck': {
            'test': ['CMD-SHELL', GATEWAY_HEALTHCHECK_CMD],
            'interval': '10s',
            'timeout': '8s',
            'start_period': '10s',
            'retries': 3,
        },
    }


def compose_dict(state, settings=None, root=None, source=None):
    cfg = settings if settings is not None else load_settings()
    base = root if root is not None else ROOT
    conf_dir = base / 'conf'
    src = source if source is not None else (base.parent / 'lotusboard')
    logging_cfg = _logging_config(cfg)
    services = {}
    for slot, release in state['slots'].items():
        for role in ('web', 'worker', 'scheduler'):
            runtime = base / 'runtime' / release['release'] / role
            # Mount ONLY static container configuration (bluegreen/conf), never ROOT
            # (which contains backups/, state.json, compose.json, handoff.json, config.env).
            volumes = [
                f"{base / 'releases' / release['release']}:/www:ro",
                f'{conf_dir}:/opt/bluegreen:ro',
                f'{runtime}:/runtime',
                f'{base.parent / "wwwlogs"}:/wwwlogs',
                f'{src / ".env"}:/www/.env:ro',
                f'{src / "storage"}:/www/storage',
                f'{src / "config/v2board.php"}:/www/config/v2board.php',
                f'{src / "config/theme"}:/www/config/theme',
                f'{src / "public/theme"}:/www/public/theme',
                f'{src / "resources/rules"}:/www/resources/rules:ro',
                f'{conf_dir / "php.ini"}:/usr/local/etc/php/conf.d/zzz-bluegreen.ini:ro',
            ]
            environment = {
                'TZ': 'Asia/Shanghai',
                'RUN_WORKERS': 'false',
                'RUN_SCHEDULER': 'false',
                'APP_DISABLE_CONFIG_CACHE': 'true',
                'VIEW_COMPILED_PATH': '/runtime/views',
                'FPM_USER': cfg['LOTUSBOARD_FPM_USER'],
                'FPM_GROUP': cfg['LOTUSBOARD_FPM_GROUP'],
                'FPM_MAX_CHILDREN': cfg['LOTUSBOARD_FPM_MAX_CHILDREN'],
            }
            for kind in ('CONFIG', 'SERVICES', 'PACKAGES', 'ROUTES', 'EVENTS'):
                environment[f'APP_{kind}_CACHE'] = f'/runtime/cache/{kind.lower()}.php'
            for redis_key in ('REDIS_PERSISTENT', 'REDIS_SERIALIZER', 'REDIS_COMPRESSION'):
                redis_val = cfg[redis_key].strip()
                if redis_val:
                    environment[redis_key] = redis_val
            role_upper = role.upper()
            service = {
                'image': release['image'],
                'container_name': name(slot, role),
                'hostname': name(slot, role),
                'init': True,
                'stop_grace_period': '150s',
                'stop_signal': 'SIGTERM',
                'restart': 'always' if role == 'web' or state.get('active') == slot else 'no',
                'networks': ['frontend'],
                'volumes': volumes,
                'environment': environment,
                'security_opt': ['no-new-privileges:true'],
                'dns_opt': ['ndots:1', 'single-request-reopen'],
                'mem_limit': cfg[f'LOTUSBOARD_{role_upper}_MEM_LIMIT'],
                'cpus': float(cfg[f'LOTUSBOARD_{role_upper}_CPUS']),
                'pids_limit': int(cfg[f'LOTUSBOARD_{role_upper}_PIDS_LIMIT']),
                'logging': logging_cfg,
            }
            if role == 'web':
                environment['TRUSTED_PROXIES'] = laravel_trusted_proxies(cfg)
                service['tmpfs'] = ['/run/php']
                service['sysctls'] = {'net.core.somaxconn': int(cfg['LOTUSBOARD_SYSCTL_SOMAXCONN'])}
                service['command'] = ['supervisord', '-c', '/opt/bluegreen/web-supervisord.conf']
                health = 'curl -fsS --max-time 5 http://127.0.0.1/api/v1/guest/comm/config >/dev/null'
            elif role == 'worker':
                service['profiles'] = [f'background-{slot}']
                service['command'] = ['supervisord', '-c', '/opt/bluegreen/worker-supervisord.conf']
                health = (
                    "supervisorctl -c /opt/bluegreen/worker-supervisord.conf status | "
                    "awk 'BEGIN {n=0} /^horizon[[:space:]]+RUNNING/ {n++} END {exit n != 1}'"
                )
            else:
                service['profiles'] = [f'background-{slot}']
                environment['RUN_SCHEDULER'] = 'true'
                volumes.append(f'{conf_dir / "crontab"}:/etc/crontabs/root:ro')
                service['command'] = ['sh', '/opt/bluegreen/scheduler.sh']
                health = 'php /opt/bluegreen/scheduler-health.php'
            service['healthcheck'] = {
                'test': ['CMD-SHELL', health],
                'interval': '10s',
                'timeout': '8s',
                'start_period': '70s' if role == 'scheduler' else '20s',
                'retries': 3,
            }
            services[f'{role}-{slot}'] = service
    return {
        'name': 'lotusboard-bg',
        'services': services,
        'networks': {
            'frontend': {
                'external': True,
                'name': cfg['LOTUSBOARD_FRONTEND_NETWORK'],
            }
        },
    }


def _ensure_runtime_dirs(state, settings=None):
    cfg = settings if settings is not None else load_settings()
    non_root = cfg['LOTUSBOARD_FPM_USER'] != 'root'
    dir_mode = 0o775 if non_root else 0o755
    for release in state['slots'].values():
        rel_root = ROOT / 'runtime' / release['release']
        for role in ('web', 'worker', 'scheduler'):
            runtime = rel_root / role
            (runtime / 'cache').mkdir(parents=True, exist_ok=True)
            (runtime / 'views').mkdir(exist_ok=True)
            os.chmod(rel_root, 0o755)
            os.chmod(runtime, 0o755)
            os.chmod(runtime / 'cache', dir_mode)
            os.chmod(runtime / 'views', dir_mode)


def compose(state, settings=None):
    cfg = settings if settings is not None else load_settings()
    _ensure_runtime_dirs(state, cfg)
    config = compose_dict(state, cfg)
    atomic(ROOT / 'compose.json', json.dumps(config, indent=2) + '\n', mode=0o600)


def dc(*args):
    run('docker', 'compose', '-p', 'lotusboard-bg', '-f', str(ROOT / 'compose.json'), *args)


def healthy(container, timeout=90):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = run('docker', 'inspect', '--format', '{{.State.Health.Status}}', container, capture_output=True)
        if result.stdout.strip() == 'healthy':
            return
        time.sleep(2)
    raise RuntimeError(f'{container} did not become healthy within {timeout}s')


def verify(slot, gateway=False, settings=None):
    cfg = settings if settings is not None else load_settings()
    cmd = ['docker', 'exec', '-i', '-w', '/www', '-e', f"RUNTIME_HTTP_HOST={cfg['LOTUSBOARD_HOST']}"]
    if gateway:
        cmd += ['-e', f"RUNTIME_HTTP_BASE=http://{cfg['LOTUSBOARD_GATEWAY_CONTAINER']}:80"]
    cmd += [name(slot, 'web'), 'php']
    result = run(*cmd, input=(ROOT / 'verify.php').read_text(), capture_output=True)
    data = json.loads(result.stdout)
    assert data['result'] == 'PASS'
    print(json.dumps({'slot': slot, 'via_gateway': gateway, 'checks': len(data['checks']), 'result': 'PASS'}), flush=True)
    atomic(ROOT / f'verification-{slot}{"-gateway" if gateway else ""}.json', result.stdout, mode=0o600)


def gateway_config(slot, settings=None):
    if slot not in SLOTS:
        raise ValueError(f'Unknown slot: {slot}')
    cfg = settings if settings is not None else load_settings()
    trusted = ' '.join(cfg['LOTUSBOARD_TRUSTED_PROXIES'].split())
    if not trusted:
        trusted = 'private_ranges'
    _validate_caddy_token(trusted, 'LOTUSBOARD_TRUSTED_PROXIES')
    probe_token = cfg['LOTUSBOARD_DEPLOYMENT_PROBE_TOKEN'].strip()
    if probe_token:
        _validate_caddy_token(probe_token, 'LOTUSBOARD_DEPLOYMENT_PROBE_TOKEN')

    token_probe_block = ''
    if probe_token:
        token_probe_block = (
            '    @token_probe {\n'
            f'        header X-Deployment-Probe "{probe_token}"\n'
            '    }\n'
            f'    header @token_probe X-Deployment-Slot {slot}\n'
        )

    enable_h2c = cfg['LOTUSBOARD_GATEWAY_H2C'].strip().lower() not in ('0', 'false', 'no', 'off')
    versions_line = '            versions h2c 2\n' if enable_h2c else ''

    return (
        '{\n'
        '    admin 127.0.0.1:2019\n'
        '    grace_period 120s\n'
        '    servers {\n'
        f'        trusted_proxies static {trusted}\n'
        '    }\n'
        '}\n'
        '\n'
        ':80 {\n'
        '    log {\n'
        '        output stdout\n'
        '        format json\n'
        '    }\n'
        '    encode zstd gzip\n'
        '    header {\n'
        '        -Server\n'
        '        X-Content-Type-Options "nosniff"\n'
        '        X-Frame-Options "SAMEORIGIN"\n'
        '        Referrer-Policy "strict-origin-when-cross-origin"\n'
        '        Permissions-Policy "geolocation=(), microphone=(), camera=()"\n'
        '    }\n'
        '    @internal_probe {\n'
        f'        client_ip {trusted}\n'
        '    }\n'
        f'    header @internal_probe X-Deployment-Slot {slot}\n'
        f'{token_probe_block}'
        f'    reverse_proxy v2board-web-{slot}:80 {{\n'
        '        health_uri /api/v1/guest/comm/config\n'
        '        health_interval 5s\n'
        '        health_timeout 3s\n'
        '        health_status 200\n'
        '        fail_duration 15s\n'
        '        max_fails 3\n'
        '        unhealthy_status 502 503 504\n'
        '        transport http {\n'
        f'{versions_line}'
        '            dial_timeout 5s\n'
        '            response_header_timeout 95s\n'
        '            keepalive 15s\n'
        '            keepalive_idle_conns 64\n'
        '            keepalive_idle_conns_per_host 64\n'
        '        }\n'
        '    }\n'
        '}\n'
    )


def reload_gateway(slot, settings=None):
    cfg = settings if settings is not None else load_settings()
    gateway_name = cfg['LOTUSBOARD_GATEWAY_CONTAINER']
    directory = ROOT / 'gateway'
    directory.mkdir(exist_ok=True)
    os.chmod(directory, 0o755)
    candidate = directory / 'candidate.Caddyfile'
    atomic(candidate, gateway_config(slot, cfg), mode=0o644)
    run('docker', 'exec', gateway_name, 'caddy', 'validate', '--config', '/etc/caddy/candidate.Caddyfile', '--adapter', 'caddyfile', capture_output=True)
    os.replace(candidate, directory / 'Caddyfile')
    os.chmod(directory / 'Caddyfile', 0o644)
    run('docker', 'exec', gateway_name, 'caddy', 'reload', '--config', '/etc/caddy/Caddyfile', '--adapter', 'caddyfile', capture_output=True)
    headers = {'Host': cfg['LOTUSBOARD_HOST']}
    probe_token = cfg['LOTUSBOARD_DEPLOYMENT_PROBE_TOKEN'].strip()
    if probe_token:
        headers['X-Deployment-Probe'] = probe_token
    url = f"http://127.0.0.1:{cfg['LOTUSBOARD_GATEWAY_HOST_PORT']}/api/v1/guest/comm/config"
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=15) as response:
        assert response.status == 200 and response.headers.get('X-Deployment-Slot') == slot


def stop_background(slot, force_on_error=False):
    # Disable resurrection before stopping, including after an interrupted deploy.
    errors = []
    for role in ('scheduler', 'worker'):
        container = name(slot, role)
        if subprocess.run(['docker', 'inspect', container], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode != 0:
            continue
        try:
            run('docker', 'update', '--restart=no', container, stdout=subprocess.DEVNULL)
            run('docker', 'stop', '--signal', 'SIGTERM', '-t', '150', container, stdout=subprocess.DEVNULL)
            code = run('docker', 'inspect', '--format', '{{.State.ExitCode}}', container, capture_output=True).stdout.strip()
            if code == '137' or (role == 'scheduler' and code != '0'):
                raise RuntimeError(f'{container} failed graceful shutdown (exit {code})')
        except Exception as exc:
            if not force_on_error:
                raise
            errors.append(f'{container}: {exc}')
            subprocess.run(['docker', 'update', '--restart=no', container], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.run(['docker', 'kill', container], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if errors:
        raise RuntimeError('; '.join(errors))


def start_background(slot):
    dc('up', '-d', f'worker-{slot}')
    healthy(name(slot, 'worker'), timeout=90)
    dc('up', '-d', f'scheduler-{slot}')
    # Scheduler runs on the minute boundary with start_period=70s; allow 120s for first heartbeat.
    healthy(name(slot, 'scheduler'), timeout=120)
    for role in ('worker', 'scheduler'):
        run('docker', 'update', '--restart=always', name(slot, role), stdout=subprocess.DEVNULL)


def check_platform_reqs(container):
    has_composer = subprocess.run(
        ['docker', 'exec', container, 'sh', '-c', 'command -v composer >/dev/null 2>&1'],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ).returncode == 0
    if has_composer:
        run('docker', 'exec', '-w', '/www', container, 'composer', 'check-platform-reqs', '--no-dev', capture_output=True)
        return
    # Hardened runtime images omit composer; verify Composer's generated platform_check.php directly.
    php_check = (
        "if (file_exists('/www/vendor/composer/platform_check.php')) { "
        "require '/www/vendor/composer/platform_check.php'; "
        "} "
        "$c = json_decode(file_get_contents('/www/composer.json'), true); "
        "foreach (($c['require'] ?? []) as $pkg => $ver) { "
        "if (strpos($pkg, 'ext-') === 0 && !extension_loaded(substr($pkg, 4))) { "
        "fwrite(STDERR, 'Missing extension: ' . $pkg . PHP_EOL); exit(1); } }"
    )
    run('docker', 'exec', '-w', '/www', container, 'php', '-r', php_check, capture_output=True)


def promote(state, slot, settings=None):
    cfg = settings if settings is not None else load_settings()
    compose(state, cfg)
    old = state.get('active')
    if old == slot:
        verify(slot, True, cfg)
        return
    healthy(name(slot, 'web'))
    verify(slot, False, cfg)
    handoff_path = ROOT / 'handoff.json'
    handoff_data = {'from': old, 'to': slot, 'started': time.time()}
    atomic(handoff_path, json.dumps(handoff_data, indent=2) + '\n', mode=0o600)
    try:
        if old:
            stop_background(old)
        reload_gateway(slot, cfg)
        start_background(slot)
        verify(slot, True, cfg)
        state['active'] = slot
        save(state)
        compose(state, cfg)
        handoff_path.unlink(missing_ok=True)
    except BaseException as exc:
        rollback_errors = []
        try:
            stop_background(slot, force_on_error=True)
        except Exception as rb_exc:
            rollback_errors.append(f'stop_background({slot}): {rb_exc}')
        if old:
            for step_name, fn in (
                (f'reload_gateway({old})', lambda: reload_gateway(old, cfg)),
                (f'start_background({old})', lambda: start_background(old)),
                ('compose(state)', lambda: compose(state, cfg)),
            ):
                try:
                    fn()
                except Exception as rb_exc:
                    rollback_errors.append(f'{step_name}: {rb_exc}')
        if old and not rollback_errors:
            handoff_path.unlink(missing_ok=True)
        else:
            handoff_data['failed_error'] = f'{type(exc).__name__}: {exc}'
            handoff_data['rollback_errors'] = rollback_errors
            try:
                atomic(handoff_path, json.dumps(handoff_data, indent=2) + '\n', mode=0o600)
            except Exception:
                pass
            if rollback_errors:
                print('Rollback encountered errors: ' + '; '.join(rollback_errors), file=sys.stderr, flush=True)
        raise


PRECOMPRESS_EXTENSIONS = {'.js', '.css', '.svg', '.json'}
PRECOMPRESS_MIN_BYTES = 1024


def precompress_assets(root_dir, min_bytes=PRECOMPRESS_MIN_BYTES):
    """Generate .gz (stdlib) and .zst (when zstd CLI is available) sidecars for static assets."""
    root = Path(root_dir)
    asset_dirs = []
    admin_assets = root / 'public' / 'assets'
    if admin_assets.is_dir():
        asset_dirs.append(admin_assets)
    theme_root = root / 'public' / 'theme'
    if theme_root.is_dir():
        for theme_dir in sorted(theme_root.iterdir()):
            theme_assets = theme_dir / 'assets'
            if theme_assets.is_dir():
                asset_dirs.append(theme_assets)

    zstd_bin = shutil.which('zstd')
    stats = {'scanned': 0, 'gz_written': 0, 'zst_written': 0}

    for base in asset_dirs:
        for path in sorted(base.rglob('*')):
            if not path.is_file() or path.is_symlink():
                continue
            if path.suffix.lower() not in PRECOMPRESS_EXTENSIONS:
                continue
            st = path.stat()
            if st.st_size < min_bytes:
                continue
            stats['scanned'] += 1
            raw = path.read_bytes()

            gz_data = gzip.compress(raw, compresslevel=9, mtime=0)
            gz_path = path.with_name(path.name + '.gz')
            if len(gz_data) < len(raw):
                gz_tmp = path.with_name(f'.{path.name}.gz.{os.getpid()}.tmp')
                try:
                    gz_tmp.write_bytes(gz_data)
                    os.chmod(gz_tmp, 0o644)
                    os.utime(gz_tmp, (st.st_atime, st.st_mtime))
                    os.replace(gz_tmp, gz_path)
                    stats['gz_written'] += 1
                except BaseException:
                    gz_tmp.unlink(missing_ok=True)
                    raise
            elif gz_path.exists():
                gz_path.unlink()

            if zstd_bin:
                zst_path = path.with_name(path.name + '.zst')
                zst_tmp = path.with_name(f'.{path.name}.zst.{os.getpid()}.tmp')
                try:
                    proc = subprocess.run(
                        [zstd_bin, '-q', '-19', '--force', '-o', str(zst_tmp), str(path)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        check=False,
                    )
                    if proc.returncode == 0 and zst_tmp.exists() and zst_tmp.stat().st_size < len(raw):
                        os.chmod(zst_tmp, 0o644)
                        os.utime(zst_tmp, (st.st_atime, st.st_mtime))
                        os.replace(zst_tmp, zst_path)
                        stats['zst_written'] += 1
                    else:
                        zst_tmp.unlink(missing_ok=True)
                        if zst_path.exists():
                            zst_path.unlink()
                except BaseException:
                    zst_tmp.unlink(missing_ok=True)
                    raise

    return stats


def prepare(state, slot, release, image, source=None, settings=None):
    cfg = settings if settings is not None else load_settings()
    source = source or SOURCE
    image_id = run('docker', 'image', 'inspect', '--format', '{{.Id}}', image, capture_output=True).stdout.strip()
    if slot == state.get('active'):
        raise RuntimeError('Refusing to overwrite the active slot')
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,100}', release):
        raise ValueError('Invalid release identifier')
    destination = ROOT / 'releases' / release
    runtime_dir = ROOT / 'runtime' / release
    if destination.exists():
        raise RuntimeError('Release already exists; use a new immutable release identifier')
    # Old web must have no in-flight HTTP connections (ESTABLISHED or CLOSE_WAIT) before replacing its bind mount.
    container = name(slot, 'web')
    inspect = subprocess.run(['docker', 'inspect', container], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if inspect.returncode == 0:
        deadline = time.monotonic() + 150
        while subprocess.run(['docker', 'exec', container, 'sh', '-c', DRAIN_PROBE_CMD], stdout=subprocess.DEVNULL).returncode:
            if time.monotonic() > deadline:
                raise RuntimeError(f'{container} still has HTTP connections; preserving the old release')
            time.sleep(2)
        stop_background(slot)

    def ignore(path, names):
        relative = Path(path).relative_to(source)
        skipped = {'.git', '.env', 'core'}
        if relative == Path('.'):
            skipped |= {'storage'}
        if relative == Path('bootstrap/cache'):
            skipped |= {n for n in names if n != '.gitignore'}
        return [n for n in names if n in skipped or n.startswith('core.')]

    previous_slot = copy.deepcopy(state['slots'].get(slot))
    candidate_state = copy.deepcopy(state)
    candidate_state['slots'][slot] = {'release': release, 'image': image_id, 'image_tag': image}
    created_destination = False
    try:
        destination.parent.mkdir(exist_ok=True)
        shutil.copytree(source, destination, symlinks=True, ignore=ignore)
        created_destination = True
        for directory in ('storage', 'config/theme', 'public/theme', 'resources/rules'):
            (destination / directory).mkdir(parents=True, exist_ok=True)
        (destination / '.env').touch()
        (destination / 'config/v2board.php').touch(exist_ok=True)
        precompress_assets(destination)
        # Stage candidate compose.json ONLY; do NOT persist state.json until healthy + verified.
        compose(candidate_state, cfg)
        dc('up', '-d', f'web-{slot}')
        healthy(container)
        check_platform_reqs(container)
        verify(slot, False, cfg)
        state['slots'][slot] = candidate_state['slots'][slot]
        save(state)
        compose(state, cfg)
    except BaseException:
        # Restore previous slot compose & clean up failed release artifacts without polluting state.json.
        if previous_slot is not None:
            state['slots'][slot] = previous_slot
        else:
            state['slots'].pop(slot, None)
        try:
            compose(state, cfg)
            if previous_slot is not None:
                dc('up', '-d', f'web-{slot}')
            else:
                subprocess.run(['docker', 'rm', '-f', container], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception as cleanup_exc:
            print(f'Warning: prepare cleanup failed for {slot}: {cleanup_exc}', file=sys.stderr, flush=True)
        if created_destination and destination.exists():
            shutil.rmtree(destination, ignore_errors=True)
        if runtime_dir.exists():
            shutil.rmtree(runtime_dir, ignore_errors=True)
        raise


def prune(state, keep=None, dry_run=False, settings=None):
    cfg = settings if settings is not None else load_settings()
    keep_count = int(cfg['LOTUSBOARD_KEEP_RELEASES']) if keep is None else int(keep)
    if keep_count < 0:
        raise ValueError('--keep must be >= 0')
    protected = {entry['release'] for entry in state.get('slots', {}).values() if entry.get('release')}
    releases_dir = ROOT / 'releases'
    runtime_dir = ROOT / 'runtime'
    candidates = {}
    for base_dir in (releases_dir, runtime_dir):
        if not base_dir.exists():
            continue
        for child in base_dir.iterdir():
            if not child.is_dir() or child.name in protected:
                continue
            mtime = child.stat().st_mtime
            if child.name not in candidates or mtime > candidates[child.name]:
                candidates[child.name] = mtime
    ordered = sorted(candidates.keys(), key=lambda rel: candidates[rel], reverse=True)
    kept = ordered[:keep_count]
    to_remove = ordered[keep_count:]
    removed = []
    for rel in to_remove:
        if not dry_run:
            for base_dir in (releases_dir, runtime_dir):
                target = base_dir / rel
                if target.exists():
                    shutil.rmtree(target)
        removed.append(rel)
    summary = {
        'dry_run': dry_run,
        'protected': sorted(protected),
        'kept': kept,
        'removed': removed,
    }
    print(json.dumps(summary, indent=2), flush=True)
    return summary


def main():
    cfg = load_settings()
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    p = sub.add_parser('prepare')
    p.add_argument('slot', choices=SLOTS)
    p.add_argument('release')
    p.add_argument('--image', default=cfg['LOTUSBOARD_APP_IMAGE'])
    p.add_argument('--source', type=Path, help='Prepared source + vendor tree; defaults to the legacy production tree')
    p = sub.add_parser('promote')
    p.add_argument('slot', choices=SLOTS)
    sub.add_parser('status')
    sub.add_parser('recover', help='Restore the persisted active slot after an interrupted handoff')
    p = sub.add_parser('verify')
    p.add_argument('slot', choices=SLOTS)
    p.add_argument('--gateway', action='store_true')
    p = sub.add_parser('prune', help='Garbage-collect unreferenced historical releases and runtime dirs')
    p.add_argument('--keep', type=int, default=int(cfg['LOTUSBOARD_KEEP_RELEASES']), help='Number of historical unreferenced releases to keep')
    p.add_argument('--dry-run', action='store_true', help='Preview deletions without removing directories')
    p = sub.add_parser('gateway-config', help='Render the hardened Caddyfile for a slot')
    p.add_argument('slot', choices=SLOTS)
    p = sub.add_parser('precompress', help='Generate .gz/.zst precompressed sidecars under public/{assets,theme/*/assets}')
    p.add_argument('target', type=Path, nargs='?', default=SOURCE, help='App root directory containing public/ (default: legacy lotusboard tree)')
    args = parser.parse_args()
    if args.command == 'gateway-config':
        print(gateway_config(args.slot, cfg), end='')
        return
    if args.command == 'precompress':
        print(json.dumps(precompress_assets(args.target.resolve()), indent=2), flush=True)
        return
    os.umask(0o027)
    lock_path = ROOT / '.deploy.lock'
    with lock_path.open('w') as lock:
        os.chmod(lock_path, 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = load() if STATE.exists() else {'active': None, 'slots': {}}
        if (ROOT / 'handoff.json').exists() and args.command not in ('recover', 'status'):
            raise RuntimeError('Interrupted handoff found; run recover before preparing or promoting')
        if args.command == 'prepare':
            prepare(state, args.slot, args.release, args.image, args.source.resolve() if args.source else None, cfg)
        elif args.command == 'promote':
            promote(state, args.slot, cfg)
        elif args.command == 'verify':
            verify(args.slot, args.gateway, cfg)
        elif args.command == 'prune':
            prune(state, keep=args.keep, dry_run=args.dry_run, settings=cfg)
        elif args.command == 'recover':
            slot = state['active']
            if not slot:
                raise RuntimeError('No committed active slot; inspect the initial migration backup')
            for candidate in SLOTS:
                stop_background(candidate, force_on_error=True)
            reload_gateway(slot, cfg)
            start_background(slot)
            verify(slot, True, cfg)
            compose(state, cfg)
            (ROOT / 'handoff.json').unlink(missing_ok=True)
        else:
            print(json.dumps(state, indent=2))
            dc('ps', '-a')


if __name__ == '__main__':
    main()
