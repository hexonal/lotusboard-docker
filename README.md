# lotusboard-docker

Lotusboard 的 Docker 运行环境和生产蓝绿部署工具。

## 当前架构（2026-12 加固版）

- **独立固定网关（`v2board-new`）**：默认运行精简官方 `caddy:2.11.9-alpine`（支持通过 `LOTUSBOARD_GATEWAY_IMAGE` / `LOTUSBOARD_GATEWAY_IMAGE_DIGEST` 锁定 digest），只读文件系统 + `/tmp`/`/config`/`/data` tmpfs、`cap_drop: [ALL]` + `NET_BIND_SERVICE`、全局 `servers { trusted_proxies static ... }`、`encode zstd gzip`、`h2c` 多路复用（`keepalive_idle_conns_per_host 64`，支持 `LOTUSBOARD_GATEWAY_H2C=false` 回退）、安全响应头、`net.core.somaxconn=4096` 与主动/被动健康检查；`X-Deployment-Slot` 仅向内部探针返回。
- **蓝绿 Web + 单活后台（`lotusboard-bg`）**：
  - 应用运行镜像源码位于 `SakuraNeko` 子模块 `php84/`，基于 **`php:8.4.28-fpm-trixie`**（Debian 13 Trixie）多阶段构建，内置官方 **Caddy 2.11.9** 与锁定版本 PECL 扩展（`igbinary 3.2.16`、`redis 6.3.0` 编入 `--enable-redis-igbinary` + `--enable-redis-zstd`），启用 PHP 8.4 Tracing JIT (`64M`)、`realpath_cache_size=8192K` 与 `/run/php/php-cgi.sock` (`tmpfs`)，默认生产镜像剔除编译期 `*-dev` 头文件与 `git`/`composer`/`unzip`（另提供 `--target build` 供依赖构建），显式声明 `STOPSIGNAL SIGTERM`。
  - 槽位 `web.Caddyfile` 启用 `protocols h1 h2 h2c`、静态资产按 `?v=*` 分级强缓存 + `file_server { precompressed zstd gzip }`（`prepare()` 自动生成 `.gz`/`.zst` 伴随文件）与 FastCGI 显式超时；PHP-FPM 补齐 `pm.max_requests=1000`、`listen.backlog=2048`、`rlimit_files=65535` 与默认 `pm.max_children=32`。
  - 容器仅挂载隔离后的只读配置目录 [`bluegreen/conf/`](bluegreen/conf/) 到 `/opt/bluegreen:ro`，不再挂载宿主机 `backups/`、`state.json`、`compose.json` 或 `config.env`。
  - 全角色统一配置 `security_opt: ["no-new-privileges:true"]`、`dns_opt`、内存/CPU/PID 上限与 `json-file` 日志轮转，支持 `REDIS_PERSISTENT`/`REDIS_SERIALIZER`/`REDIS_COMPRESSION` 透传；`worker` 由 Horizon 独占消费全队列（不再额外起重复的 `send_email` `queue:work`）。
- **部署与验证工具**：位于 [`bluegreen/`](bluegreen/)（支持 `bluegreen/config.env` 外部化配置、`manage.py prune` 旧 release GC 与多协议 `verify.php`），完整步骤见 [平滑部署文档](docs/smooth-deployment.md)。

## 已废弃的根目录遗留编排

原根目录冲突的 `docker-compose.yaml`、`docker-compose.yml` 及旧单容器 `caddy.conf`/`supervisord.conf`/`crontabs.conf`（指向已 EOL 的 PHP 7.4 / Alpine 3.15 与 MySQL 5.7）已移入 [`legacy/`](legacy/) 归档；[`update.sh`](update.sh) 已改为安全拒止脚本，防止误执行破坏蓝绿环境。

## 克隆方式

应用与运行镜像均为 Git 子模块，克隆时使用：

```sh
git clone --recurse-submodules git@github.com:hexonal/lotusboard-docker.git
```
