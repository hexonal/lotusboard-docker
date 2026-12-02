#!/bin/sh
# Guarded legacy script: do NOT use in-place `git submodule update --remote` or
# `v2board:update` against the blue/green PHP 8.4 production topology.
set -eu
cat >&2 <<'EOF'
Refusing to run legacy update.sh:
- Production runs a verified blue/green topology (standalone Caddy 2.11.9 gateway +
  immutable read-only release slots on PHP 8.4 Trixie).
- Running `git submodule update --remote` or `docker compose exec www php artisan v2board:update`
  bypasses verification and breaks immutable slot isolation.

Use the blue/green release manager instead (see docs/smooth-deployment.md):
  cd bluegreen
  python3 manage.py status
  python3 manage.py prepare <inactive-slot> <release-id> --source <build-dir> --image <image>
  python3 manage.py promote <inactive-slot>
EOF
exit 1
