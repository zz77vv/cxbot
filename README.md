# cxbot v3

轻量化 Telegram 多协议号查询与签到机器人（仅管理员可用）。

> 状态：2026-12-15 已部署至线上 cxbot 服务并通过健康检查；部署前后已完成 Linux 全量离线测试。真实 Telegram 交互与上游故障告警通知仍需在后续实际事件中持续观察。

## 核心特性
- **架构与存储**：`bot/` 下共 16 个 `.py`（15 个实现模块 + `__init__.py`）。SQLite WAL 模式，共 5 张表：`accounts`、`checkins`、`jr_usage`、`result_cache`、`health_state`。
- **单管理员**：由 `.env` 或进程环境中的 `ADMIN_ID` 控制，无硬编码管理员 ID。
- **巨人 (`/jr`)**：优先命中结果缓存；未命中按 JR 积分降序选号（积分内存缓存 `BALANCE_CACHE_TTL`，默认 60 秒）。
- **JR 额度与验证**：非已确认会员（`unknown`/`free`）按北京时间每日 5 次额度、每号 60 秒冷却；额度在发上游请求前原子占用。占额完成后、调用 `send_message` 之前取消或异常会退还本次额度并恢复原冷却；一旦进入 `send_message` 调用（即使取消发生在其首个网络 I/O 之前），按可能已提交给上游保守计费，不自动退款，其超时、异常或空结果计入。安全验证由 OCR 全自动处理，识别失败随机点选换图，最多 3 轮，无人工兜底。结果优先尝试「导出数据」并更新会员/免费标记，失败或已知免费号降级本地翻页；按结果大小/分页形态回复文本或 TXT，翻页不完整会标记为部分结果。进程运行时每日北京时间 00:05–00:35 自动顺序预验（非会员会占用当日额度）。
- **核武器 (`/hw`)**：仅管理员私聊；服务内串行防串台，盒能不足自动切换下一个在线空闲协议号，并在内存中跳过该号 15 分钟（`/jf` 刷新到正 HW 余额可提前解除）。成功结果（文本/TXT）默认缓存 120 秒，支持批量查询；服务层对相同内容的并发查询合并在途等待（最多约 20 秒），不同内容遇忙返回，Telegram `/hw` 整批任务另有防重入锁。
- **签到与积分**：自动签到目标为巨人 (`@jrsgk`)、核武器 (`@hewuqi`)；成功后至少间隔 24 小时并随机抖动 0–15 分钟，失败约 30 分钟后重试。`/qd`、`/jf` 均带防重入锁。

## 缓存、导出文件与日志

- **缓存键与 TTL**：`result_cache` 持久化在 SQLite，键为 `jr:`/`hw:` 前缀加上规范化查询文本（去首尾空白、折叠空白并 `casefold`）的 SHA-256；TTL 自写入时按实际时间计算。JR 完整文本/文件与空结果默认缓存 `RESULT_CACHE_TTL=300` 秒，翻页不完整的结果不缓存。HW 仅缓存成功结果（文本/TXT），默认 `HW_CACHE_TTL=120` 秒；设为 `0` 时既不读也不写 HW 缓存，旧缓存行被忽略、到期后仍由周期清理删除。
- **文件生命周期**：HW 导出的 TXT 保存为 `CACHE_DIR/<随机ID>/hw_result.txt`（JR 下载的导出文件为同目录下的 `result.bin`，JR 翻页生成的 TXT 为 `result.txt`），并在 `result_cache.file_path` 记录绝对路径。HW 缓存命中还要求解析后的路径仍在 `CACHE_DIR` 内；HW/JR 文件缓存命中均要求文件存在，否则回源查询。主程序启动 60 秒后开始、之后每 60 秒清理一次：`result_cache` 过期行会额外保留到 `expires_at + 1 小时`（`get_cache` 始终只读取 `expires_at > now` 的行），用于跨周期保留到期时间；`jr_usage` 按北京时间约保留 30 天。随后清理 `CACHE_DIR` 内文件——被存活缓存行引用的文件保护不动；过期行引用、未被存活行引用且距 `expires_at` 超过 1 小时宽限期的文件删除；无主文件按 mtime 超过 1 小时宽限期删除；均跳过符号链接，并只尝试移除本次删文件所在目录链。因此 `CACHE_DIR` 是受管目录，不要放置无关文件；`HW_CACHE_TTL=0` 时新导出的文件、未缓存的 JR 部分结果等孤儿文件会在超过 mtime 宽限期后被清理。`CACHE_DIR` 必须是独立子目录且不得包含数据库、Session 或日志路径。
- **查询日志与隐私**：`LOG_PATH` 默认 `logs/bot.log`，UTF-8，按 10 MiB 轮转并保留 5 个备份，时间戳固定按北京时间（UTC+8）。每次 JR/HW 查询（正常、失败、取消）结束输出一行 `INFO bot.query: query_done`，字段依次为 `kind request_id qhash cache_hit account_tail membership path export pages total_pages incomplete attempts result_kind result_bytes error duration_ms`，各字段值净化并限制长度。`qhash` 按北京时间日界由进程内随机主密钥派生日密钥，再对规范化查询文本做 HMAC-SHA256 并截取前 16 位十六进制；可在同进程同一北京时间自然日内关联重复查询，跨日或进程重启后失效，不能离线反查原文。`account_tail` 仅手机号后 4 位；`result_bytes` 为文本 UTF-8 字节数或文件大小。`query_done` 不写查询原文或结果正文；日志过滤器将 `BOT_TOKEN`、`API_HASH` 及形如 Bot Token 的字符串替换为 `[REDACTED]`，将常见手机号形态（大陆手机号及带 `+` 的国际号）脱敏为 `[PHONE:****后四位]`，将常见 18 位身份证号样式脱敏为 `[ID:前6********后4]`；异常只保留 `error_type` 和最后栈帧 `文件:行(函数)`，不记录异常消息或完整 traceback。

## 快速开始

要求 Python ≥ 3.11。

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# Linux:   source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
# Linux/macOS 收紧权限：chmod 600 .env（也可用 install -m 600 .env.example .env 代替上一行）
# 编辑 .env 填入 BOT_TOKEN / ADMIN_ID / API_ID / API_HASH
python main.py
```

`main.py` 在 POSIX 下导入 `bot.*` 前设置 `umask 0077`，并把已存在且属本应用的数据库父目录、`CACHE_DIR`、日志目录收紧为 `0700`（不递归、不改项目根/系统目录）。`.env` 仍须自行设为 `0600`。`.gitignore` 只覆盖默认路径，不保护复制或改名后的备份；备份须排除 `.env`、`data/`、`cache/`、`logs/`、`sessions/`、数据库及 `-wal`/`-shm`，或加密并限制访问。

## 管理员命令

| 命令 | 说明 |
|---|---|
| `/start` `/help` | 显示管理员控制台菜单 |
| `/jr 内容`、`/jr+内容` | 巨人查询；多行批量去重后逐条执行 |
| `/jrpre [force]` | 手动预过全账号；进程运行时每日北京时间 00:05–00:35 自动按默认规则顺序预验。默认跳过已确认会员、今日已预验、冷却/限流/免费额度已满等；`force`（别名 `all`/`强制`/`-f`）仅绕过会员与今日预验跳过，仍受冷却、限流、免费额度与账号可用性约束；非会员预验会占用当日免费额度 |
| `/jrmem` | 查看会员标记与最近检测时间；`/jrmem reset [all\|完整手机号/至少 4 位数字尾号]` 重置（`reset` 可写 `重置`/`刷新`，省略选择器等同 `all`）；尾号匹配多个账号时列出候选、不重置 |
| `/hw 内容` | 仅私聊可用的核武器查询；多行批量去重后逐条执行 |
| `/qd` | 手动触发全账号双目标签到（仍遵守 24 小时已签到跳过） |
| `/jf` | 实时刷新全账号各平台积分（HW 余额为正时解除对应号的盒能不足跳过） |
| `/status` | 查看协议号在线、冷却、今日 JR 额度、预验与签到状态 |
| `/release` `/stop` | 手动取消并释放已登记的其他在途命令任务（不含本条命令）；未调用 `send_message` 的 JR 查询由查询逻辑退还额度并恢复冷却，一旦进入发送调用则按可能已提交保守计费、不退回 |
| `/login` `/cancel` | 私聊登录添加协议号 / 取消当前登录流程 |

`/jrmem reset ...` 只把匹配账号的会员标记置为「未检测」并清零检测时间，不清 JR 冷却、今日免费额度/用量、预验记录。重置后按非会员受 60 秒冷却和每日 5 次额度约束；该号下次被 `/jr` 选中时会重新尝试导出并判定会员，若今日免费额度已满则需等到次日。

## 本地测试

```bash
python -m pip install -r requirements-dev.txt
python -m pytest -q
```

回归测试使用本地 mock 与临时目录，不依赖真实 Telegram 账号。

## 外部健康检查与 systemd timer

`scripts/healthcheck.py` 只依赖 Python 标准库，不导入 `bot` 模块。默认项目根 `/root/cxbot`、服务名 `cxbot.service`，可用 `--project-root`、`--service` 覆盖。

- **服务**：调用 `systemctl is-active <service>`，要求返回 0 且状态为 `active`。
- **数据库**：要求文件存在，以 SQLite 只读 URI（`mode=ro`）+ `query_only` 打开，`PRAGMA quick_check` 为 `ok` 且存在 `accounts` 表；不建表、不写业务数据（WAL 模式打开时 SQLite 仍可能创建空的 `-wal`/`-shm` sidecar；若主服务异常退出留下需恢复的 WAL，只读检查可能报数据库故障，此时应结合主服务状态与停服快照复核）。
- **日志**：完整读取当前 `LOG_PATH` 及 `.1`～`.5`（单文件扫描预算 16 MiB），只统计标准格式的 `[ERROR]`/`[CRITICAL]` 行，时间戳按北京时间解释，范围含 `now-窗口` 至 `now+5 分钟`。缺少当前日志、读取失败或任一文件超预算按不健康处理（超预算只统计完整的行并报告不完整）。`HEALTH_ERROR_WINDOW_SEC` 默认 600（低于 60 按 60）、`HEALTH_ERROR_THRESHOLD` 默认 3（低于 1 按 1，达到即不健康）、`HEALTH_ALERT_REPEAT_SEC` 默认 3600（低于 300 按 300）；非整数或类型错误时退出码 `1`。
- **配置与状态**：读取 `--project-root` 下的 `.env`，进程环境变量覆盖 `.env`，相对路径按项目根解析。状态文件由 `HEALTH_STATE_PATH` 指定，默认 `data/health/alert_state.json`，按白名单字段校验，原子写入并设为 `0600`；通知复用 `BOT_TOKEN` 与 `ADMIN_ID`。状态文件读取或字段非法、状态保存失败均报告错误并返回 `1`。
- **告警与退出码**：普通模式也输出单行 JSON 报告，含 `healthy`、三项检查、`notify` 和 `alert_state`。按「故障 / 仍未恢复（到重复提醒间隔）/ 恢复」发送管理员通知；发送前先原子持久化成功态，发送失败时尝试写回原状态并记录 `pending_kind`，下一轮优先补发。若写回也失败，报告 `alert_state.ok=false`，仍返回 `2`。未送达的首次故障若期间已恢复，则清除待办、不补发「恢复」；此前已送达过故障/持续告警的，恢复时照常提醒。`0` = 健康且无配置/状态错误或发送失败；`1` = 不健康、路径非法、`HEALTH_*` 非整数或类型错误、告警状态读写失败或通知配置错误；`2` = 通知发送失败需重试。
- **`--dry-run`**：只读状态并输出单行 JSON 报告（含 `healthy`、三项检查、`notify.due/kind/sent=false` 与 `alert_state`），不发通知、不写状态文件；按健康状态返回 `0`/`1`（不因待通知返回 `2`）；告警状态文件读取或字段非法时同样返回 `1`。

三个样例 unit 默认按项目 `/root/cxbot`、virtualenv `/root/cxbot/.venv`、`root` 运行编写。目录或用户不同时需同步修改 `User`/`Group`、`WorkingDirectory`、`ExecStart`、`ReadWritePaths`，并在 `cxbot-health.service` 的 `ExecStart` 中给 `healthcheck.py` 显式传入 `--project-root <项目目录>`（脚本默认 `/root/cxbot`）。timer 为 `OnCalendar=*:0/5`、`AccuracySec=30s`、`Persistent=true`，每 5 分钟触发一次 oneshot 健康检查服务。已有主服务在运行时只添加健康检查的 service/timer，不覆盖、不重启主 `cxbot.service`；全新安装主服务时再按需安装并启用 `deploy/cxbot.service`。

```bash
# 以下按 root 与样例路径；先完成 .env 与依赖安装
cd /root/cxbot
install -d -m 700 -o root -g root /root/cxbot/data/health
# 首次配置：install -m 600 -o root -g root .env.example /root/cxbot/.env 后填入凭据
# 已有 .env：chmod 600 /root/cxbot/.env（勿覆盖线上配置）
cp deploy/cxbot-health.service deploy/cxbot-health.timer /etc/systemd/system/
systemctl daemon-reload
/root/cxbot/.venv/bin/python /root/cxbot/scripts/healthcheck.py --dry-run
systemctl enable --now cxbot-health.timer
systemctl list-timers --all cxbot-health.timer
```

`cxbot-health.timer` 是启用入口，由它拉起 oneshot 的 `cxbot-health.service`，无需单独启用后者。`cxbot-health.service` 设置 `ProtectSystem=strict`、`ProtectHome=read-only`，项目内仅通过 `ReadWritePaths=/root/cxbot/data/health` 开放写权限（另有 `PrivateTmp` 私有临时目录）；启用前必须按上面的命令预建该目录并设为 `0700 root:root`。`HEALTH_STATE_PATH` 必须仍位于该可写目录内（默认即其下的 `alert_state.json`）；若修改可写目录本身，需同步修改 `ReadWritePaths` 与目录权限。

## /jr 运行说明（2026-12-30）

- 自动购买仅接受单个明确标注 5、10 或 50 积分的购买按钮。价格不明时不点击，购买结果不明时请先核对上游记录。
- 空结果缓存最长 60 秒。翻页从第三页开始估算剩余时间，手动取消时尝试在 3 秒内发送已收集的部分结果，不写入结果缓存。
- query_done 的 stages 记录 pick、wait、export、pages 各阶段累计毫秒数，jr_delivery 单独记录回复耗时。未知回复只记录结构信息。
