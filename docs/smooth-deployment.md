# 面板蓝绿部署

2026-11-09 已在日本面板服务器部署，2026-12 完成容器基座与双层代理链加固。运行栈目标为 **PHP 8.4.28 (Debian 13 Trixie)** + **Caddy 2.11.9**，数据库没有迁移。

## 现网结构

```text
公网隧道 / Nginx Proxy Manager / 本机 v2node
                         |  (公网 HTTPS 建议开启 HTTP/3 443/udp + HTTP/1.1 keepalive)
v2board-new 固定 Caddy 网关（caddy:2.11.9-alpine，宿主机 :84，172.18.0.9 / IPv6）
                         |  (h2c 多路复用 + trusted_proxies + encode zstd gzip + 被动健康检查)
         v2board-web-blue 或 v2board-web-green（h2c + 预压缩/强缓存 + /run/php tmpfs UDS + PHP 8.4 JIT）
                         |
       当前槽位的 Horizon worker + 唯一 scheduler
```

网关仍由 `/root/docker-compose/docker-compose.yaml` 管理，只运行精简官方 `caddy:2.11.9-alpine`（`read_only: true`、`/tmp`/`/config`/`/data` tmpfs、`cap_drop: [ALL]` + `NET_BIND_SERVICE`、`no-new-privileges:true`、`net.core.somaxconn=4096`、`dns_opt`、资源与日志轮转上限）。
应用由独立项目 `lotusboard-bg` 管理，宿主机脚本在 `/root/lotusboard-docker-new/bluegreen/`，**仅将静态配置子目录 `bluegreen/conf/` 以只读方式挂载到容器 `/opt/bluegreen:ro`**，宿主机 `backups/`、`state.json`、`compose.json`、`handoff.json` 与 `config.env` 绝不进入容器。

两个 web 均可保留运行，后台角色仅活动槽位运行。web 不发布宿主机端口。
网关管理端口仅在容器内部 `127.0.0.1:2019` 监听。

网关通过 `caddy reload` 切换 upstream，应用发布不重建网关，也不更换 :84、Docker 别名或 IP。
`X-Deployment-Slot` 仅对内部可信网段（`client_ip` 匹配 `LOTUSBOARD_TRUSTED_PROXIES`）或携带可选探针密钥头 `X-Deployment-Probe` 的请求返回，避免向公网泄露内部槽位拓扑。

### 双层代理信任链（真实客户端 IP）

公网流量经 Nginx / Tunnel → `v2board-new` 网关 → `v2board-web-SLOT` → PHP-FPM：
1. 网关 Caddyfile（`manage.py gateway-config <slot>`）在全局 `servers { trusted_proxies static ... }` 信任前置内网代理。
2. 槽位 `bluegreen/conf/web.Caddyfile` 同样在全局 `servers { trusted_proxies static private_ranges 2001:db8::/32 }` 信任固定网关，避免 `php_fastcgi` 覆盖 `X-Forwarded-For`/`X-Forwarded-Proto`。
3. `manage.py` 自动向 `web` 容器注入匹配的 `TRUSTED_PROXIES` 环境变量（由 `LOTUSBOARD_TRUSTED_PROXIES` 展开私有段并覆盖当前网关 IPv4/IPv6，含历史 `2001:db8::/32`），开箱对齐 `lotusboard/config/trustedproxy.php`，确保 `$request->ip()` 还原真实客户端 IP。

## 环境配置与镜像构建

可选配置模板见 [`bluegreen/config.env.example`](../bluegreen/config.env.example)，在宿主机复制为 `bluegreen/config.env`（已加入 `.gitignore`）覆盖域名、网关镜像 digest、资源上限或网络配置，环境变量优先级高于 `config.env`。

构建新 PHP 8.4 Trixie + Caddy 2.11.9 镜像（在 `SakuraNeko/php84/` 执行）：

```sh
# 1) 精简生产运行镜像（无 *-dev 头文件、无 git/composer/unzip）
docker build -t ix-lotusboard:php84-trixie-20261202 .

# 2) 依赖构建镜像（含 composer 2.11.3 / git / unzip，用于生成独立 release 的 vendor）
docker build --target build -t ix-lotusboard:php84-trixie-build-20261202 .
```

## 发布、清理及回退

在服务器运行以下脚本。先用 `status` 确定活动槽位，`prepare` 只能操作非活动槽位。
示例假设活动为 blue；发布到 green：

```sh
cd /root/lotusboard-docker-new/bluegreen
python3 manage.py status
python3 manage.py prepare green release-<唯一版本号> --source /root/lotusboard-build/<版本号> --image ix-lotusboard:php84-trixie-20261202
python3 manage.py promote green
python3 manage.py status
```

`--source` 指向已准备完整源码和 vendor 的独立构建目录。使用 `--target build` 镜像按应用的 `composer.lock` 执行 `composer install --no-dev --no-scripts`，不能在活动 release 上执行 Composer 或替换 vendor。脚本把镜像解析为本地不可变 image ID。

`prepare` 为版本建立独立目录，等待非活动 web 的连接排空（同时检测 `ESTABLISHED` 与 `CLOSE_WAIT`，排除本机回环探活），再启动该槽位 web。
**`state.json` 仅在健康检查、平台要求核验与 `verify.php` 全部通过后才原子提交**；任一步失败均自动回退 compose 并清理失败的 `releases/<release>` 与 `runtime/<release>` 目录，不污染既有备用槽位。

`promote` 再次检查就绪后，依次停止旧 scheduler、等待当前调度及子命令结束、排空旧 worker，验证并重载网关，启动新 worker 和 scheduler，最后从网关做完整检查。
若中途异常，回滚流程对 `stop_background(new)`、`reload_gateway(old)`、`start_background(old)` 与 `compose(state)` 分步独立兜底；仅在全部回滚步骤成功时删除 `handoff.json`，否则保留 `handoff.json` 及错误明细强制人工 `recover`。

回退到仍保留的 blue：

```sh
python3 manage.py promote blue
```

被强制中断的交接会留下 `handoff.json`，恢复最后确认的活动槽位：

```sh
python3 manage.py recover
```

清理不再被 `blue`/`green` 槽位引用的历史 `releases/` 与 `runtime/` 目录（默认保留最近 5 个历史版本）：

```sh
python3 manage.py prune --dry-run
python3 manage.py prune --keep 5
```

预览某槽位的加固网关 Caddyfile：

```sh
python3 manage.py gateway-config blue
```

## 共享数据、缓存与关停

源码及 vendor 按 release 只读挂载；以下数据共享原生产位置：`.env`、storage、后台 `config/v2board.php`、`config/theme/`、`public/theme/` 和订阅 `resources/rules/`。
各角色分别使用 `/runtime/cache` 和 `/runtime/views`，避免编译视图跨版本混用。

- `APP_DISABLE_CONFIG_CACHE=true` 使 Web 请求直接读取共享 PHP 配置；`bluegreen/conf/opcache-blacklist.txt` 排除 `/www/config/v2board.php`、`/www/config/theme/*` 与 **`/runtime/views/*`**（防止共享主题 Blade 模板重编译后命中旧 OPcache）。
- 注意：长驻 `worker` (Horizon) 进程在启动后缓存 `config('v2board.*')` 于 PHP 内存；若在后台修改 SMTP / Telegram 等 worker 依赖配置，建议执行 `docker exec v2board-worker-<active> php /www/artisan horizon:terminate` 令 Horizon 优雅重载。
- `worker` 容器由 Horizon 独占消费 `config/horizon.php` 中定义的全部队列（含 `send_email` / `send_email_mass`），不再额外运行独立的 `queue:work --queue=send_email` 避免重复消费与监控盲区。
- 停机时序对齐：
  - `web`：`caddy` (`priority=20`, `grace_period 75s`, `stopwaitsecs=80`) 先于 `php-fpm` (`priority=10`, `stopsignal=QUIT`, `stopwaitsecs=60`) 停机，最坏串行 140s < Docker `stop_grace_period: 150s`。
  - `worker`：Supervisor 等待 120s，Docker 等待 150s。
  - `scheduler`：`conf/scheduler.sh` 捕获 `SIGTERM`，先停 `cron` 再等待所有 `/www/artisan ` 调度及其子命令排空（最多 120s）；`healthy()` 等待上限放宽至 120s，避免整分边界叠加 `start_period=70s` 误超时。
- 日志轮转：全部容器启用 Docker `json-file` 轮转（默认 `50m × 5`）；PHP-FPM `slowlog` 输出至 `/proc/self/fd/2`，不再向宿主机 `/wwwlogs/php-slow.log` 无界追加；网关开启结构化 JSON stdout 访问日志。

## 验证及证据

```sh
python3 manage.py verify blue --gateway
```

`bluegreen/verify.php` 覆盖：
- PHP `>= 8.4`（无 8.4 上限锁死）与全部必需扩展、数据库、Redis、队列与 **`TrafficFetchJob` 3 参构造契约校验**；
- 密码散列、JWT、加密、Markdown、双栈邮件 MIME（同时兼容 Laravel 8 `Swift_Message` 与 Laravel 9+ Symfony Mailer）、合成 Stripe 回调；
- 动态多协议订阅与节点校验（已移除「全节点必须为 VLESS」硬编码，支持 `vless`/`vmess`/`trojan`/`shadowsocks`/`hysteria2`/`tuic`/`anytls` 等），覆盖 `app`/`clashmeta`/`verge`/`nyanpasu`/`stash`/`sing-box`/`shadowrocket`/`surge`/`loon` 与 `/api/v2/server/config`。

`exercise.py` 会实际切到另一槽位再回退，同时探测内网 `:84` 与公网入口，并校验切换期间慢速下载的完整性。默认要求公网入口**不暴露** `X-Deployment-Slot`（配置 `LOTUSBOARD_DEPLOYMENT_PROBE_TOKEN` 后可通过 `X-Deployment-Probe` 头定向核验）。

## 专项运维迁移指引

### 1. IPv6 文档保留段 `2001:db8::9` → ULA `fd00::/8` 迁移计划

现网 `docker-compose_frontend` 网络历史使用了 RFC 3849 文档保留段 `2001:db8::/64`（网关固定为 `2001:db8::9`）。该网段不属于标准私有地址且不被 Caddy 默认 `private_ranges` 覆盖。**切勿在业务时段直接改写 IP 导致静态网络冲突**，建议在维护窗口按以下步骤平滑迁移：
1. 在 `/root/docker-compose/docker-compose.yaml` 规划唯一本地地址（ULA）子网，例如 `fd00:18:9::/64`，并将网关目标 IPv6 规划为 `fd00:18:9::9`。
2. 维护窗口内暂停相关容器，重建 `docker-compose_frontend` 网络启用新 ULA 子网。
3. 在 `bluegreen/config.env` 更新：
   ```env
   LOTUSBOARD_GATEWAY_IPV6=fd00:18:9::9
   LOTUSBOARD_TRUSTED_PROXIES=private_ranges
   ```
4. 同步从 `bluegreen/conf/web.Caddyfile` 的 `trusted_proxies` 中移除 `2001:db8::/32`，重载网关并更新 Nginx 上游（如引用了 IPv6）。

### 2. PHP-FPM 非 root (`www-data`) 迁移指引

当前为兼容宿主机既有 `root:root` 共享目录，`LOTUSBOARD_FPM_USER` 与 `LOTUSBOARD_FPM_GROUP` 默认保持 `root`。可按以下步骤在维护窗口切至非 root worker（`www-data`，Debian UID/GID `33:33`）：
1. 在宿主机对共享可写目录授权 `33:33`：
   ```sh
   chown -R 33:33 /root/lotusboard-docker-new/lotusboard/storage \
     /root/lotusboard-docker-new/lotusboard/config/theme \
     /root/lotusboard-docker-new/lotusboard/public/theme \
     /root/lotusboard-docker-new/wwwlogs
   chown 33:33 /root/lotusboard-docker-new/lotusboard/config/v2board.php
   ```
2. 在 `bluegreen/config.env` 设置 `LOTUSBOARD_FPM_USER=www-data`、`LOTUSBOARD_FPM_GROUP=www-data`。
3. 通过 `manage.py prepare` 在非活动槽位起新 `web` 并执行 `verify`（验证写入 storage / 主题设置 / 视图编译正常），再 `promote` 平滑切换。

### 3. 网络性能优化项启用与边缘 HTTP/3 (`443/udp`) 指引

1. **静态资产预压缩与分级强缓存**：
   - `manage.py prepare` 会在发布目录 `releases/<release>/public/{assets,theme/*/assets}` 下自动生成 `.gz`（Python 内置 `gzip` 保底）与 `.zst`（宿主机有 `zstd` 时），配合 `bluegreen/conf/web.Caddyfile` 的 `file_server { precompressed zstd gzip }` 与 `?v=*` `immutable` 缓存头消除动态压缩 CPU 开销。
   - 由于 `public/theme` 为跨槽位共享挂载目录，如需对共享主题目录也生成 `.gz`/`.zst`，可在更新主题后执行 `python3 manage.py precompress`（未生成时自动回退至网关 `encode zstd gzip`）。
2. **网关 ↔ 槽位 `h2c` 多路复用滚动升级顺序**：
   - 新版 `web.Caddyfile` 启用 `protocols h1 h2 h2c`，网关默认启用 `LOTUSBOARD_GATEWAY_H2C=true`（`versions h2c 2` + `keepalive_idle_conns_per_host 64`）。
   - 若先升级网关、后升级槽位，请在 `bluegreen/config.env` 中临时设 `LOTUSBOARD_GATEWAY_H2C=false` 保持 HTTP/1.1；待 `blue`/`green` 槽位均加载新版 `web.Caddyfile` 后再切回 `true` 并重载网关。
3. **Redis `igbinary` + `zstd` 与持久连接**：
   - 待全部角色（`web`/`worker`/`scheduler`）均切换至基于新版 `SakuraNeko/php84` 构建的 Trixie 镜像（已编译 `--enable-redis-igbinary --enable-redis-zstd`）后，可在 `bluegreen/config.env` 统一启用：
     ```env
     REDIS_PERSISTENT=true
     REDIS_SERIALIZER=igbinary
     REDIS_COMPRESSION=zstd
     ```
   - `manage.py` 会将上述三个变量同步注入 `web`/`worker`/`scheduler` 全部角色（与 `lotusboard/config/database.php` 键名 1:1 对齐），避免跨角色反序列化不一致。
4. **公网边缘 HTTP/3 (QUIC `443/udp`) 与上游 Keepalive**：
   - 若未来由 `v2board-new` 独立 Caddy `2.11.9` 网关直接承接公网 HTTPS，需同时放行宿主机与防火墙的 **`443:443/tcp` 与 `443:443/udp`**（QUIC 必需 UDP 443），即可自动启用 HTTP/3 与 TLS 1.3 后量子密钥交换（`X25519MLKEM768`）。
   - 若继续保留前置 Nginx Proxy Manager 终结 TLS，请确保：(a) NPM 站点开启 HTTP/2 + HTTP/3 (`443/udp` + `Alt-Svc`)；(b) 指向 `v2board-new:84` 的 `location` 配置 `proxy_http_version 1.1; proxy_set_header Connection "";` 以复用长连接而非每次请求走 HTTP/1.0 建连。

## 遗留单容器与 PHP 7.4 回退

根目录原冲突的 `docker-compose.yaml`/`docker-compose.yml` 与旧配置已归档至 `legacy/`，`update.sh` 已禁用以防误操作。初次接管前的 Compose 和 inspect 保存在 `bluegreen/backups/<时间>/`；普通应用回退一律使用 `manage.py promote <previous-slot>`。

## 参考

- [Caddy 平滑配置重载](https://caddyserver.com/docs/getting-started#reloading-config)
- [Caddy Trusted Proxies](https://caddyserver.com/docs/caddyfile/options#trusted-proxies)
- [Nginx 配置重载](https://nginx.org/en/docs/control.html)
- [Laravel Horizon 优雅部署](https://laravel.com/docs/8.x/horizon#deploying-horizon)
