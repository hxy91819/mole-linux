# 本机存储维护：现行任务与复现

本文是 Linux DevCloud 存储维护的**运行手册**：每个任务在哪台机器、什么时间、什么工作目录、
跑什么命令、失败/静默怎么解释，以及换一台机器怎么复现。
设计原因和踩坑记录见 [DEVCLOUD_STORAGE_DESIGN](DEVCLOUD_STORAGE_DESIGN.md)；
逐目标能不能清的规则见
[storage-rules](../.claude/skills/devcloud-patrol/references/storage-rules.md)。
任务现状以 `bb automation list` / `bb automation show` 为准，本文是撰写时快照（Git 树与 tmp 部分更新于 2026-12-22）。

## 1. 现行任务

水位刹车使用快照 `81a25fd264d23b46`（上一版 `a1ea37f27394de6b`），增长计量使用快照 `734b8dc781744ee5`：

| 任务 | ID | cron（Asia/Shanghai） | 命令 | 超时 |
|---|---|---|---|---|
| 水位刹车 | `auto_idedelow-3g` | `0,15,30,45 * * * *` | `/usr/bin/python3 -I <snap>/storage_watermark_brake.py` | 120 秒 |
| OpenCraft owner prune | `auto_-vwoibpctju` | `20 6 * * *` | `/usr/bin/python3 -I <owner-snap>/opencraft_local_runtime.py --apply`；cwd=/data/code/opencraft | 900 秒 |
| 增长计量 | `auto_u4kos3to-di` | `0 7 * * *` | `/usr/bin/python3 -I <snap>/storage_growth_measure.py` | 900 秒 |

均用 bash 启动脚本 exec 上述命令；OpenCraft 工作目录为 `/data/code/opencraft`，其余为 `/var/tmp`。水位只调用既有任务：/data 对应
Docker（`auto_1ih1erjpbqo`）和 pnpm（`auto_yfr5p14dvnc`），/ 对应 Go/Bazel 缓存修剪（`auto_vad6yvkpdeq`）。Git 树清理只在每天凌晨跑，刹车不触发（用户 2026-12-22）。
首次越线、warning 升到 danger 或 12 小时冷却结束仍照常派发。只通知该盘首次预警、
danger 的每次派发、派发或运行查询失败、或较该盘上次通知的可用空间再少至少 20 GiB。
其余 warning 照常派发但无输出、退出 0（BB 记 skipped silent tick）；运行中、锁忙本身不触发通知。
状态在 `/var/lib/devcloud-storage-upkeep/watermark.json`：派发后先保存冷却，通知成功后记录该盘
`last_notified_available_bytes`。旧状态没有采样时，以下一次静默派发的值作为临时比较基线。
通知失败仍非零退出；恢复到 160 GiB 或以上才清除该盘状态；150 GiB 至不足 160 GiB 保留状态，不派发、不通知。`--dry-run` 只打印计划，不查 BB、不写状态。

增长优先安排 `/data/code` 和 `/data/system-tmp` 的已登记子项，再排其他顶层根与未登记子项。
所有外部计量命令用 `ionice -c3`；全轮共享 8 路并发，单项最多 780 秒，全轮最多 840 秒，BB 任务超时 900 秒。
07:00 启动，最迟约 07:15 终止，早于 07:30 检查；不靠延后每日检查解决测量超时。

`/data/bb-data` 一次 du 物理遍历（深度 2 输出，递归尺寸仍完整）产生父根与 thread-storage 两项。Go/lint 缓存来自 `/root/.cache` 遍历的直接子项：

| 指标根 | 归属 | 增长告警 |
|---|---|---|
| `/root/.cache/go-build` | shared Go build cache | 不参与；每日检查第2项核大小与年龄 |
| `/root/.cache/golangci-lint` | shared golangci-lint cache | 不参与；每日检查第2项核大小与年龄 |
| `/root/.cache/bb-ci` | BB fork 本地 CI 缓存（owner 自限） | 不参与；每日检查第6项核合计 ≤30 GiB 与 workspaces 无 >48h 条目 |
| `bb:threads` | BB thread directories，`thr_*` 真实目录合计 | >20 GiB/天 |
| `bb:non-thread` | thread-storage 的其余空间，含目录元数据 | >20 GiB/天 |

`/data/code` 和 `/data/system-tmp` 的直接子项独立计量，父根加总已测子项与自身目录块。
失败子项单列，父根标为 `partial` 且不比较；嵌套指纹不重复加总，跨直接子项的硬链接可能重复计量。
`/root/.cache` 仍用一次物理 du 遍历。它们与两个BB父根
只进Top5、不告警，`alert_excluded` 标明聚合原因。未登记子目录保持unknown，不凭名字猜归属。
`/data/code/mono2/.worktrees` 单独采样，mono2 父根只观察。
报告的 `fingerprint_coverage` 列出未命中的精确指纹和通配指纹；精确项缺失需要排查，
临时目录通配规则当天无匹配不告警。
`/data/code` 的直接检出优先使用登记指纹或 BB 项目源，再按本地 origin 的 host/path 归属；存在的 `.worktrees` 独立计量并继承仓库归属。

不再 du `/data/docker`；`docker system df --format '{{json .}}'` 一次取得镜像、容器、卷、
构建缓存四类 Size，转为数值 bytes，以 `docker:images`、`docker:containers`、
`docker:volumes`、`docker:build-cache` 比较。缺类、失败或超时标unknown，不推成0。

指标写 `/var/lib/devcloud-storage-upkeep/metrics`，`schema_version=3`，历史保留30天。
最近样本按内容ts选取，latest与其带时间文件去重；unknown告警必须本次加前两次三样本均有效、
大小严格递增，且本次减最早样本累计 ≥3 GiB。缺项或未测不跳过补凑，不足时
`growth_status=insufficient_samples`，`history_samples` 写当前连续有效样本数，
`insufficient_history_count` 汇总未满足历史要求的unknown项。已登记来源仍按单日 >20 GiB。

前次没有指标的新子项以0为合成基线进入Top5，`baseline=new`，不参与任何告警；
这表示新指标，不证明目录本身新建。全局首次没有时间间隔时daily_bytes为null，按原始增量排名。
前次明确unknown的项仍不参与比较，不能用合成0替代失败测量。
`data_top_unknown` 单列/data顶层未测项（Docker分类不全也映射到/data/docker）；父子根不相加。

du以 `LC_ALL=C` 运行。非零退出时，仅当stdout有本根合法总量、stderr每行均为
条目消失（`No such file or directory`）才保留 `status=ok`；附 `vanished` 诊断行数与
最多5条 `vanished_examples`。子项随临时目录消失是正常并发变化，不算每日检查不符合。
迁移目录 `/data/root-storage-20260912` 使用同一次物理遍历，按原迁移项细分，Cursor
`versions` 和 pnpm `store` 是独立指标。中间汇总不参与告警；两项分别保留 20 GiB/天和
三次连续增长累计 3 GiB 的判据，新历史尚不足时不误报。
code/cache/BB及迁移目录的分项输出只在实际扫描父根附备注，避免重复计数。
混有权限、I/O等其他错误、无本根合法总量、信号退出或超时仍记unknown。

预演和只读复现：

```bash
/usr/bin/python3 -I <snap>/storage_watermark_brake.py --dry-run
/usr/bin/python3 -I <snap>/storage_growth_measure.py
python3 -m pytest tests/test_devcloud_storage_upkeep.py -q
```


维护脚本任务都属于 project `proj_8d3wrcajxn`，时区 `Asia/Shanghai`。
它们跑的是 `/data/tools/devcloud-storage-upkeep/releases/<sha16>/` 下的不可变副本，
不是仓库工作区。`<sha16>` 是 `manifest.json` 规范化内容 sha256 的前 16 位；
Docker 使用快照 `b94259d7993d9d09`，旧产物使用快照 `77b0c7fdec0d9b60`，Go/Bazel 缓存修剪使用快照 `714a8d80278f17b8`；pnpm 使用 `4f952f28a61f2c59`。 BB Turbo 使用 `6a3e143af6c51d66`，超时 600 秒。

| 任务 | ID | 时间 | 工作目录 | 命令 | 无动作时 |
|---|---|---|---|---|---|
| Docker 残留 | `auto_1ih1erjpbqo` | 每小时第 7 分 | `/var/tmp` | `${PY} -I <snap>/docker_leftovers.py --execute --quiet` | `skipped`，exit 0 |
| Go/Bazel 缓存修剪 | `auto_vad6yvkpdeq` | 每小时第 37 分 | `/var/tmp` | `${PY} -I <snap>/go_cache_trim.py --execute --quiet` | Go 旧缓存与失效 Bazel output base；`skipped`，exit 0 |
| BB Turbo 缓存修剪 | `auto_kvzl_osgotu` | 每天 02:20 | `/var/tmp` | `/usr/bin/python3 -I <snap>/turbo_cache_trim.py --execute` | 输出 JSON，0 组或跳过原因。仅清理全组超过 30 天未读写的缓存 |
| npm 缓存修剪 | `auto__ohu8t7rafm` | 每天 02:30 | `/var/tmp` | `/usr/bin/python3 -I <snap>/npm_cache_trim.py --execute` | 删 14 天没用过的下载内容 |
| 旧测试产物和旧 DSH 版本 | `auto_wflhafoj6ho` | 每天 02:45 | `/var/tmp` | `/usr/bin/python3 -I <snap>/old_outputs_trim.py --execute` | 无输出，`skipped` |
| Git 树清理 | `auto_hukidoavox0` | 每天 03:00 | `/var/tmp` | `exec /bin/bash <snap>/devcloud_sweep_run.sh --execute` | 输出启动回执；结果以报告为准（见下文） |
| 旧 tmp 独立 clone | `auto_3jiqtmzreq8` | 已停用 | `/var/tmp` | 空操作 | enabled=false |
| pnpm store prune | `auto_yfr5p14dvnc` | 周日 05:30 | `/data/code/mole-linux` | `${PY} -I <store-snap>/pnpm_store_prune.py --execute --quiet` | `skipped`，exit 0 |

Go/Bazel 缓存任务自动发现 `~/.cache/bazel/_bazel_*` 和 XDG 缓存目录下的同类根。
使用自定义 `--output_user_root` 的构建，把该根作为 `--bazel-output-user-root <绝对路径>`
传给同一修剪任务，可重复指定；无须逐个登记 output base。只有 `DO_NOT_BUILD_HERE` 指向的工作区
已不存在才进入预演；执行用 Bazel 的 `lock` 文件锁及宿主进程检查复核，只有可识别的孤儿 worker 可停止。
运行预演时去掉 `--execute --quiet`。系统盘低水位仍由同一个 automation ID 触发。

Docker 小时、水位和手动清理用专属锁 `/run/devcloud-docker-cleanup.lock` 串行，执行最多等 60 秒。
registry 版本 tag 的 24 小时保护包含本机 tag 时间、近期拉取和使用；本机 tag 时间缺失时用 `~/.local/state/devcloud-storage-upkeep/docker-image-first-seen.json` 的首次见到时间，详见 storage-rules；删前及删后都用同一规则。连续两个定时周期锁忙由日检告警。启动和每次删除前探测宿主上的 Docker build/push 等客户端，
有活动或探测失败时停止剩余清理并说明容量 prune 未确认；不等待 fork-maintenance 的队列锁。
10GB 容量动作以原生 prune 退出状态为准，失败告警并 exit 1；无回收且成功可静默。清理与日检不追加测量；07:00 增长计量仍采集 Docker 分类。提交/版本镜像保留同仓库最新整批、固定别名、
容器引用及 protect 标签，旧批 Created >24h 才删。清理成功后重新盘点同一规则下仍可清的旧标签，单列该告警。具体匹配和兼容参数见 storage-rules。
Docker 发布只替换其任务的不可变快照，包含 `docker_leftovers.py` 和 manifest。
清单记录脚本 sha256/mode，目录名取 manifest 字节哈希前 16 位，文件 0444、目录 0555。
先预演，再 execute，查看 JSON 的删除/保留原因、cap 兼容尝试及 limit verification；不要只看 BB 状态。

脚本任务共同的解释器与 PATH：

```bash
PY=/root/.pyenv/versions/3.12.12/bin/python3
export PATH=/root/.nvm/versions/node/v24.15.0/bin:/root/.nvm/versions/node/v24.22.1/bin:/usr/local/go/bin:/root/.local/bin:/usr/local/bin:/usr/bin:/bin
```

**pnpm 的 PATH 特例**：pnpm 任务把 Node 24.22.1 放在 PATH 最前：

```bash
export PATH=/root/.nvm/versions/node/v24.22.1/bin:/root/.nvm/versions/node/v24.15.0/bin:/usr/local/go/bin:/root/.local/bin:/usr/local/bin:/usr/bin:/bin
```

pnpm 从 `/data/code/mole-linux` 启动，联合各已安装 pnpm 在项目、HOME 和中立目录的
`store path`、HOME/XDG 默认根、npmrc 的 `store-dir` 和具备 pnpm CAS 布局的自定义根。
Docker 自管存储不纳入。逐格式 owner 命令从中立目录运行，
显式传已发现的真实共同根，不能把 `vN` 目录当根。人工只处理 HOME 根时，用同一个
`--root ~/.local/share/pnpm/store` 先看预演，再加 `--execute`；正常周任务不传 `--root`。

`<store-snap>` 包含 `pnpm_store_prune.py`、`local_storage_inventory.py`；
JSONL 写到 `~/.local/state/devcloud-storage-upkeep/pnpm-store-prune-*`。盘可用空间差
与目录分项的已分配字节差分列，前者含后台写入。

Cursor CLI 版本更新使用 Personal 既有 `auto_bgngb9bbyqk`（04:22）原入口
`python3 /root/.local/share/agent-cli-updates/update.py --tool cursor`。更新器目录独立于此仓；
每轮校验成功后的保留和删除记录写入 `~/.local/state/agent-cli-updates/cursor.json`。

Cursor SDK 会话清理使用 `auto_uj15re2dgsw`，每天 06:10（Asia/Shanghai），超时 600 秒，
工作目录 `/var/tmp`。BB 保存的脚本用 `flock` 互斥，从只读快照 `7f830a7b78aaaa6f`
调用 `/usr/local/bin/node` 执行 `cursor_session_sweep.mjs --execute`。部署参数指定物理 projects 根、
ACP sessions 目录、BB 本地数据库及已验证的 `@cursor/sdk` 1.0.32 安装目录。
SDK 升级时先用隔离 SQLite 副本核对删除边界，再更新运行时依赖路径。

规则见 [storage-rules](../.claude/skills/devcloud-patrol/references/storage-rules.md)。
人工预演去掉 `--execute` 和 `--sdk`，把 `--report` 指到独立文件。首轮执行可再加
`--reviewed-preview <报告>`。定时任务的完整 JSON 写到
`/var/lib/devcloud-storage-upkeep/cursor-sessions/latest.json`，BB 运行输出保存摘要；
日检按 `run_id` 对应定时记录。候选占用、实际删除字节和文件系统可用空间变化分别记录。
首轮人工预演与执行使用同一目录下的 `initial-preview.json`、`initial-execution.json`。

脚本任务超时：Docker/Go 600 秒，pnpm 900 秒（发现只访问常见 store 根和一层项目 store，不再全盘 find；删除前仍核物理布局及挂载）。Git 树清理的 BB 超时 120 秒（只启动 systemd 单元），单元上限 10800 秒。`--quiet` 只表示“没有实际
清理且命令没有失败时保持安静”，BB 把它记为 `skipped`；`skipped` 不是失败。

每日检查 `auto_5gacevqssoe` 在每天 07:30（Asia/Shanghai）从独立不可变快照
`d789a01fba54465d`（上一版 `0cf22ef6c2ec34ee`）运行 `daily_storage_check.py`（BB 上限 900 秒，cwd=/var/tmp），规则见 [每日检查清单](DEVCLOUD_DAILY_CHECK_PROMPT.md)。
先用 `--preview` 验证只读采集并回放历史证据，再更新保存脚本、读回模式、启用状态、时间、工作目录和入口。
全符合或只剩重复异常时保持空输出；新增或明显恶化的异常合并通知 DSH 报告线程 `thr_fzszc4xf2h`（只报告、不处理；用户 2026-12-21 起替代协调线程）。原 prompt 同步脚本与 pre-commit 的 BB 检查已下线。

另有一次性提醒 `auto_5oawixqha0u`（2026-11-19）：BB 0.49 稳定且未回滚后，删除
`/data/bb-data/thread-storage/thr_2j6ff75sxy/upgrade-049`（cutover-backup 约 11.5 GiB）。
它不是周期任务，删除前仍要核实版本、回滚状态和 `who-uses`。

BB owner 盘点任务 `auto_ziaxnfa6kx4` 每天 05:45（Asia/Shanghai），调用独立 BB 原生存储快照 `d478b33327d3d1e5` 的
`/usr/bin/python3 -I <native-snap>/bb_storage_maintenance.py --execute`，750 秒任务上限。
它仅扫描唯一联网的 BB 服务端宿主，最多等 600 秒，拒读过期报告；若 retention 已启用
“checkout 删除后清理开发数据”，直接拒绝 rescan，避免盘点隐式触发删除。策略本身不修改。
手工去掉 `--execute` 预演；执行模式零候选不调用删除。无法安全执行的候选列为 `deferred`：

| BB 命令 | 预览证据 | 当前接口的执行边界 |
|---|---|---|
| remove-orphans | `usage` 只给孤儿数量和字节 | 无精确路径计划；会重新查归属，且可停止 cwd 在候选内的进程，暂不自动执行 |
| remove-dev-instances | `developerStorage.entries` 的 missing、非 current 条目 | 复核 checkout 不存在、无进程引用 cwd/exe/argv、无活 PID 或监听端口，才逐项调用 `--instance`；未知来源保留，不使用批量模式 |
| retry-worktree-cleanup | `leftoverWorktrees` 可列已测残留 | 无 dry-run；执行实时选退休环境，可能包含扫描未测的对象，不以列表当完整计划 |
| remove-external-worktrees | `externalWorktrees` | 现有 BB 判断无活进程 cwd、24 小时或实时远端恢复证明，扫描只覆盖 BB 项目源；不用于自动清理，Git 树按 storage-rules「Git 树清理」 |

盘点结束后，同一任务执行 `bb_upgrade_retention.py`（最多 75 秒内开始逐项删除）。它按修改时间留最新 BB 升级备份，按运行进程、CLI 和成功 cutover 回执留运行包与回滚包。删前核对 cwd、exe、打开文件、挂载和路径身份；无证据或仍被使用时跳过。去掉 `--execute` 同时预演此步骤；逐项路径、`du` 字节和结果在 `upgrade_retention`，日检第 9 项检查执行报告与跳过原因。

Git 树清理 `auto_hukidoavox0` 每天 03:00（Asia/Shanghai），BB 超时 120000 毫秒，保存脚本为
`exec /bin/bash /data/tools/devcloud-storage-upkeep/releases/<hash>/devcloud_sweep_run.sh --execute`。
launcher 先用 `git_tree_sweep_bb_cli.py` 解析 `BB_CLI`（BB 注入优先，缺省由运行中 bb-dev-server 推导，不用 PATH 的 bb），
解析不到就不带 `BB_CLI`，清理照常只按文件和进程判断；再以 `systemd-run --unit=devcloud-sweep.service` 启动
`/usr/bin/python3 -I devcloud_sweep.py --execute`（`WorkingDirectory=/`、`RuntimeMaxSec=10800`、`MemoryMax=16G`、`OOMPolicy=continue`，带 `HOME` 和 `PATH`：`gh` 和 Git 的 HTTPS 凭据要用 `HOME`，systemd 默认不设）；单元仍在运行时本次跳过。
BB 的 succeeded 只表示已启动。密钥认定用 PATH 上的 `gitleaks`（本机 `/usr/local/bin/gitleaks` 8.18.2，与官方发布包一致）；
找不到时整轮中止、不删任何东西。
规则见 [storage-rules「Git 树清理」](../.claude/skills/devcloud-patrol/references/storage-rules.md#git-树清理)，
方案原文与决策见 [Git 树清理 Spec](DEVCLOUD_GIT_SWEEP_SPEC.md)。

报告写 `~/.local/state/devcloud-storage-upkeep/devcloud-sweep-<UTC>.json`：`mode`、`complete`、`error`、
`bb`（线程证据状态：complete/partial/unavailable，只作辅助）、`summary`（按结果、动作和原因分桶的数量与字节）、
`archive_destinations`（未合并树的去向：预演按计划，执行按实际存放位置，存下后又保留的树也算；origin 或 fork 的主机/仓库，或主工作区本地分支；预演不试推，没权限的仍显示 origin；URL 去掉凭据）、
`archived`（路径、存放位置、分支、SHA、推送失败原因）、`decide`（等 owner 决定的：没有远程也没有主工作区、有密钥却没有主工作区、被别的仓库借用对象、submodule 存不下、Git 读不了等）、
`tmp`（顶层项数和总量、删除的项数和大小、最大 20 项 `top`、没有归档就删的 Git 仓库 `lost`；预演时为计划值）、两盘前后可用字节；
执行时同名 `.jsonl` 逐项记录结果（含 `secrets_saved` 密钥副本目录）。退出码 3 表示本轮中止（`/proc` 或发现读不全、没有 gitleaks）：计划阶段中止时没有删除任何东西；
执行中途中止时从出错处起不再删除，之前已处理的项仍在报告 `items` 里；当前这棵已存下的归档分支、密钥副本照记，树保留；其余标 `not run`。
恢复：已合并删除的树内容就在 origin 默认分支，重新 clone 即可（空仓没有内容）；归档后删除的树从 `devcloud-archive/<北京日期>/<目录名>` 分支恢复，
位置见报告 `archived[].stored`（列表，每项是 `{"origin": 推送地址}`、`{"fork": fork 地址}` 或 `{"local": 主工作区}`，带该处的 `branch`）。除 HEAD 外没有要另存的时，
分支就指向原 HEAD 本身；否则它是一个归档提交：树是当时的工作区，父提交依次是原 HEAD（有的话）、与 HEAD 不同的暂存区、clone 的其他分支和 stash。密钥副本在主工作区 `.local/devcloud-secrets/<日期>/<目录名>/`。
每日检查第 1 项核保存脚本含 `devcloud_sweep_run.sh --execute`；第 8 项读最新执行报告，
没有、早于 26 小时或 `complete=false` 即报；另报 `decide` 列表（中止的一轮也报它已排好的清单）：消息给总数、最大 5 项和报告文件路径；只有清单变化（路径增减，或仓库的原因变了）才重新通知，总量变大不算。

预演用相同环境（root）去掉 `--execute`，可加 `--state-dir <dir>` 把报告写到别处：

```bash
(
  BB_CLI="$(/usr/bin/python3 -I <snap>/git_tree_sweep_bb_cli.py)" && export BB_CLI  # 没有 BB 也照常预演
  cd / && /usr/bin/python3 -I <snap>/devcloud_sweep.py --state-dir <dir>
)
python3 -m pytest -q tests/test_devcloud_sweep.py tests/test_devcloud_sweep_acceptance.py
```

acceptance 是沙箱端到端测试（真实仓库与 remote），每次改动后都要重跑。

BB 会话保留策略只读核对 `bb storage retention`：`archiveAfterDays=30`，
`deleteAfterDays=null`，`deleteStorageOnArchive=false`。

## 2. 不可变快照与发布

仓库改动不会自动进入任务。Git 树清理使用独立快照 `<hash>`，包含 `devcloud_sweep.py`、
`devcloud_sweep_run.sh`、`git_tree_sweep_bb_cli.py` 和 `manifest.json`。

1. 各文件记 sha256 与 mode，manifest 稳定 JSON 加换行，目录名取 manifest 哈希前 16 位，文件 0444、目录 0555；
   `python3 -I <snap>/devcloud_sweep.py --help` 成功且无 pycache。
2. 用快照跑一次预演（第 1 节命令），核对 `complete` 与 `summary`。
3. 更新 `auto_hukidoavox0` 的保存脚本，读回 enabled、cron=`0 3 * * *`、Asia/Shanghai、timeout=120000 及脚本。
4. 同时按第 3 节清理 root crontab 旧条目，并发布水位刹车与每日检查的新快照。

水位快照包含 `storage_watermark_brake.py`，计量快照包含
`storage_growth_measure.py` 与 `storage_growth_fingerprints.md`，Go/Bazel 修剪快照包含 `go_cache_trim.py`，Cursor SDK 会话清理快照包含 `cursor_session_sweep.mjs`。
各快照附 manifest（每文件 sha256/mode），目录名为 **manifest 文件实际字节** sha256 前 16 位。
文件 `0444`、目录 `0555`；Python 入口都以 `python3 -I` 跑 `--help`，复算哈希并确认无 pycache，
发布前从 storage-rules 的 `growth-fingerprints` 标记段生成同目录指纹副本，测试核对两份表一致；
计量入口仅按自身目录读取副本，工作区规则改变不会影响已发布任务。确认各快照只含相应文件与 manifest。
只更新使用改动入口的任务，用短名称 bash `--script-file`，回读命令、时区、cron、enabled。已知坏目录
`8f4acd16bb88facd` 不保留；`916428875da4edee` 保留作回滚；其他旧快照按引用情况维护。

## 3. crontab

存储维护不使用 crontab，全部由 BB 定时任务调度。切换时删除 root crontab 中带 `# devcloud-clean-tmp`
标记的旧行，`crontab -l` 回读确认无存储维护条目。

## 4. `/etc/tmpfiles.d/tmp.conf` 覆盖

```conf
# Keep the existing root-only /tmp policy. Idle Git trees in /tmp are cleaned by the devcloud
# sweep (auto_hukidoavox0); other entries are only listed. The per-file 3d rule here was removed on 2026-11-04 because
# it deleted tracked files inside idle git worktrees under /tmp and hung on an orphan FIFO.
q /tmp 0700 root root -
```

`q` 表示按配额/权限管理，第 6 列年龄是 `-`，因此 systemd-tmpfiles 不再按年龄逐文件删除
`/tmp`。验证：

```bash
systemd-tmpfiles --cat-config | grep -E '^q /tmp '
systemctl show systemd-tmpfiles-clean.service -p Result --value
```

这条 `/etc/tmpfiles.d/tmp.conf` 与 vendor 的 `/usr/lib/tmpfiles.d/tmp.conf` 同名，会整份覆盖后者，
所以 `/var/tmp` 的默认 30 天规则也一并被挡住；不要恢复逐文件年龄清理。

## 5. 保留的 systemd 定时器

这四个不属于本仓存储维护，继续由生产端维护，不要删、不要改成仓库脚本：

| timer | 时间 | 作用 |
|---|---|---|
| `safe-system-cleanup.timer` | 周日 05:00，随机延迟 30 分钟 | 清 DNF 缓存、归档 journal |
| `clean-openclaw-residue.timer` | 启动后 5 分钟，之后每小时 | 清 OpenClaw 卸载残留 |
| `html-preview-gc.timer` | 每 5 分钟 | HTML 预览过期清理 |
| `codebuddy-logrotate.timer` | 每小时，随机延迟 5 分钟 | CodeBuddy 日志轮转 |

`logrotate.timer` 是系统标准日志轮转，另行保留。

## 6. Codex 沙箱与 Go 缓存

在支持原生 `writable_roots` 的 BB 上，先在标准路径创建真实缓存目录，再将其绝对路径
加入实际 `CODEX_HOME/config.toml`。本机的目录和配置如下。

```bash
mkdir -p /root/.cache/go-build /root/.cache/golangci-lint
```

```toml
[sandbox_workspace_write]
writable_roots = ["/root/.cache/go-build", "/root/.cache/golangci-lint"]
```

合并现有表和数组。配置后用 TOML 解析校验，在新 BB Codex `workspace-write` 线程内
运行 `go env GOCACHE` 和小包构建，确认 Go 与 lint 缓存可写、未配置的 HOME 子目录仍拒绝写入。
已有迁移软链时，等缓存写入者空闲后原子换成空目录。等沙箱验收通过并确认旧缓存没有进程引用，
再删除旧的可重建内容。设计背景见 [设计文档 3.1](DEVCLOUD_STORAGE_DESIGN.md#31-共享-golint-缓存)。

## 7. 换机器复现顺序

1. **盘与挂载**：确认 `/` 与 `/data` 的容量、文件系统；`/data` 写入 `/etc/fstab`；
   `/tmp` 做成 `/data/system-tmp` 的 bind。不要假设 `/` 一定是 500 GiB，先 `lsblk` / `df`。
2. **基础目录**：`/data/{bb-data,codex,docker,metrics,tools,artifacts,backups,output,ops}`；
   `/data/system-tmp`。
3. **Docker**：`/etc/docker/daemon.json` 设 `"data-root": "/data/docker/lib"`，日志驱动
   `journald`；迁移已有 Docker 数据要在停写窗口做，不要热搬。
4. **工具链**：Python 3.12.12、Node 24.22.1（pnpm 12）、Go；路径以本机实际安装为准。
5. **共享缓存**：按第 6 节建标准目录、配置 Codex 可写根并验证。
6. **快照**：按第 2 节分别部署 Git 树清理及其他 storage-upkeep 快照，复算 manifest、
   设 `0444/0555`、跑 `--help` 和预演。
7. **crontab**：按第 3 节确认没有存储维护条目；`crontab -l` 回读。
8. **tmpfiles**：按第 4 节写 `/etc/tmpfiles.d/tmp.conf`；`systemd-tmpfiles --cat-config` 回读。
9. **BB 任务**：按第 1 节创建/更新现行启用脚本任务和每日存储检查，并停用旧 tmp clone 任务；时区 `Asia/Shanghai`；
   回读 ID、cron、工作目录、命令、enabled。每日检查见 [检查清单](DEVCLOUD_DAILY_CHECK_PROMPT.md)。
10. **验证**：先手动跑各入口的默认预演；Git 树清理看过预演报告再开启执行，其他已授权任务验证 exit 0 / skipped；
    跑一次 DSH 检查（`manual` 不算周期）；确认两盘可用 ≥150 GiB、共享缓存可写、
    最新 devcloud-sweep 执行报告 `complete=true`、tmpfiles 的 `/tmp` 年龄为 `-`。

密钥、token、代理凭据不在本仓库；新机器沿用本机已有配置，不把值写进文档或命令。

## 8. 验证清单

```bash
bb automation list --project proj_8d3wrcajxn --json
bb automation show auto_5gacevqssoe --project proj_8d3wrcajxn --json
bb automation runs auto_hukidoavox0 --project proj_8d3wrcajxn --limit 5 --json
ls -t ~/.local/state/devcloud-storage-upkeep/devcloud-sweep-*.json | head -1
systemd-tmpfiles --cat-config | grep -E '^q /tmp '
systemctl list-timers --all --no-pager
df -B1 / /data
readlink -f /root/.cache/go-build /root/.cache/golangci-lint
```

每日 DSH 的判定逻辑就是第 1 节表格和 prompt 文件；改任务、改阈值、改报告线程时，三处
（BB 任务、prompt 文件、本文）必须同步。

## 9. 历史

- 2026-11-05 owner 决定存储自动化统一为一套。已删除 `auto_aburimdwdjg`（每周系统盘复盘）、
  `auto_caovoqtwj9e`（每周 DB 巡检）、`auto_cvheqhfkaf4`（独立清理检查，原已暂停）、
  `auto_o3pwesztbpg`（fork-maintenance 09:00 闲置工作区清理）。删除前配置存档在本机
  `/root/.local/state/devcloud-storage-upkeep/retired-automations-20261105.json`（0600，不随仓库）。
- 2026-09 的一次性写入迁移、旧执行器、worktree 复盘和空间恢复记录分别见
  [DEVCLOUD_SPACE_RECOVERY](DEVCLOUD_SPACE_RECOVERY.md)、
  [DEVCLOUD_SPACE_RECOVERY_HISTORY](DEVCLOUD_SPACE_RECOVERY_HISTORY.md)、
  [WORKTREE_CLEANUP_REVIEW](WORKTREE_CLEANUP_REVIEW.md)。这些是历史，不是当前授权。
- 本文件替代此前按日期堆叠的落地方案；旧根目录设计文档已并入
  [DEVCLOUD_STORAGE_DESIGN](DEVCLOUD_STORAGE_DESIGN.md)。

### OpenCraft owner prune（2026-11-28）

`auto_-vwoibpctju` 每日 06:20（Asia/Shanghai），工作目录 `/data/code/opencraft`，保存脚本先执行
`/usr/bin/python3 -I /data/tools/devcloud-storage-upkeep/releases/89af7842a031e38e/opencraft_local_runtime.py --apply`。
owner 阶段限时 700 秒，工作台阶段限时 180 秒，各有 5 秒终止宽限，合计最多 890 秒，BB 超时仍为 900 秒。包装器调用 checkout 当前的 `npm run maintenance:local-runtime -- --apply`，
然后运行同快照的 `opencraft_workspace_trim.mjs --apply`：自动回收工作台有生态证据、阶段和产物均闲置满 72 小时的生成目录；owner 登记的整目录产物仍按闲置满 7 天处理。其余保护见 storage-rules。两阶段分别输出耗时。工作台用一次挂载表做枚举，在删除前读回实时挂载和 Docker 引用；扫描预算 150 秒，耗尽时输出 `complete=false`、停下的位置、未完成范围和分步耗时，然后正常退出。180 秒外层限时仍作兜底。
不冻结或重写 opencraft owner 工具；其保留契约见 `docs/operations/local-runtime-retention.md`。
PR #670 合并后与线上 owner handoff 同步：Node 26.7.0，保留 `.runtime`、`.local/execution-separation`、`.local/devcloud-secrets`（Git 树清理保存的密钥文件）和 personal-relay 下的恢复配置等 20 个精确路径（完整清单见包装器 `PROTECTED_PATHS` 与 storage-rules）。不再整棵保护 personal-relay；owner 按 current/previous 回收更旧 releases，按 `.opencraft-disposable.json` 回收已登记验收产物。凭据、工作簿/Git、审计、恢复状态、进程、容器 bind mount（含 stopped/created）及检查未知继续保留。

增长计量 `auto_u4kos3to-di` 使用快照 `734b8dc781744ee5`；`/data/code` 与 `/data/system-tmp` 的直接子项共享有界计量队列，登记指纹优先，单项 `timeout` 保留路径并将父根标为部分，不计入 unknown owner。`/data/bb-archives` 归属 devcloud 存储维护的本地 git bundle 归档。
每日检查通过任务日志验证本轮工作台输出，规则见 [检查清单](DEVCLOUD_DAILY_CHECK_PROMPT.md)。
任务保存命令、enabled、cron、时区、timeout、工作目录须读回一致；人工执行不替代首次 schedule 验收。
逐项首次清理清单、df/du、PR #286 后新增路径的生产证据只保存在本机账本及
`.local/devcloud/opencraft-runtime-20261128/`，不把私有运行记录提交到公开仓库。

此次 #670 同步将任务的 inline owner 命令替换为仓库 `scripts/opencraft_local_runtime_run.sh` 的精确副本，
其中仅有不可变快照入口，不执行维护记录中的可变脚本路径。发布后须比较 BB 读回 `execution.script`
与该源文件逐字一致、快照包装器与仓库逐字一致，并核 manifest 哈希、0444/0555、20 个精确保护路径、
Node 26.7.0、06:20/Asia/Shanghai、cwd 和 timeout。工作台清理和增长计量分别发布并读回。
