#!/usr/bin/env python3
"""Unit tests for blue/green config generation, mount isolation, state machine, and rollback."""
from __future__ import annotations

import configparser
import gzip
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest import mock

import yaml

import manage
import migrate

SAKURANEKO_DIR = manage.ROOT.parent / 'SakuraNeko'


def _has_sakuraneko():
    return (SAKURANEKO_DIR / 'php84' / 'Dockerfile').is_file()


class TestBlueGreenConfigs(unittest.TestCase):
    def test_settings_precedence_and_digest_pinning(self):
        with tempfile.TemporaryDirectory() as td:
            env_file = Path(td) / 'config.env'
            env_file.write_text(
                '# comment\n'
                'LOTUSBOARD_HOST=panel.example.com\n'
                'LOTUSBOARD_GATEWAY_IMAGE="caddy:2.11.9-alpine"\n'
                'LOTUSBOARD_GATEWAY_IMAGE_DIGEST=abcdef123456\n'
            )
            cfg = manage.load_settings(env_file=env_file, environ={'LOTUSBOARD_HOST': 'override.example.com'})
            self.assertEqual(cfg['LOTUSBOARD_HOST'], 'override.example.com')
            self.assertEqual(
                manage.resolved_gateway_image(cfg),
                'caddy:2.11.9-alpine@sha256:abcdef123456',
            )

    def test_gateway_caddyfile_hardened_and_slot_hidden_from_public(self):
        cfg = manage.load_settings(env_file=Path('/nonexistent'), environ={})
        caddy = manage.gateway_config('green', cfg)
        self.assertIn('servers {\n        trusted_proxies static private_ranges 2001:db8::/32', caddy)
        self.assertIn('encode zstd gzip', caddy)
        self.assertIn('-Server', caddy)
        self.assertIn('X-Content-Type-Options "nosniff"', caddy)
        self.assertIn('X-Frame-Options "SAMEORIGIN"', caddy)
        self.assertIn('Referrer-Policy "strict-origin-when-cross-origin"', caddy)
        self.assertIn('fail_duration 15s', caddy)
        self.assertIn('max_fails 3', caddy)
        self.assertIn('unhealthy_status 502 503 504', caddy)
        self.assertIn('versions h2c 2', caddy)
        self.assertIn('dial_timeout 5s', caddy)
        self.assertIn('response_header_timeout 95s', caddy)
        self.assertIn('keepalive_idle_conns 64', caddy)
        self.assertIn('keepalive_idle_conns_per_host 64', caddy)
        self.assertIn('reverse_proxy v2board-web-green:80 {', caddy)
        # Deprecated per-proxy trusted_proxies must not appear inside reverse_proxy.
        rp_block = caddy.split('reverse_proxy v2board-web-green:80 {', 1)[1]
        self.assertNotIn('trusted_proxies', rp_block)
        # Slot header must be scoped to @internal_probe, never unconditional.
        self.assertNotRegex(caddy, r'(?m)^\s*header\s+X-Deployment-Slot\b')
        self.assertIn('header @internal_probe X-Deployment-Slot green', caddy)
        self.assertNotIn('@token_probe', caddy)

    def test_gateway_caddyfile_h2c_can_be_disabled(self):
        cfg = manage.load_settings(
            env_file=Path('/nonexistent'),
            environ={'LOTUSBOARD_GATEWAY_H2C': 'false'},
        )
        caddy = manage.gateway_config('blue', cfg)
        self.assertNotIn('versions h2c 2', caddy)
        self.assertIn('keepalive_idle_conns_per_host 64', caddy)

    def test_gateway_caddyfile_optional_probe_token_and_injection_guard(self):
        cfg = manage.load_settings(
            env_file=Path('/nonexistent'),
            environ={'LOTUSBOARD_DEPLOYMENT_PROBE_TOKEN': 'secret-probe-42'},
        )
        caddy = manage.gateway_config('blue', cfg)
        self.assertIn('header X-Deployment-Probe "secret-probe-42"', caddy)
        self.assertIn('header @token_probe X-Deployment-Slot blue', caddy)

        bad_cfg = manage.load_settings(
            env_file=Path('/nonexistent'),
            environ={'LOTUSBOARD_DEPLOYMENT_PROBE_TOKEN': 'bad"token'},
        )
        with self.assertRaises(ValueError):
            manage.gateway_config('blue', bad_cfg)

    def test_web_caddyfile_trusted_proxies_and_no_redundant_try_files(self):
        text = (manage.CONF_DIR / 'web.Caddyfile').read_text()
        self.assertIn('protocols h1 h2 h2c', text)
        self.assertIn('trusted_proxies static private_ranges', text)
        self.assertNotIn('try_files', text)
        self.assertIn('/fpm-status', text)
        self.assertIn('/fpm-ping', text)
        self.assertIn('Cache-Control "public, max-age=31536000, immutable"', text)
        self.assertIn('Cache-Control "public, max-age=86400, stale-while-revalidate=604800"', text)
        self.assertIn('php_fastcgi unix//run/php/php-cgi.sock {', text)
        self.assertIn('dial_timeout 5s', text)
        self.assertIn('read_timeout 100s', text)
        self.assertIn('write_timeout 30s', text)
        self.assertNotIn('transport fastcgi', text)
        self.assertIn('precompressed zstd gzip', text)

    def test_static_conf_files_hardening(self):
        worker_cfg = configparser.ConfigParser(interpolation=None)
        worker_cfg.read(manage.CONF_DIR / 'worker-supervisord.conf')
        worker_programs = [s for s in worker_cfg.sections() if s.startswith('program:')]
        self.assertEqual(worker_programs, ['program:horizon'])
        self.assertNotIn('queue:work', worker_cfg['program:horizon']['command'])

        web_cfg = configparser.ConfigParser(interpolation=None)
        web_cfg.read(manage.CONF_DIR / 'web-supervisord.conf')
        self.assertGreater(int(web_cfg['program:caddy']['priority']), int(web_cfg['program:php-fpm']['priority']))
        self.assertEqual(web_cfg['program:php-fpm']['stopsignal'], 'QUIT')
        total_wait = int(web_cfg['program:caddy']['stopwaitsecs']) + int(web_cfg['program:php-fpm']['stopwaitsecs'])
        self.assertLess(total_wait, 150)

        blacklist = (manage.CONF_DIR / 'opcache-blacklist.txt').read_text().splitlines()
        self.assertIn('/www/config/v2board.php', blacklist)
        self.assertIn('/www/config/theme/*', blacklist)
        self.assertIn('/runtime/views/*', blacklist)

        ini_paths = [manage.CONF_DIR / 'php.ini']
        if _has_sakuraneko():
            ini_paths.append(SAKURANEKO_DIR / 'php84' / 'php.ini')
        for ini_path in ini_paths:
            ini_text = ini_path.read_text()
            self.assertIn('opcache.jit', ini_text)
            self.assertRegex(ini_text, r'opcache\.jit\s*=\s*tracing')
            self.assertRegex(ini_text, r'opcache\.jit_buffer_size\s*=\s*64M')
            self.assertRegex(ini_text, r'realpath_cache_size\s*=\s*8192K')
            self.assertRegex(ini_text, r'realpath_cache_ttl\s*=\s*600')

        fpm_paths = [manage.CONF_DIR / 'php-fpm.conf']
        if _has_sakuraneko():
            fpm_paths.append(SAKURANEKO_DIR / 'php84' / 'php-fpm.conf')
        for fpm_path in fpm_paths:
            fpm_cfg = configparser.ConfigParser(interpolation=None)
            fpm_cfg.read(fpm_path)
            self.assertEqual(fpm_cfg['global']['rlimit_files'], '65535')
            self.assertEqual(fpm_cfg['www']['listen'], '/run/php/php-cgi.sock')
            self.assertEqual(fpm_cfg['www']['listen.backlog'], '2048')
            self.assertEqual(fpm_cfg['www']['pm.max_children'], '${FPM_MAX_CHILDREN:-32}')
            self.assertEqual(fpm_cfg['www']['pm.max_requests'], '1000')
            self.assertEqual(fpm_cfg['www']['slowlog'], '/proc/self/fd/2')
            self.assertEqual(fpm_cfg['www']['user'], '${FPM_USER:-root}')

        crontab = (manage.CONF_DIR / 'crontab').read_text()
        self.assertTrue(crontab.endswith('\n'))

    def test_sakuraneko_php84_dockerfile_trixie_multistage_caddy211(self):
        if not _has_sakuraneko():
            self.skipTest('SakuraNeko submodule is not initialized')
        dockerfile = SAKURANEKO_DIR / 'php84' / 'Dockerfile'
        text = dockerfile.read_text()
        self.assertIn('ARG PHP_IMAGE=php:8.4.28-fpm-trixie', text)
        self.assertIn('ARG CADDY_IMAGE=caddy:2.11.9', text)
        self.assertIn('libzstd-dev', text)
        self.assertIn('enable-redis-igbinary="yes" enable-redis-zstd="yes"', text)
        self.assertIn('COPY --from=caddy-bin /usr/bin/caddy /usr/bin/caddy', text)
        self.assertIn('STOPSIGNAL SIGTERM', text)
        self.assertIn('/run/php/php-cgi.sock', text)
        self.assertIn('FROM runtime-base AS build', text)
        self.assertTrue(text.strip().endswith('FROM runtime-base AS runtime'))
        runtime_base = text.split('FROM ${PHP_IMAGE} AS runtime-base', 1)[1].split('FROM runtime-base AS build', 1)[0]
        runtime_code = '\n'.join(l for l in runtime_base.splitlines() if not l.lstrip().startswith('#'))
        self.assertIn('libzstd1', runtime_code)
        self.assertIn('/run/php', runtime_code)
        self.assertNotIn('-dev', runtime_code)
        self.assertNotIn('composer', runtime_code)
        self.assertNotIn('git', runtime_code)

    def test_ci_workflows_valid_yaml(self):
        ci_path = manage.ROOT.parent / '.github' / 'workflows' / 'ci.yml'
        ci = yaml.safe_load(ci_path.read_text())
        self.assertIn('validate', ci['jobs'])
        steps_text = json.dumps(ci['jobs']['validate']['steps'])
        self.assertIn('unittest', steps_text)
        self.assertIn('caddy:2.11.9-alpine', steps_text)
        self.assertIn('php -l', steps_text)

        ghcr_path = SAKURANEKO_DIR / '.github' / 'workflows' / 'ghcr.yml'
        if ghcr_path.is_file():
            ghcr = yaml.safe_load(ghcr_path.read_text())
            ghcr_text = json.dumps(ghcr['jobs']['build-and-push']['steps'])
            self.assertIn('actions/checkout@v4', ghcr_text)
            self.assertIn('docker/build-push-action@v6', ghcr_text)
            self.assertIn('./php84', ghcr_text)
            self.assertIn('ghcr.io/hexonal/sakuraneko', ghcr_text)
            self.assertNotIn('ghcr.io/lotusnetwork/sakuraneko', ghcr_text)

    def test_compose_mount_isolation_and_hardening(self):
        cfg = manage.load_settings(env_file=Path('/nonexistent'), environ={})
        state = {
            'active': 'blue',
            'slots': {
                'blue': {'release': 'rel-1', 'image': 'sha256:aaa'},
                'green': {'release': 'rel-2', 'image': 'sha256:bbb'},
            },
        }
        root = Path('/srv/lotusboard-docker/bluegreen')
        data = manage.compose_dict(state, cfg, root=root, source=Path('/srv/lotusboard-docker/lotusboard'))
        self.assertEqual(set(data['services']), {
            'web-blue', 'worker-blue', 'scheduler-blue',
            'web-green', 'worker-green', 'scheduler-green',
        })
        for svc_name, svc in data['services'].items():
            # Isolated mount: ONLY bluegreen/conf is mounted to /opt/bluegreen:ro.
            self.assertIn(f'{root / "conf"}:/opt/bluegreen:ro', svc['volumes'])
            self.assertNotIn(f'{root}:/opt/bluegreen:ro', svc['volumes'])
            for vol in svc['volumes']:
                self.assertNotIn('backups', vol)
                self.assertNotIn('state.json', vol)
                self.assertNotIn('compose.json', vol)
            self.assertEqual(svc['security_opt'], ['no-new-privileges:true'])
            self.assertEqual(svc['dns_opt'], ['ndots:1', 'single-request-reopen'])
            self.assertEqual(svc['environment']['FPM_MAX_CHILDREN'], '32')
            self.assertNotIn('REDIS_PERSISTENT', svc['environment'])
            self.assertNotIn('REDIS_SERIALIZER', svc['environment'])
            self.assertNotIn('REDIS_COMPRESSION', svc['environment'])
            self.assertEqual(svc['logging']['driver'], 'json-file')
            self.assertIn('max-size', svc['logging']['options'])
            self.assertIn('max-file', svc['logging']['options'])
            self.assertIn('mem_limit', svc)
            self.assertIn('cpus', svc)
            self.assertIn('pids_limit', svc)
            self.assertEqual(svc['stop_signal'], 'SIGTERM')
            if svc_name.startswith('web-'):
                self.assertEqual(svc['tmpfs'], ['/run/php'])
                self.assertEqual(svc['sysctls'], {'net.core.somaxconn': 4096})
                tp = svc['environment']['TRUSTED_PROXIES']
                self.assertNotIn('private_ranges', tp)
                self.assertEqual(
                    tp,
                    '127.0.0.1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fc00::/7,::1,2001:db8::/32',
                )
            if svc_name.startswith('worker-'):
                self.assertIn('n != 1', svc['healthcheck']['test'][1])
                self.assertIn('horizon', svc['healthcheck']['test'][1])

    def test_redis_env_passthrough_to_all_roles(self):
        cfg = manage.load_settings(
            env_file=Path('/nonexistent'),
            environ={
                'REDIS_PERSISTENT': 'true',
                'REDIS_SERIALIZER': 'igbinary',
                'REDIS_COMPRESSION': 'zstd',
            },
        )
        state = {'active': 'blue', 'slots': {'blue': {'release': 'rel-1', 'image': 'sha256:aaa'}}}
        data = manage.compose_dict(state, cfg, root=Path('/srv/bg'), source=Path('/srv/app'))
        for role in ('web-blue', 'worker-blue', 'scheduler-blue'):
            env = data['services'][role]['environment']
            self.assertEqual(env['REDIS_PERSISTENT'], 'true')
            self.assertEqual(env['REDIS_SERIALIZER'], 'igbinary')
            self.assertEqual(env['REDIS_COMPRESSION'], 'zstd')

    def test_laravel_trusted_proxies_derivation_and_override(self):
        # Default includes private ranges + 2001:db8::/32 matching lotusboard/config/trustedproxy.php format.
        default_cfg = manage.load_settings(env_file=Path('/nonexistent'), environ={})
        self.assertEqual(
            manage.laravel_trusted_proxies(default_cfg),
            '127.0.0.1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fc00::/7,::1,2001:db8::/32',
        )
        # ULA migration drops 2001:db8::/32 cleanly since fd00:18:9::9 is already in fc00::/7.
        ula_cfg = manage.load_settings(
            env_file=Path('/nonexistent'),
            environ={
                'LOTUSBOARD_TRUSTED_PROXIES': 'private_ranges',
                'LOTUSBOARD_GATEWAY_IPV6': 'fd00:18:9::9',
            },
        )
        self.assertEqual(
            manage.laravel_trusted_proxies(ula_cfg),
            '127.0.0.1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fc00::/7,::1',
        )
        # If operator drops 2001:db8::/32 from LOTUSBOARD_TRUSTED_PROXIES while gateway IPv6 is still 2001:db8::9,
        # the gateway IPv6 is auto-appended so Laravel still trusts the fixed gateway.
        legacy_gw_cfg = manage.load_settings(
            env_file=Path('/nonexistent'),
            environ={
                'LOTUSBOARD_TRUSTED_PROXIES': 'private_ranges',
                'LOTUSBOARD_GATEWAY_IPV6': '2001:db8::9',
            },
        )
        self.assertEqual(
            manage.laravel_trusted_proxies(legacy_gw_cfg),
            '127.0.0.1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fc00::/7,::1,2001:db8::9',
        )
        # Explicit override is passed through verbatim.
        explicit_cfg = manage.load_settings(
            env_file=Path('/nonexistent'),
            environ={'LOTUSBOARD_LARAVEL_TRUSTED_PROXIES': '172.18.0.9,2001:db8::9'},
        )
        self.assertEqual(manage.laravel_trusted_proxies(explicit_cfg), '172.18.0.9,2001:db8::9')

    def test_gateway_service_spec_and_migrate_compose_patch(self):
        cfg = manage.load_settings(env_file=Path('/nonexistent'), environ={})
        spec = manage.gateway_service_spec(cfg, root=Path('/srv/bluegreen'))
        self.assertEqual(spec['image'], 'caddy:2.11.9-alpine')
        self.assertTrue(spec['read_only'])
        self.assertEqual(spec['tmpfs'], ['/tmp', '/config', '/data'])
        self.assertEqual(spec['cap_drop'], ['ALL'])
        self.assertEqual(spec['cap_add'], ['NET_BIND_SERVICE'])
        self.assertEqual(spec['security_opt'], ['no-new-privileges:true'])
        self.assertEqual(spec['sysctls'], {'net.core.somaxconn': 4096})
        self.assertEqual(spec['dns_opt'], ['ndots:1', 'single-request-reopen'])
        self.assertIn('wget', spec['healthcheck']['test'][1])
        self.assertIn('curl', spec['healthcheck']['test'][1])

        sample_compose = (
            'services:\n'
            '  nginx:\n'
            '    image: nginx:1.27\n'
            '  v2board-new:\n'
            '    image: ix-lotusboard:php84-20261109\n'
            '    ports:\n'
            '      - "84:80"\n'
            '  redis:\n'
            '    image: redis:7\n'
        )
        updated = migrate.render_updated_compose(sample_compose, 'v2board-new', spec)
        parsed = yaml.safe_load(updated)
        self.assertEqual(parsed['services']['nginx'], {'image': 'nginx:1.27'})
        self.assertEqual(parsed['services']['redis'], {'image': 'redis:7'})
        self.assertEqual(parsed['services']['v2board-new'], spec)

    def test_drain_probe_detects_established_and_close_wait_ignores_loopback(self):
        header = '  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n'
        cases = [
            # Loopback ESTABLISHED on :80 -> ignored (exit 0)
            (header + '   0: 0100007F:0050 0100007F:C350 01 0:0 0:0 0 0 0 0\n', '', 0),
            # IPv6 loopback ESTABLISHED on :80 -> ignored (exit 0)
            (header, header + '   0: 00000000000000000000000000000000:0050 00000000000000000000000001000000:C350 01 0:0 0:0 0 0 0 0\n', 0),
            # External TIME_WAIT (06) on :80 -> ignored (exit 0)
            (header + '   0: 0A0012AC:0050 090012AC:C350 06 0:0 0:0 0 0 0 0\n', '', 0),
            # External ESTABLISHED (01) on :80 -> blocks (exit 1)
            (header + '   0: 0A0012AC:0050 090012AC:C350 01 0:0 0:0 0 0 0 0\n', '', 1),
            # External CLOSE_WAIT (08) on :80 -> blocks (exit 1)
            (header + '   0: 0A0012AC:0050 090012AC:C350 08 0:0 0:0 0 0 0 0\n', '', 1),
        ]
        for tcp4, tcp6, expected_rc in cases:
            with tempfile.TemporaryDirectory() as td:
                f4 = Path(td) / 'tcp'
                f6 = Path(td) / 'tcp6'
                f4.write_text(tcp4)
                f6.write_text(tcp6)
                cmd = manage.DRAIN_PROBE_CMD.replace('/proc/net/tcp /proc/net/tcp6', f'{f4} {f6}')
                res = subprocess.run(['sh', '-c', cmd], check=False)
                self.assertEqual(res.returncode, expected_rc)


class TestBlueGreenStateMachine(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.base = Path(self.td.name)
        self.root = self.base / 'bluegreen'
        self.conf = self.root / 'conf'
        self.conf.mkdir(parents=True)
        self.source = self.base / 'lotusboard'
        (self.source / 'public').mkdir(parents=True)
        (self.source / 'public/index.php').write_text('<?php echo 1;')
        self.patchers = [
            mock.patch.object(manage, 'ROOT', self.root),
            mock.patch.object(manage, 'CONF_DIR', self.conf),
            mock.patch.object(manage, 'STATE', self.root / 'state.json'),
            mock.patch.object(manage, 'SOURCE', self.source),
        ]
        for p in self.patchers:
            p.start()

    def tearDown(self):
        for p in reversed(self.patchers):
            p.stop()
        self.td.cleanup()

    def test_prepare_failure_does_not_pollute_state_and_cleans_up(self):
        initial = {
            'active': 'blue',
            'slots': {
                'blue': {'release': 'rel-blue', 'image': 'sha256:blue'},
                'green': {'release': 'rel-green-old', 'image': 'sha256:old'},
            },
        }
        manage.save(initial)
        state = manage.load()
        cfg = manage.load_settings(env_file=self.root / 'missing.env', environ={})

        with mock.patch.object(manage, 'run', return_value=mock.Mock(stdout='sha256:new\n')), \
             mock.patch.object(manage.subprocess, 'run', return_value=mock.Mock(returncode=1)), \
             mock.patch.object(manage, 'dc'), \
             mock.patch.object(manage, 'healthy'), \
             mock.patch.object(manage, 'check_platform_reqs'), \
             mock.patch.object(manage, 'verify', side_effect=RuntimeError('verify failed')):
            with self.assertRaisesRegex(RuntimeError, 'verify failed'):
                manage.prepare(state, 'green', 'rel-green-bad', 'img:new', source=self.source, settings=cfg)

        persisted = manage.load()
        self.assertEqual(persisted, initial)
        self.assertEqual(state['slots']['green']['release'], 'rel-green-old')
        self.assertFalse((self.root / 'releases' / 'rel-green-bad').exists())
        self.assertFalse((self.root / 'runtime' / 'rel-green-bad').exists())

    def test_precompress_assets_generates_gz_and_respects_thresholds(self):
        with tempfile.TemporaryDirectory() as td:
            app_root = Path(td)
            admin_dir = app_root / 'public' / 'assets' / 'admin'
            theme_dir = app_root / 'public' / 'theme' / 'default' / 'assets'
            admin_dir.mkdir(parents=True)
            theme_dir.mkdir(parents=True)

            big_js = admin_dir / 'umi.js'
            big_js.write_text('console.log("lotusboard");\n' * 200)
            tiny_js = admin_dir / 'tiny.js'
            tiny_js.write_text('x=1;')
            png_file = admin_dir / 'logo.png'
            png_file.write_bytes(b'\x89PNG' + b'A' * 4096)
            theme_css = theme_dir / 'umi.css'
            theme_css.write_text('.card { color: #123456; }\n' * 150)

            with mock.patch.object(manage.shutil, 'which', return_value=None):
                stats = manage.precompress_assets(app_root)

            self.assertEqual(stats['scanned'], 2)
            self.assertEqual(stats['gz_written'], 2)
            self.assertEqual(stats['zst_written'], 0)
            for src in (big_js, theme_css):
                gz = src.with_name(src.name + '.gz')
                self.assertTrue(gz.exists())
                self.assertLess(gz.stat().st_size, src.stat().st_size)
                self.assertEqual(gzip.decompress(gz.read_bytes()), src.read_bytes())
                self.assertEqual(int(gz.stat().st_mtime), int(src.stat().st_mtime))
            self.assertFalse(tiny_js.with_name('tiny.js.gz').exists())
            self.assertFalse(png_file.with_name('logo.png.gz').exists())

    def test_prepare_success_commits_state_atomically(self):
        initial = {
            'active': 'blue',
            'slots': {'blue': {'release': 'rel-blue', 'image': 'sha256:blue'}},
        }
        manage.save(initial)
        state = manage.load()
        cfg = manage.load_settings(env_file=self.root / 'missing.env', environ={})
        assets = self.source / 'public' / 'assets' / 'admin'
        assets.mkdir(parents=True, exist_ok=True)
        (assets / 'umi.js').write_text('console.log("asset");\n' * 200)

        with mock.patch.object(manage, 'run', return_value=mock.Mock(stdout='sha256:new\n')), \
             mock.patch.object(manage.subprocess, 'run', return_value=mock.Mock(returncode=1)), \
             mock.patch.object(manage, 'dc'), \
             mock.patch.object(manage, 'healthy'), \
             mock.patch.object(manage, 'check_platform_reqs'), \
             mock.patch.object(manage, 'verify'):
            manage.prepare(state, 'green', 'rel-green-ok', 'img:new', source=self.source, settings=cfg)

        persisted = manage.load()
        self.assertEqual(persisted['slots']['green']['release'], 'rel-green-ok')
        self.assertEqual(persisted['slots']['green']['image'], 'sha256:new')
        self.assertEqual(os.stat(manage.STATE).st_mode & 0o777, 0o600)
        self.assertTrue((self.root / 'releases' / 'rel-green-ok' / 'public' / 'assets' / 'admin' / 'umi.js.gz').exists())
        # Original source tree must not be mutated by prepare().
        self.assertFalse((assets / 'umi.js.gz').exists())

    def test_promote_rollback_continues_even_if_stop_new_fails(self):
        state = {
            'active': 'blue',
            'slots': {
                'blue': {'release': 'rel-blue', 'image': 'sha256:blue'},
                'green': {'release': 'rel-green', 'image': 'sha256:green'},
            },
        }
        manage.save(state)
        cfg = manage.load_settings(env_file=self.root / 'missing.env', environ={})
        calls = []

        def fake_stop(slot, force_on_error=False):
            calls.append(('stop', slot, force_on_error))
            if slot == 'green':
                raise RuntimeError('green stop exploded')

        def fake_reload(slot, settings=None):
            calls.append(('reload', slot))

        def fake_start(slot):
            calls.append(('start', slot))
            if slot == 'green':
                raise RuntimeError('green start failed')

        with mock.patch.object(manage, 'healthy'), \
             mock.patch.object(manage, 'verify'), \
             mock.patch.object(manage, 'stop_background', side_effect=fake_stop), \
             mock.patch.object(manage, 'reload_gateway', side_effect=fake_reload), \
             mock.patch.object(manage, 'start_background', side_effect=fake_start):
            with self.assertRaisesRegex(RuntimeError, 'green start failed'):
                manage.promote(state, 'green', cfg)

        # Despite stop_background('green') raising during rollback, blue gateway & background STILL restored!
        self.assertIn(('reload', 'blue'), calls)
        self.assertIn(('start', 'blue'), calls)
        # Because rollback had an error, handoff.json MUST remain so operator runs recover.
        handoff = json.loads((self.root / 'handoff.json').read_text())
        self.assertTrue(any('stop_background(green)' in err for err in handoff['rollback_errors']))

    def test_promote_clean_rollback_removes_handoff(self):
        state = {
            'active': 'blue',
            'slots': {
                'blue': {'release': 'rel-blue', 'image': 'sha256:blue'},
                'green': {'release': 'rel-green', 'image': 'sha256:green'},
            },
        }
        manage.save(state)
        cfg = manage.load_settings(env_file=self.root / 'missing.env', environ={})
        verify_calls = {'n': 0}

        def fake_verify(slot, gateway=False, settings=None):
            verify_calls['n'] += 1
            if gateway:
                raise RuntimeError('gateway verify failed')

        with mock.patch.object(manage, 'healthy'), \
             mock.patch.object(manage, 'verify', side_effect=fake_verify), \
             mock.patch.object(manage, 'stop_background'), \
             mock.patch.object(manage, 'reload_gateway') as mock_reload, \
             mock.patch.object(manage, 'start_background') as mock_start:
            with self.assertRaisesRegex(RuntimeError, 'gateway verify failed'):
                manage.promote(state, 'green', cfg)

        self.assertEqual(mock_reload.call_args_list[-1][0][0], 'blue')
        self.assertEqual(mock_start.call_args_list[-1][0][0], 'blue')
        self.assertFalse((self.root / 'handoff.json').exists())

    def test_prune_protects_slots_and_removes_oldest(self):
        state = {
            'active': 'blue',
            'slots': {
                'blue': {'release': 'rel-active', 'image': 'sha256:a'},
                'green': {'release': 'rel-standby', 'image': 'sha256:b'},
            },
        }
        names = ['rel-active', 'rel-standby', 'rel-old-1', 'rel-old-2', 'rel-old-3']
        for idx, rel in enumerate(names):
            rdir = self.root / 'releases' / rel
            tdir = self.root / 'runtime' / rel
            rdir.mkdir(parents=True)
            tdir.mkdir(parents=True)
            ts = 1700000000 + idx * 100
            os.utime(rdir, (ts, ts))
            os.utime(tdir, (ts, ts))

        summary = manage.prune(state, keep=1, dry_run=False)
        self.assertEqual(summary['protected'], ['rel-active', 'rel-standby'])
        self.assertEqual(summary['kept'], ['rel-old-3'])
        self.assertEqual(set(summary['removed']), {'rel-old-1', 'rel-old-2'})
        self.assertTrue((self.root / 'releases' / 'rel-active').exists())
        self.assertTrue((self.root / 'releases' / 'rel-standby').exists())
        self.assertTrue((self.root / 'releases' / 'rel-old-3').exists())
        self.assertFalse((self.root / 'releases' / 'rel-old-1').exists())
        self.assertFalse((self.root / 'runtime' / 'rel-old-2').exists())


if __name__ == '__main__':
    unittest.main()
