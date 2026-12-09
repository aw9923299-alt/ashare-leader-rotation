# Phase 8 云端部署

驾驶舱默认监听宿主机回环地址，盘后入账任务由独立 worker 执行。签发原库保留在 `reports/`，运行账本放在独立目录。Phase 16 云端部署从同一签发工作区准备代码及资料。除下述历史签发归档外，构建镜像前请备齐 `data/pit_phase9b/compiled`、`data/pit_etf/compiled` 和 `data/pit_phase14/compiled` 的签发快照，供钱包诊断读取。启用三柱同步前还需保留 Phase 9B 清单签发的 `513100.SH` 冻结日供应商复权回执及对应原包，镜像构建上下文只放行这两份原始证据。

## 恢复签发数据和运行账本

在签发工作区使用 Python 3.11 导出。迁移累积账本前暂停采集和入账，避免数据库快照与日包、票单处于不同日期。若本机已将运行账本迁到独立目录，导出前将 `PHASE7A_DIR` 指向该目录。

```bash
python3.11 scripts/bundle_deploy_data.py --export /tmp/ashare-signed-data.tar.gz
python3.11 scripts/bundle_deploy_data.py --export /tmp/ashare-with-runtime.tar.gz --include-runtime
sha256sum /tmp/ashare-with-runtime.tar.gz
```

基础包包含 Phase 7C 清单中未入 Git 的 222 个文件，包括股票 PIT、Phase 5A 日包及回执、Phase 6A 探针回执和两份校验日志。运行包额外携带 SQLite 快照、日包、因子阶段文件、原始回执、采集状态和现有票单。运行副本导入到 `deploy-runtime/shadow`。

通过可信渠道传输归档和外部 SHA-256，并在目的端比较。部署源码必须带齐 `reports/phase7c_hardening/phase7c_manifest.json` 以及同目录的 V5 置换 CSV 与裁决 JSON。若 Git 还未收录这些 Phase 7C 文件，从同一签发工作区随源码传入。M200 分层归档位于 `reports/phase7c_m200_stratified/`。

```bash
sha256sum /tmp/ashare-with-runtime.tar.gz
umask 022
python3.11 scripts/bundle_deploy_data.py --import /tmp/ashare-with-runtime.tar.gz --target .
python3.11 scripts/bundle_deploy_data.py --verify --target .
```

导入会先校验整个归档并对照目的端的 Phase 7C 签发清单。现有相同字节可以重复导入。若运行目录已有不同的账本，先停止 worker，再选择一个新的目标目录完成迁移。保留原账本作为恢复点。

## 容器与 HTTPS

在新部署中从 `.env.example` 创建本机 `.env` 并设为仅部署用户可读。将 `PHASE7A_ALLOWED_HOSTS` 设为实际域名或 IP，并保留 `127.0.0.1` 供探活。需要应用层认证时同时设置 `PHASE7A_BASIC_AUTH_USER` 和 `PHASE7A_BASIC_AUTH_PASS`。在公网接入时使用 HTTPS，并保持默认 API 只读。Compose 只给 worker 注入行情和通知通道环境变量。

```bash
sudo chown -R 10001:10001 deploy-runtime/shadow
docker compose config --quiet
docker compose build cockpit
docker compose run --rm --no-deps worker Healthcheck
docker compose up -d cockpit
curl --fail http://127.0.0.1:8000/api/v1/health
```

证书在 Caddy 或 Nginx 层终结。采用 [Caddy 模板](Caddyfile.example) 时，替换域名并按部署环境加载。Nginx 对应配置应主动覆盖 `Host`、`X-Forwarded-Host` 和 `X-Forwarded-Proto`，并指向宿主机 `127.0.0.1:8000`。确实只有受信反代能访问后端时，可设 `PHASE7A_TRUST_PROXY_HEADERS=1`，让运维接口按外部 HTTPS 源核验请求。若需 Uvicorn 记录真实客户端 IP，另设置 `PHASE7A_UVICORN_FORWARDED_ALLOW_IPS` 为后端看到的实际代理 IP。Tailscale 接入可以使用其 HTTPS Serve 并保留同样的回环端口绑定。

在外部运行目录可显式设置 `PHASE7A_SQLITE_WAL=1`。容器共享同一份本机文件系统上的运行目录，SQLite 读连接使用 `mode=ro`，进程仍需要访问 WAL 及共享内存文件。保留已签发的仓库内 SQLite 原库。更换运行账本前停止 cockpit、worker 和 paper-sync。

## 日常运维

```bash
docker compose run --rm --no-deps worker Status
docker compose run --rm --no-deps worker VerifyOffline
docker compose run --rm --no-deps worker SyncSidecar
docker compose run --rm --no-deps worker DailyAll --date YYYY-MM-DD
docker compose --profile ops up -d shadow-scheduler
docker compose logs --tail 100 shadow-scheduler
```

常驻 `shadow-scheduler` 由 Python 应用按上海时间在工作日 19:00 调度。数据未齐或运行失败时，20:30 和 22:00 自动重试。每次从影子账本最后入账日开始，按已核验的交易日历复用完整日包、补采缺口并逐日离线入账。运行回执记录在共享运行目录下的 `ops/shadow_scheduler_status.json`，进程重启后根据回执与账本续跑。无日期参数的 `DailyAll` 可手动追平至已收盘日。带 `--date` 的 `DailyAll` 用于指定日期的运维，`Collect` 只采集，`Ingest` 从现有日包入账。退出码 `10` 表示上游未发布。

入账成功后尝试补齐三柱 60/40 侧车，最近核验日及告警见 `observer_v15/sidecar_sync_status.json` 与运维页。日更末尾写入模拟仓同步请求并退出，由独立的 `paper-sync` 服务补算盯市和已授权自动调仓。侧车与模拟仓同步各自记录结果，主任务退出码由入账决定。通知脚本用最终业务退出码判断告警，通知送达错误写入标准错误。

### Phase 26 模拟持仓

1. 更新 cockpit 和 worker 到包含 Phase 26 的镜像。保持共享 `SHADOW_RUNTIME_DIR` 指向已有入账会话和侧车的运行目录，容器用户需要能在其中创建 `paper/` 并写入 SQLite WAL。启动 cockpit 时 Compose 同时启动禁网的 `paper-sync`。只运行定时入账的主机可用 `docker compose up -d paper-sync` 单独启动。
2. 从现有侧车离线刷新 V3，核对输出的 `market_http_requests=0` 和 `xasset_quotes_status`。该命令写入部署运行目录里的观察库。随后在禁网的 `paper-sync` 容器里初始化默认对比库，每仓默认 45 万元，按可用模型的共同历史起点回溯。

   ```bash
   docker compose run --rm --no-deps --entrypoint python paper-sync -B -X utf8 scripts/run_phase15_observer.py
   docker compose run --rm --no-deps paper-sync --bootstrap-default --capital 450000 --start-mode backfill
   ```

3. 用工作台现有认证访问 `/api/v1/paper/models`，确认 V3 与 E4M 为可用，并核对信号日。创建模拟仓要求受认证的可写工作台，公网只读实例可直接查阅已有仓；在授权的可写实例中打开 `/paper` 创建仓位。
4. 打开 `/paper`，页面默认选中已初始化的活跃默认仓，按模型库顺序比较。CLI 回执列出创建、已存在与跳过明细。行情补齐后重复运行初始化即可补仓，既有活跃默认仓保留原配置。也可在可写工作台点击「一键初始化 6 模型默认对比库」。

日更打印的 `queued` 表示共享运行目录已收到请求。一批连续请求可以合并，消费进程会补齐缺失交易日；重新启动后会续跑尚未确认完成的请求。通过 `docker compose logs paper-sync` 或运行目录的 `paper/sync_status.json` 查看对应 `request_id` 的完成状态，成功回执包含 `market_http_requests=0` 和写入笔数。

模拟仓微调死区默认关闭。45 万元模拟仓可先用 `ASHARE_PAPER_MIN_REBALANCE_TRADE_RMB=5000` 或 `ASHARE_PAPER_MIN_REBALANCE_DRIFT_PCT=1.5` 做离线对照。两项同时启用时，已有标的仍在目标中，且预估差额金额或开盘前权重偏离低于任一启用阈值，即跳过该笔微调。等于阈值可成交。建仓、清仓、切债信号切换及手动覆写价保留原撮合规则。若跳过卖单会减少原本可成交的建仓数量，该次调仓按原计划执行。跳过明细记录为 `paper_rebalance_deadband_skip` 的 INFO 日志。Compose 的 cockpit 和 paper-sync 使用同一组环境变量。

可运行 `python scripts/compare_paper_rebalance_deadband.py --shadow-dir <本地运行目录> --start 2026-12-01 --end 2026-12-08` 输出六模型对照 JSON。若侧车缺少 V3 且本地已保存完整签发行情，加 `--refresh-observer` 在临时副本中重建。

升级已有模拟仓时，先使用下方命令热备，再让 cockpit 和 paper-sync 使用同一版本镜像与运行目录。旧库首次写入会在单个 SQLite 事务内建公司行为表、补调仓状态、自动调仓生效日和暂估标记，并重建成交原因约束以接收退市清算。旧调仓记录按已完成迁移，旧净值保留，暂估修复从新记账的暂估标记起生效。写入等待时间由 `PHASE7A_SQLITE_TIMEOUT_MS` 配置，默认 30,000 毫秒。

损坏的同步请求会记录失败状态和错误摘要。连续失败使用 30 秒起、最高 300 秒的指数退避。修复请求后可由日更重新入队。带 `--include-runtime` 的部署包会对已有模拟库生成独立的 SQLite 一致性快照，部署包与热备应使用受限目录及传输渠道。

Phase 19 在主任务成功后依次运行 `SyncHardData` 与 `SyncCsi800Observer`，同步失败会留下告警并保留主任务的退出码。两步也可单独执行。

```bash
docker compose run --rm --no-deps worker SyncHardData
docker compose run --rm --no-deps worker SyncCsi800Observer
```

硬数据可用 `python -m scripts.sync_phase19_hard_data --backfill-days 60` 回补。若另有签发的编译档，可先设置实际运行目录 `PHASE7A_DIR`，再运行 `python -m scripts.sync_phase19_csi800_observer --seed-from-compiled <目录>`。播种只读取校验通过的档案，写入独立库的 65 个交易日底稿。常规首次同步会补齐这段热身数据，然后从最新已入账交易日开始前瞻观察，月度信号在下一月首个开盘尝试成交。

观察器仅使用虚拟资金。未获签发涨跌停价的截面采用保守成交边界，主板参考价带为 ±5%，创业板为 ±20%。持仓发生无法从本地凭证核验的权益变化时，净值保留在最近可核验的交易日并返回 `awaiting_evidence`。

盘中护栏默认关闭。需要在已配置访问认证的可写容器中启用时，设置 `PHASE7A_API_READ_ONLY=0`、`PHASE12_DOCKER_INTERACTIVE=1` 与 `PHASE12_LIVE_QUOTES=1`。护栏读取现有一档报价源与东方财富 5 分钟成交额和成交量，结果只缓存于内存。

配置 `SHADOW_NOTIFY_WEBHOOK_URL` 可使用飞书、企业微信群机器人或通用 JSON Webhook。SMTP 需要主机、发件人和收件人，465 使用 TLS，其他端口使用 STARTTLS。填写 `SHADOW_NOTIFY_DRY_RUN=1` 可只打印决策，或用以下命令独立预览。预览命令只读运行状态和票单。

```bash
python3.11 scripts/notify_shadow_event.py --status-dir deploy-runtime/shadow \
  --exit-code 0 --action DailyAll --date YYYY-MM-DD --dry-run
```

从旧 systemd 方案迁移时，确认 `shadow-scheduler` 日志出现 `scheduler_ready`，再停用 `ashare-shadow-retry.timer` 和 `ashare-shadow-final.timer`，避免双重触发。查看调度容器日志里的 `updated_sessions` 与当日回执，确认最新会话已入账。

不用容器时，导入运行包后，从环境或进程管理器设置部署变量及仓库外的 `PHASE7A_DIR`。使用已有依赖运行 `bash deploy/run_daily_shadow.sh BuildFrontend`，再用 `bash deploy/run_daily_shadow.sh ServeApi` 启动。为日更模拟仓同步，通过进程管理器独立运行 `./.venv/bin/python -B -X utf8 -m scripts.sync_paper_portfolios --worker`，并使用同一个 `PHASE7A_DIR`。其余运维命令同名。独立安装 Python 依赖使用 `deploy/requirements-cloud.txt`。

## 阿里云 2C4G + Tailscale 异地组网 + 微信调仓推送配置指南

### 从手机或异地电脑访问

在阿里云主机安装 Tailscale，执行 `sudo tailscale up` 加入 tailnet，再用 `tailscale ip -4` 查询虚拟地址。手机与电脑登录同一 tailnet。阿里云安全组无需公网放行 TCP 8000。使用 tailnet 访问规则把驾驶舱端口限定给自己的账户或设备。 [Linux 安装](https://tailscale.com/docs/install/linux) · [MagicDNS](https://tailscale.com/docs/features/magicdns)

在部署目录的 `.env` 中，把示例 IP 和 MagicDNS 名替换成实际值。启用钱包录入时设 `PHASE7A_API_READ_ONLY=0`，并同时配置应用账号密码或限制访问设备。

```dotenv
SHADOW_COCKPIT_BIND_IP=100.70.80.90
PHASE7A_ALLOWED_HOSTS=localhost,127.0.0.1,[::1],100.70.80.90,ashare-cockpit,ashare-cockpit.example-tailnet.ts.net
```

运行 `docker compose up -d cockpit`，从同一 tailnet 打开 `http://100.70.80.90:8000/wallet`。也可以保留 `SHADOW_COCKPIT_BIND_IP=127.0.0.1`，启用 MagicDNS 与 HTTPS 证书后，用 `sudo tailscale serve --bg http://127.0.0.1:8000` 在 tailnet 内提供 HTTPS。已有 Caddy 时可按上文配置回环反代，并将 Caddy 监听地址和访问范围限制在 tailnet 内。 [Tailscale Serve](https://tailscale.com/docs/reference/tailscale-cli/serve) · [Caddy 模板](Caddyfile.example)

### 在手机上验证微信消息

在权限为 `0600` 的 `.env` 中填写一组配置。企业微信应用需设置成员可见范围，并在手机微信中配置企业微信插件接收应用消息。Server酱 Turbo 与 PushPlus 按服务商页面扫码绑定微信。

```dotenv
# 企业微信自建应用
SHADOW_WECOM_CORP_ID=
SHADOW_WECOM_CORP_SECRET=
SHADOW_WECOM_AGENT_ID=
SHADOW_WECOM_TO_USER=

# Server酱 Turbo
SHADOW_SERVERCHAN_SENDKEY=

# PushPlus
SHADOW_PUSHPLUS_TOKEN=
SHADOW_PUSHPLUS_TOPIC=
```

`SHADOW_WECOM_TO_USER` 留空时向应用可见范围内的 `@all` 发送。PushPlus 单人发送时留空 `SHADOW_PUSHPLUS_TOPIC`。使用企业微信群机器人时，将其 URL 填入 `SHADOW_NOTIFY_WEBHOOK_URL`。

先预览消息，再由操作者明确执行发送命令并核对手机收件。两条命令都只读取已有状态和票单。

```bash
day=$(TZ=Asia/Shanghai date +%F)
docker compose run --rm --no-deps --entrypoint python worker -B -X utf8 \
  scripts/notify_shadow_event.py --status-dir /data/shadow --exit-code 0 --action DailyAll \
  --date "$day" --always --dry-run
docker compose run --rm --no-deps --entrypoint python worker -B -X utf8 \
  scripts/notify_shadow_event.py --status-dir /data/shadow --exit-code 0 --action DailyAll \
  --date "$day" --always
```

### 每日 SQLite 热备

在宿主机使用项目的 Python 3.11 虚拟环境，以有权读取运行库和 SQLite WAL 的用户执行。下面的定时脚本可保存为 `/opt/ashare/backup-phase26.sh`。按实际位置修改路径，并由发布流程提供 `ASHARE_RELEASE` 标签。影子库和模拟仓库必需，已启用钱包或三柱观察器的部署分别加 `--require-wallet`、`--require-observer`。

```bash
#!/usr/bin/env bash
set -euo pipefail
umask 077
cd /opt/ashare
./.venv/bin/python -B -X utf8 scripts/backup_phase26.py create \
  --root /opt/ashare/deploy-runtime/shadow --dest /var/backups/ashare \
  --release "${ASHARE_RELEASE:-$(git rev-parse HEAD)}" --timeout 30
```

在使用 UTC 的主机 crontab 中加入以下命令，每天北京时间 01:20 执行。确认此时日更和模拟仓队列已完成，并避开手工写入窗口。各库独立取得 SQLite 一致性快照。需要同一业务时点的演练或迁移时，先暂停并确认所有写入者已退出。

```cron
20 17 * * * /bin/bash /opt/ashare/backup-phase26.sh
```

通过独立可信渠道异机保存 `create` 输出的 `manifest_sha256` 和批次 ID。将批次复制到备份机后，可在没有源运行目录的情况下验包。

```bash
./.venv/bin/python -B -X utf8 scripts/backup_phase26.py verify /path/to/batch \
  --manifest-sha256 "$TRUSTED_MANIFEST_SHA256"
```

队列损坏或采样期间发生代次切换时，常规备份退出 `1`，未发布批次。先检查队列状态并在写入平稳后重试。必须立即抢救数据库时，显式追加 `--db-only`，批次清单会标明两份队列文件未观察。恢复时只复制批次内 `data/` 的数据库，并按手册重新入队。 [Phase 26 恢复手册](../docs/phase26_recovery_runbook.md)
