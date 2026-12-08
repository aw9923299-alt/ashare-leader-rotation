# Phase 26 模拟持仓备份与恢复

## 日更与入账证据

| 入口 | 核对依据 | 仍需检查 |
| --- | --- | --- |
| `DailyAll` | 主账本回执、影子库 `sessions` 最新会话，以及日更输出的 `queued` 和 `request_id` | `queued` 表示已发布同步请求。侧车和模拟仓分别确认，队列可以合并连续请求。 |
| `paper-sync --worker` | `paper/sync_status.json` 中与本次请求匹配的 `request_id`、`state=succeeded` 和 `market_http_requests=0` | 查看 `skipped`、`fills_written`、`nav_days_written` 与各仓游标。`running` 或 `failed` 需结合账本判断提交边界。 |
| `paper-sync --bootstrap-default` | stdout 与 `paper/bootstrap_receipts/` 中本次运行的 `run_id`、两个阶段、逐模型 `items` 和 `exit_code` | 默认仓创建先提交，随后 `sync(default_suite_only=True)` 另起事务。第二步失败时，第一步已创建的仓位可能仍在。按模型核对 `created`、`existing`、`skipped_unavailable` 和同步跳过原因。 |

默认仓 CLI 每次可写运行都生成一份 UTC 时间命名的独立回执。回执处于 `running` 且 `exit_code` 为空时，先查对应数据库事务和仓位。异常终止可能发生在提交和写入下一阶段回执之间。重跑初始化会保留已有活跃默认仓的配置。历史运行没有补写回执。

## 每日热备和应急抢救

从仓库根目录使用项目的 Python 3.11 虚拟环境。Linux 和 macOS 使用 `./.venv/bin/python -B -X utf8`，Windows PowerShell 使用 `.\.venv\Scripts\python.exe -B -X utf8`。`--root` 也可从 `PHASE7A_DIR` 获取，必须指向共享的运行目录。Compose 宿主机使用 `SHADOW_RUNTIME_DIR` 对应的实际路径。

```bash
./.venv/bin/python -B -X utf8 scripts/backup_phase26.py create \
  --root /srv/ashare/runtime --dest /var/backups/ashare \
  --release "$ASHARE_RELEASE" --timeout 30 --require-wallet --require-observer
```

在日更和队列处理完成后运行定时备份。每个库通过 SQLite 在线备份取得已提交快照。库文件身份、存在状态和常规模式的队列证据均在采样前后比对。需要同一业务时点时，先暂停所有写入者并等待其退出。SQLite 事务一致性的边界是单个数据库。

影子库与模拟仓库必需。对尚未启用钱包或观察器的实例，去掉对应的 `--require-*` 开关。存在的可选库依然入包。常规模式在 `evidence/paper/` 原样保存存在的请求和状态文件。队列损坏或采样前后不一致时，记录失败输出，在队列平稳后重试。需要立即抢救数据库时，在 `create` 命令追加 `--db-only`，清单会记录 `capture_mode=databases_only` 和两个未观察的证据槽位。

备份包含个人账本数据，保存在受限目录中。通过独立可信渠道异机保存批次 ID 与 `create` 输出的 `manifest_sha256`，并另行传送备份目录。目标机可以在源运行目录缺席时验包。

```bash
./.venv/bin/python -B -X utf8 scripts/backup_phase26.py verify "$BATCH" \
  --manifest-sha256 "$TRUSTED_MANIFEST_SHA256"
```

`create` 和 `verify` 退出 `0` 表示操作成功，`1` 表示采样、文件完整性或数据库校验失败，`2` 表示参数错误。省略外部哈希时，`verify` 仍会核对文件、SQLite 和包内清单的一致性。

## 隔离恢复演练

1. 在隔离环境校验备份。选择新的空目录，将 `data/` 相对路径原样恢复为运行目录。保留原批次只读副本。`evidence/paper/` 留在独立证据目录。将原目标中的 `sync_request.json`、`sync_status.json` 和 `sync_worker.lock` 随原目录封存。旧库与新成功回执复用同一 `request_id` 时，worker 会直接跳过该请求。

   ```bash
   RESTORE=$(mktemp -d)
   cp -a "$BATCH/data/." "$RESTORE/"
   ./.venv/bin/python -B -X utf8 scripts/diagnose_paper.py --root "$RESTORE" --digest
   ```

2. 检查 `file`、`schema`、`mismatch_counts`、各仓的已同步日、缺日、待同步会话和暂估净值，再核对观察库各路线实际最新日。覆盖统计以影子库已入账的 `sessions` 为准。游标以内缺日要查清原因，游标之后的待同步会话可交给续跑。记录 `digest.sha256` 与逐表哈希。源端若在同一业务时点保存过指纹，可直接比较。旧五表库应报告 `five_table`，缺少的新字段显示 `null`。首次应用写入会按部署版本迁移旧库，届时表和指纹会变化。诊断退出 `1` 表示读取失败或账实检查有差异，队列缺失、坏 JSON 和代次不符在 `queue` 中单列，仍需人工判断。
3. 为隔离实例备齐与恢复目标相符的本地签发资料、已核验日包、侧车报价等输入。四库备份只携带数据库及可选队列证据。先把后续需要追赶的影子会话和侧车证据离线补齐，再从影子库确认截至目标日的会话存在。确保运行目录、`PHASE7A_DB` 等覆盖项和所有挂载均指向隔离副本，停用采集与定时日更。选用确认能读取该 Schema 的同一版本工具和应用。
4. 在恢复目录用 `--enqueue` 生成新 `request_id`，再启动禁网 `paper-sync` 消费。可以用下面的宿主机临时环境设置演练，也可以使用已配置 `network_mode: none` 的独立 Compose `paper-sync`，将 `SHADOW_RUNTIME_DIR` 显式设为演练目录。`--enqueue` 的日期用于标记本次请求，worker 按库中已有会话向前同步。

   ```bash
   export PHASE7A_DIR="$RESTORE"
   export PHASE7A_DB="$RESTORE/shadow_v7a.sqlite3"
   unset PHASE7A_API_READ_ONLY API_READ_ONLY
   ./.venv/bin/python -B -X utf8 -m scripts.sync_paper_portfolios --enqueue "$RECOVERY_DAY"
   ./.venv/bin/python -B -X utf8 -m scripts.sync_paper_portfolios --worker
   ```

5. 核对该代次状态为 `succeeded`、`market_http_requests=0`，检查 `skipped` 并重新运行 `diagnose_paper.py --digest`。在输入和账本版本稳定时，用另一新代次验证 `fills_written=0` 和重跑前后的指纹相同。结束演练时停止 worker 并保留演练前后诊断输出和对应回执。

## 受控切换和回退

正式切换须先停止 `cockpit`、`paper-sync`、`shadow-scheduler`、手工 worker 和任何读写该运行目录的进程，确认手工录入也已停用。记录镜像版本、目录、可信清单哈希与当前账本指纹。保留整个旧运行目录及单独封存的队列证据，准备另一目录的已验恢复副本。切换所有服务的运行目录和镜像后，再按演练顺序发新代次。恢复期间保持日更调度暂停，直到提交边界和缺失会话核对完成。

发现验包失败、账实差异、必要行情证据缺失或恢复后重复成交时，暂停切换。若新目录已接管，先停同一组进程并完整封存新目录，再将配置指回保留的旧目录和兼容镜像。涉及五表到六表迁移时，以升级前副本作为旧版本回退点。旧目录若也需要重新消费，先隔离其控制文件，再从已核实的会话发新 `request_id`。切换期间若新目录已有钱包或模拟仓写入，先核对两边变更再恢复服务，避免丢失人工录入或重做成交。
