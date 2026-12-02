# Archived Legacy All-in-One Configurations (DEPRECATED)

These historical PHP 7.4 / Alpine 3.15 / MySQL 5.7 all-in-one templates are kept
strictly for historical reference and **must not be deployed**:

- `ghcr.io/lotusnetwork/sakuraneko` is an unpinned PHP 7.4 / Alpine 3.15 (EOL)
  image that is incompatible with `lotusboard`'s `"php": "^8.4"` requirement.
- `mysql:5.7.29` reached EOL in October 2023.
- The legacy `supervisord.conf` had unbounded log growth (`*_maxbytes=0`) and
  duplicated `send_email` consumption alongside Horizon.
- The legacy `caddy.conf` lacked `trusted_proxies` and included a redundant
  top-level `try_files` directive alongside `php_fastcgi`.

For active production deployment, use [`bluegreen/`](../bluegreen/) and follow
[`docs/smooth-deployment.md`](../docs/smooth-deployment.md).
