# PR43 Ridge 纸面前瞻 v1.0

## 运行和留痕

从仓库根目录使用 Python 3.11。正式运行目录位于 reports/phase25_turnover_forward/<run_id>/。init-formal 固定 Git HEAD、协议参数、代码、冻结引擎、历史保护哈希和日程。RFC 3161 签发原始 lock.json 字节。离线验签通过后，activation.json 记录 formal=true、真实 UTC 签发时间、锁文件及回执指纹。每次正式运行重验回执。lock.json 保持只读，原始候签字节用于日后验签。

正式配置 JSON 指定 bank_industry、sources（calendar、quotes、features、members、industry、benchmark、labels、actions）、warmup_sha256、packet_public_key_pem、tsa_ca_sha256。暖启动哈希使用账本 canonical JSON（含结尾换行）。packet_public_key_pem 是从独立渠道核验的日包签名 Ed25519 公钥。tsa_ca_sha256 固定独立核验过的 RFC 3161 根证书 PEM 原始字节。证书链是外部运营信任输入。缺少这些输入时可生成只读 DRAFT 候签锁，待取得完整输入后使用新 run_id 生成可签发锁。早期 Ed25519 注册回执仍可核验留档，正式跟踪需要 RFC 3161 激活。

prepare 接收准备月末起的会话包，可以分包追加至下一月末收盘。第一个正式包携带 previous_month_end 的签名回执，payload 为 type=pr43_month_end、source、day、cutoff，用于证明准备日是注册后的首个合格月末。末日不能错过便顺延到更有利的行情。先记录行业资格和确定性三元组，再运行共同 L3。分叉记录保存各母账本的完整快照与每个分支的原始哈希。每日新增的已签发输入及执行明细进入哈希串联的 commit 文件。一个包只发布一个原子提交。相同会话区间和摘要重试可核对原提交。崩溃后从最后完整提交恢复，临时文件不入链。

## 前瞻输入包

所有日期用 ISO 格式，时间明确带时区，正价使用整数分。正式包设置 synthetic=false，days 为按同一交易所序号连续排列的日记录。准备期支持分段，正式 append 一次封存一个完整持有月。

| 输入 | 必需内容 |
| --- | --- |
| 交易日历 | day、index、next_day、open_at、cutoff、next_open_at、month_end、calendar_source。休市跨日用明确的下一交易会话承接。 |
| 日来源回执 | 每天的 source_receipt 使用已锁定 packet_public_key_pem 验签，payload 为 type=pr43_session、sha256、issued_at。摘要覆盖该日除回执外的整个对象，签发在 cutoff 后、下一开盘前。 |
| 行情及可执行性 | quotes 按带交易所后缀的股票代码映射到 open_cents、high_cents、low_cents、close_cents、volume_shares、trading_status（OPEN 或 SUSPENDED）、upper_cents、lower_cents、adv_cents、opened、member、source、evidence、open_available_at、close_available_at。显式停牌仍提供合格参考价和估值。前五会话量能上限以分记录，股票按整手规则撮合。 |
| 权益及终止事件 | actions 显式列空表或包含 code、cash_per_share、bonus、record_date、ex_date、pay_date/pay_index、share_date/share_index、announced_at，及来源、证据、可得时间。transfer_records、transfer_credits 使用原 L3 通知标识与分配字段。terminal 需要 code、last_day、last_index、last_close_cents 和完整证据。 |
| PIT 行业与成员 | industry、membership 行记录 code、source、version、snapshot_kind=PIT_VERSIONED、effective_at、available_at、as_of，可带 effective_until。行业字段为 industry，资格为 member。主组的初仓分类跟随原母账身份，受限行业组用当前已生效的分类。 |
| 月末特征 | signal 包含 features、source、evidence、available_at、industry_snapshot_sha256。按代码提供签发 11 列特征和 ValueDiv_v2 资格分。上游按当前可见行业版本生成一次全市场原特征；程序复用原矩阵处理、20D 已结算截面、Ridge 与旧标准分校准。没有合法模型输出时提交具备证据的空截面。 |
| 成熟标签 | labels 行包括 signal、signal_day、settled_session、settled_day、code、available_session、settled、value、source、evidence、published_at，可带 reason 和 first_seen_session。只收已实际签发的历史决策行。结算序号须等于 signal+21，并严格早于包内接收会话。window_end_mark、迟发及提前回填均拒绝。 |
| 基准收盘 | benchmark 提供 510300.SH 的连续复权 close、index、available_at、source、evidence。连续窗口少于 60 日或有缺口时记 UNKNOWN。 |
| 锁定暖启动 | 第一包含 warmup，其中 designs 用信号序号对应 codes、原设计 x、原已签发 z、issued_at、issue_evidence。可同时提供当时的 industry、membership、benchmark、labels 基础。暖启动规范 JSON SHA-256 必须与注册配置一致。 |

finalize 正式路径只接纳 60 个完整区间。读取完整提交链并输出日差、月分子、共享时间块重抽摘要、六档裁决和报告。最终结果由独占研究结算文件保护，崩溃恢复可补齐两个导出的报告。F 仅出现于提案证据中。四个年度重启队列作为独立敏感性输出，均不进入主声明。

## 合成冒烟

以下 PowerShell 命令运行 60 个合成持有区间。--synthetic 只允许外部临时目录，--test-months 显式启用测试裁决。所有 60 期数据由代码生成。

~~~powershell
$pr43Smoke = Join-Path $env:TEMP ('pr43-smoke-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $pr43Smoke | Out-Null
$pr43Args = @('-B','-X','utf8','scripts/run_phase25_turnover_forward.py','--run-id','smoke','--synthetic','--test-root',$pr43Smoke)
.\.venv\Scripts\python.exe @pr43Args lock
.\.venv\Scripts\python.exe @pr43Args prepare --fixture-months 60
.\.venv\Scripts\python.exe @pr43Args append --fixture-months 60
.\.venv\Scripts\python.exe @pr43Args finalize --test-months 60
~~~


## 正式日程与宿主机签发

默认准备期从 2026-12-31 至 2027-01-29 收盘。2027-01-29 收盘深克隆并分叉，首个完整持有月于 2027-02-26 收盘。日程为事前约定，须由届时的签名交易日历证明。交易所日期或先决资格不符时拒绝准备或跟踪，不自动换日。

先将本次代码纳入拟打标签的 Git 提交。准备 `PR43_CONFIG`、`PR43_TSA_CA_PEM` 和 `PR43_TSA_SIGNER_PEM`。前者包含上节的正式运营配置，后两者为从运营信任渠道取得的根证书和 TSA 证书。独立核对根证书指纹并将其登记进 `PR43_CONFIG`。以下 PowerShell 仅在获准向 TSA 发送查询的宿主机上运行。请求只包含锁摘要和随机 nonce。

~~~powershell
$Python = '.\.venv\Scripts\python.exe'
$Run = 'pr43-forward-live-v1'
$Ops = 'scripts/seal_pr43_forward_lock.py'
$Root = "reports/phase25_turnover_forward/$Run"

& $Python -B -X utf8 $Ops --run-id $Run init-formal --config $env:PR43_CONFIG --warmup-date 2026-12-31 --fork-date 2027-01-29 --first-month-end 2027-02-26
if ($LASTEXITCODE -ne 0) { throw '候签锁生成失败' }
& $Python -B -X utf8 $Ops --run-id $Run stamp-tsa --tsa-url https://freetsa.org/tsr --ca-cert $env:PR43_TSA_CA_PEM --tsa-cert $env:PR43_TSA_SIGNER_PEM
if ($LASTEXITCODE -ne 0) { throw '未取得真实 TSA 回执' }
& $Python -B -X utf8 $Ops --run-id $Run verify-and-activate
if ($LASTEXITCODE -ne 0) { throw '离线验签失败，保持 DRAFT' }

$Lock = Get-Content "$Root/lock.json" -Raw | ConvertFrom-Json
$Proof = Get-Content "$Root/activation.json" -Raw | ConvertFrom-Json
if (-not $Proof.formal) { throw '未激活正式锁' }
git tag -a pr43-forward-lock-v1 $Lock.config.launch.git_head -m "PR43 lock SHA-256 $($Proof.lock_sha256) | TSA SHA-256 $($Proof.receipt_sha256) | UTC $($Proof.issued_at_utc)"
if ($LASTEXITCODE -ne 0) { throw '本地 Git 标签失败' }
~~~

需要时可另行使用 `ots stamp "$Root/lock.json"` 增加 OpenTimestamps 存证。正式门禁使用 RFC 3161。本地操作没有区块链节点依赖。

## 每月断网封包、追加与增量归档

上游交付完整持有月的签名日记录 JSON。上游完成 PIT 截断和日签名后，打包器拆为 `sessions.json`、`membership.json`、`industry.json` 和 `settled_20d_labels.json`，完整保留重组后的签名内容。月末必须附有效 PIT 成分和行业快照。空权益事件明确写 `actions: []`。送转有实际流通日期与会话序号。待支付或待解锁事项进入现有 L3 分叉快照，后续月包对同一日期和会话序号重验。包目录 `packs/YYYY-MM` 一次发布，清单固定全部文件、前序提交、前序总状态、两份引擎和已签发锁。

真实准备包就绪后使用 `prepare`，然后按下面的命令逐月运行。`PR43_MONTH_EXPORT` 指向上游封月导出文件。

~~~powershell
$Runner = 'scripts/run_phase25_turnover_forward.py'
$Packer = 'scripts/build_pr43_monthly_pack.py'
& $Python -B -X utf8 $Runner --run-id $Run prepare --input $env:PR43_PREPARE_PACKET
$Build = & $Python -B -X utf8 $Packer --run-id $Run build --input $env:PR43_MONTH_EXPORT | ConvertFrom-Json
if ($LASTEXITCODE -ne 0) { throw '封包失败' }
$Pack = $Build.pack
$PackSha = $Build.manifest_sha256
& $Python -B -X utf8 $Runner --run-id $Run append --pack $Pack --pack-manifest-sha256 $PackSha
if ($LASTEXITCODE -ne 0) { throw 'append 或回放复核失败' }
$Month = & $Python -B -X utf8 $Packer --run-id $Run verify-pack $Pack --manifest-sha256 $PackSha --after-append | ConvertFrom-Json
if ($LASTEXITCODE -ne 0) { throw '提交链复验失败' }
~~~

将清单哈希与备份证据保存在受控的外部归档位置。下面命令中的 `PHASE26_TOOL` 指向已验收的 `backup_phase26.py`。本工作树未合入该文件时，可使用 Phase 26 工作树的绝对路径。`PR43_BACKUP_RUNTIME` 须指向单独准备的隔离快照库。`PR43_BACKUP_DIR` 和 `PR43_ARCHIVE_DIR` 须指向工作树之外的归档目录。

~~~powershell
$Backup = & $Python -B -X utf8 $env:PHASE26_TOOL create --root $env:PR43_BACKUP_RUNTIME --dest $env:PR43_BACKUP_DIR --release $Month.phase26.release --require-wallet --require-observer | ConvertFrom-Json
if ($LASTEXITCODE -ne 0) { throw 'Phase 26 备份失败' }
& $Python -B -X utf8 $Packer --run-id $Run archive $Pack --manifest-sha256 $PackSha --phase26-tool $env:PHASE26_TOOL --phase26-batch $Backup.batch --phase26-manifest-sha256 $Backup.manifest_sha256 --dest $env:PR43_ARCHIVE_DIR
if ($LASTEXITCODE -ne 0) { throw '增量归档失败' }
~~~

归档器先独立复验 Phase 26 批次，将其可信清单摘要与 PR43 月份及提交绑定，再写入单独的证据包。Phase 26 四库备份保留自己的文件集合。PR43 证据包包含月包、注册回执、当月增量提交及前序哈希。
