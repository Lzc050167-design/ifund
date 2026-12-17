# iFund Windows 本机使用说明

版本：0.2.0-local.1。运行环境：Python 3.12、Node 24；数据库 schema 2。

## 打开、启动和停止

打开 http://127.0.0.1:8000 。首次使用在登录页选择“注册”，自行设置本机账户；测试账户只存在于隔离验收库，不在正式库中。

可双击项目目录中的 **启动本机服务.cmd**；结束时双击 **停止本机服务.cmd**。服务关闭窗口后继续运行。安装下方的 Windows 开机自启任务后，电脑重启会自动恢复服务，不需要再次手动启动。

也可在项目根目录用 PowerShell：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\service.ps1 start
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\service.ps1 status
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\service.ps1 stop
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\service.ps1 restart
```

脚本固定工作目录、虚拟环境和本地监听地址。重复启动不会新增实例；端口占用会报错，不会终止其他程序。异常退出后可执行 start 重新启动；遗留采集任务会标为 interrupted，需手动重试。

存活检查：/api/health。就绪检查：/api/ready，分别检查数据库可读、schema 匹配、前端已构建。AI 未配置不会影响基础就绪。

## Windows 开机自启

使用 Windows 自带任务计划程序，任务名为 `iFund-Local`。系统启动约 30 秒后尝试运行服务，无需先登录 Windows。运行身份是安装时的当前用户，使用 S4U 后台登录，不保存 Windows 密码、不要求服务拥有管理员权限。安装任务需要以管理员身份打开 PowerShell，仍使用平时运行本项目的 Windows 账户。

在本项目目录执行一次：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\autostart.ps1 install
```

安装只注册任务。若当前有手动启动的实例，先正常停止，然后交给任务计划程序启动：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\service.ps1 stop
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\autostart.ps1 start
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\autostart.ps1 status
```

`status` 应显示 `installed: true`、`enabled: true`、`state: Running`；网页就绪检查应返回 `ready`。运行中的任务 `last_result_hex` 为 `0x00041301` 是 Windows 的“任务正在运行”状态，不是启动失败。正常停止后结果为 `0`。重复安装更新同一任务；重复启动不创建第二个实例。遇到同名的其他项目任务会报错，不覆盖它。

- 任务运行 `app.service_supervisor`，由它管理 Python 服务子进程。服务异常退出后每隔 1 分钟重试，最多 3 次；主动停止和恢复等待期间的停止都不会再启动服务。超过次数后检查日志，排除故障，再执行 `autostart.ps1 start`。应用恢复由项目自身执行，不依赖 Windows 对任务退出码的重试解释。
- 不设置运行时长上限；电池供电也可启动，切换到电池不会停止。基础服务启动不等待外网可用，联网数据采集仍取决于实际网络。
- `service.ps1 stop` / **停止本机服务.cmd** 仍是正常停止入口。主动停止会正常退出，不触发异常恢复；下一次电脑开机仍会启动。需要立即重新启动并保留异常恢复能力时，使用 `autostart.ps1 start`。
- 原来的 `service.ps1 start/restart` 仍可手动启动，但这类手动实例不由任务计划程序监控。若要交回任务管理，先 `service.ps1 stop`，再 `autostart.ps1 start`。
- 任务使用固定的项目目录和 `backend/.venv/Scripts/python.exe`，不依赖终端当前目录、PATH、Codex 或前端开发服务器。移动项目目录前，在原位置停用并卸载任务；移动后重新安装。

停用未来的自动启动（不会中断当前运行的服务），或重新启用：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\autostart.ps1 disable
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\autostart.ps1 enable
```

彻底移除自启设置时，先 `disable`，再 `service.ps1 stop`，最后执行 `autostart.ps1 uninstall`。卸载只删除此项目任务，保留项目文件、数据库和备份。任务仍在运行时会拒绝卸载，避免遗留无法管理的后台服务。

可用 `autostart.ps1 export` 查看待安装的任务 XML，不修改 Windows 设置。运行错误先检查 `autostart.ps1 status` 的结果码及 `backend/runtime/server.log`、`supervisor.log`、`supervisor-child.log`；若在生成日志前就失败，可用原来的手动启动入口查看 Python 错误。

S4U 不能使用需要 Windows 登录凭据的网络资源或 EFS 加密文件；项目、数据库和 Python 环境应放在本机非 EFS 加密目录。无需登录、权限与密码行为参见 [Microsoft 任务安全上下文说明](https://learn.microsoft.com/en-us/windows/win32/taskschd/security-contexts-for-running-tasks)，重试和运行条件参见 [Microsoft 任务设置说明](https://learn.microsoft.com/en-us/powershell/module/scheduledtasks/new-scheduledtasksettingsset)。

维护验证：常规后端测试包含任务定义检查；真实任务验收仅在管理员终端显式设置 `IFUND_TEST_SCHEDULER=1` 后运行 `tests/test_autostart.py`，会在 `tests/.scratch` 创建独立数据库、中文带空格目录和临时 `iFund-Test-*` 任务，验证异常恢复、主动停止及卸载后清理。测试不会重启电脑。

## 第一次准备数据

1. 登录后同步基金名单和交易日历。采集在后台子进程执行，页面显示进度及失败摘要。
2. 先选少量所需基金，采集详情、净值、累计收益、基金持仓与行业映射；待任务完成再计算。空筛选不会扩成全库。
3. 保存筛选预设和镜像；在永续组合页生成并保存结果。数据不足会报错，不能以示例或零收益代替。
4. 在“实盘”新建账户，显式选择调仓目标。固定永续组合绑定到保存记录 ID；预设目标随镜像和数据重新计算。另存新组合不会改变已有绑定。
5. 在初始化快照中选**已确认的日终日期**，每行粘贴“六位代码 市值 [持有收益]”。金额不要加千位逗号，优先用代码避免同名、A/C 类歧义。
6. 快照后的已确认交易在交易记录中录入。生成的建议只用于本地核对，保存交易记录不会向任何交易平台下单。

外部基金数据源和模型服务会受网络、限流及数据质量影响。本轮以人工数据完成计算和 HTTP 验收，未声称所有真实基金均已补齐或所有上游接口均已联网验收。

## 记账口径

- 快照表示所选日期的日终状态，包含该日及之前的全部交易；只回放日期更晚的交易。修改快照必须核对这个边界。
- 确认日期必须明确填写，不能是未来日期，且需有该日的单位净值；不自动套用此前净值。
- 金额 = **确认份额 × 确认单位净值**，精确到分。买入填实际用于申购份额的金额，卖出填份额对应的净值金额；手续费与实际到账差额需另行核对，当前收益不包含手续费。
- 当卖出金额等于当日全部持仓市值四舍五入到分的结果时，按全部现有份额清仓，避免一分钱内的舍入造成超卖或残余份额。多卖一分仍会被拒绝。
- 同日无费用转仓按两条关联买卖一起保存、编辑和删除。确认日期不同或有转换费时，分别按实际确认记录填写买卖，不能直接套用等额转换。
- 分红、再投资、拆分暂未建独立账本事件。发生后需核对最新确认份额并更新日终快照；这可能重设快照之前的损益基准，本地账本不能替代券商完整流水。
- 成本未知时盈亏显示未知。尚有余额的基金净值超过七天未更新、旧快照未核对或账本无效时，拒绝生成调仓建议。已清仓基金保留已实现损益，不需要更新其行情。
- 旧快照保留原值并标“待校正”，选择日期后用“确认日期”重新保存。历史目标来源有歧义的实盘保持未绑定，需主动选择。
- 网页账本请求带 Idempotency-Key：同一键同一内容重试返回原结果，变更内容返回冲突。CLI 每次执行表示一笔新命令；自动重试脚本请使用带请求键的 HTTP 接口。

交易账本使用单位净值；研究收益、配权和回测使用同一总收益指数。历史收益不能把累计收益指数和日增长率链的两个端点混用；缺失或无效区间不计为零收益，也不显示完整总收益。

## 备份与恢复

正常运行时每日生成一次在线备份，保留最近 7 份每日备份；每次启动前另保留 pre-upgrade 备份，恢复前保留 pre-restore 备份。后两类及手工备份不会自动删除。

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\service.ps1 backup
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\service.ps1 stop
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\service.ps1 restore -Source "完整路径\manual-某时间.sqlite"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\service.ps1 start
```

备份位于 backend/backups，配套 JSON 保存应用版本、schema、SHA-256 和完整性结果。恢复先校验源备份，再保存当前库。SQLite 在线备份包含已提交的 WAL 数据；不要仅复制运行中的 data.db 文件。

恢复旧备份会回到旧时点。若上线后已新增交易，先导出新流水并另存当前备份，避免把新账覆盖掉。升级程序前停止服务与写入 CLI；回退代码必须配套兼容数据库，不支持直接用旧 schema 程序打开新库。

整个磁盘损坏不会被同盘备份覆盖，可将 backend/backups 纳入自己的外部备份。

## 配置与排错

- 配置：backend/.env；进程环境优先。默认数据库 backend/data.db；相对 DB_PATH 以 backend 为基准。
- 密钥：SECRET_KEY 至少 32 字节；未配置时首次生成 backend/.local-secret 并复用。不要提交或公开这两个文件。
- AI：仅需要时填写 DEEPSEEK_API_KEY。未配置时基础服务可用；未进行真实付费模型验收。
- AI 一次仅运行一项，最多 6 轮。AI_TIMEOUT_SECONDS 默认 150 秒（允许 10–300 秒）。每轮按任务剩余时间设置读取超时，后端在接收模型回复和保存结果时检查取消和总时限。
- 遇到连接中断、回复流残缺或临时限流时，系统会在剩余时限内重试当前轮次，每次分析合计最多额外请求 2 次。重试可能产生额外的模型用量。密钥无效或余额不足时会直接提示。已有结果只在新分析通过校验后更新。
- 服务日志：backend/runtime/server.log，2 MB × 5 滚动；启动诊断见 launcher.err.log。
- 采集日志：backend/runtime/tasks/task-ID.log。任务逐项最多尝试 3 次；300 秒无进展会停止并记录失败。
- 本机运行状态：backend/runtime/server.json。停止通过实例随机标识请求退出，不凭旧 PID 杀进程。

## CLI 与重装依赖

```powershell
cd backend
.\.venv\Scripts\python.exe ifund_cli.py holdings list --json
.\.venv\Scripts\python.exe ifund_cli.py holdings rebalance --pid 1 --json
.\.venv\Scripts\python.exe ifund_cli.py holdings buy --pid 1 --fund 000001 --amount 100 --date 2026-10-16
```

示例买入命令会写账，仅在确认实际交易后使用；日期、金额及实盘 ID 换成自己的记录。多用户时附加 --user 对应用户 ID。命令加 -h 查看帮助。

现有环境已安装。迁移电脑或重建时需要 Python 3.12（64 位）、Node 24 和 npm 在 PATH 中，然后在项目根目录运行 install.ps1。脚本使用 backend/requirements.lock.txt 和 frontend/package-lock.json。仅运行已经构建的服务不需要 Node。

若只有独立 npm CLI，可运行 install.ps1 -NpmCli "npm-cli.js 的完整路径"。本次安装使用 Codex 提供的 Node 和工作区内 npm CLI，因此换电脑需自行安装对应运行时。

```powershell
cd backend
.\.venv\Scripts\python.exe -m pytest tests -q -p no:cacheprovider
.\.venv\Scripts\python.exe -m pylint app -j1 --persistent=n
cd ../frontend
node node_modules/typescript/bin/tsc --noEmit
node node_modules/eslint/bin/eslint.js src --max-warnings=0
node tools/vite-local.mjs build
```

## 历史研究与性能边界

历史选基仍使用当前候选池和部分当前基金属性，持仓披露时间按季度近似，存在幸存者偏差。结果提供来源、季度、数据哈希与算法版本，但不等于完整时点数据库回测。默认回放零手续费，下一可观察交易日收盘执行；不能定价的持仓会明确停止计算。Resonance 服务不可用时直接报错，不提供伪装成实时策略的样例交易。

本轮未加入长时间计算缓存，避免旧数据命中；大样本性能优化、完整历史披露归档和前端分包属于后续 P2。当前构建主 JS 约 1.76 MB（gzip 约 542 KB），存在体积提示。

## 永续组合的申赎核验

决策日留空或选今天时，系统按基金代码查询[天天基金申购状态](https://fund.eastmoney.com/Fund_sgzt_bzdm.html)，一次获取整张公开表，不发送用户持仓。规模和类型检查仍在本地执行。申购或赎回暂停、封闭期、认购期及仅限场内交易的产品暂不入围。记录缺失或状态不明确时列为待核实。限大额且开放赎回的基金保留，页面列出申购额度。名称中的期限字样只触发提示。

运行目录中的 perpetual_dealing.json 缓存 30 分钟。更新失败时最多使用 6 小时内的缓存，页面标出核验时间。没有可用数据时停止生成，已有组合保持原样。旧版记录需重新生成才能查看明细。历史决策日和重筛回放缺少当时的申赎快照，系统不把当前状态用于历史筛选。

开放赎回不保证新买入的份额可以立刻赎回。批量数据未覆盖所有合同条款。可按基金合同或公告在运行目录的 perpetual_terms.json 补充已核实的约束。以下为格式示例，代码仅作占位。

~~~json
{
  "000000": {"minimum_days": 90, "source": "基金合同及生效日"},
  "000001": {"periodic": true, "source": "定期开放公告及生效日"},
  "000002": {"closed_until": "2025-12-31", "source": "封闭期公告及生效日"}
}
~~~

正数最短持有天数、定期开放标记、尚未结束的封闭期（含最后一天）会使基金暂不入围。产品转型后需按公告更新合同记录。未配置此文件时仅使用批量申赎状态。保存新组合不会替换已绑定的实盘目标。
