# 每日存储检查（只读脚本）

本文件是每日检查规则清单。BB 任务 `auto_5gacevqssoe`（项目 `proj_8d3wrcajxn`）每天 07:30 Asia/Shanghai 从不可变快照执行 `daily_storage_check.py`。不再保存 agent prompt。脚本不会修改被检查的任务、服务、容器、Git 或保留策略；只写日检证据和通知状态。

以检查开始的 Asia/Shanghai 时间为 NOW。每项实测值和结论写本机 JSON 日志；只有新增或明显恶化的不符合项进入通知。

1. 下列启用脚本定时任务与一个已停用旧任务（project proj_8d3wrcajxn）。用 `bb automation show <id> --project proj_8d3wrcajxn --json` 看 `enabled`、`lastRunAt`（毫秒时间戳）、`lastRunStatus`、`lastError`；用 `bb automation runs <id> --project proj_8d3wrcajxn --limit 30 --json` 看运行记录。只看定时触发的运行（`trigger` 为 `schedule`）；`manual` 是人工测试，不算。要求：启用任务 `enabled` 为 true（旧 tmp clone 例外，必须为 false）；最近 24 小时（pnpm 最近 8 天）的定时运行，status 只能是 succeeded、skipped 或 running；最近一次定时运行距 NOW 不超过下面的时限。
   - auto_1ih1erjpbqo（Docker 残留，每小时 07 分）：70 分钟；脚本 timeout=600 秒。核过去24小时定时运行输出（手动运行不计）；Docker 专属清理锁最多等60秒。相邻两个整点周期的定时轮都因锁忙跳过（新输出 Docker cleanup lock busy，旧输出 maintenance lock busy）即告警，列出两轮时间，即使之后恢复也报告。Docker build/push active 或 activity unknown 单列；cache prune not confirmed 不当成0B回收。10 GB 容量 prune 失败报错；不追加容量查询。镜像不按日增告警；成功清理后，只有输出 eligible Docker images remain after cleanup 才报老镜像并列出标签。可删性以清理器的同一复核为准：registry 版本 tag 按 storage-rules 核对近 24 小时的本机 tag、拉取和使用证据，本机 tag 时间缺失或为零时按首次见到 image ID 的台账计 24 小时。
   - auto_-vwoibpctju（OpenCraft owner prune，每天 06:20）：25 小时。工作目录必须为 `/data/code/opencraft`，保存脚本调用不可变快照的 `opencraft_local_runtime.py --apply`（owner 命令为 `npm run maintenance:local-runtime -- --apply`），timeout=900 秒。读取最新 schedule 的 stdout/stderr/exit，必须 exit=0 且有 `summary`、`mode=apply`；列 removed 数量、reclaimable（owner 逻辑字节估算，不冒充 df 释放量）及 kept 原因。核对包装器显式扫描 `.local`/`.runtime`、使用宿主 `/proc`、保护 `.runtime`/`.local/execution-separation` 和 personal-relay 的恢复配置等 20 个精确路径（对照仓库包装器 `PROTECTED_PATHS`）；不得存在 personal-relay/compose/releases 的整棵保护。Node=26.7.0，owner 限时 700 秒，工作台限时 180 秒，各有 5 秒终止宽限。owner 结束后运行同快照的 `opencraft_workspace_trim.mjs --apply`。读取 `owner_prune_elapsed_seconds`、工作台 `elapsed_ms` 和分步 `timings`。工作台扫描达 150 秒时输出 `complete=false` 及 `partial`；即使 exit=0 也须单列扫描不完整、停下的位置和未完成范围，不能报作无候选。自动识别的生成目录要求阶段和产物均闲置满 72 小时，登记的整目录产物仍要求闲置满 7 天；单列两类候选、移除与保留理由；无候选时报告 0。保存脚本必须逐字等于仓库 `opencraft_local_runtime_run.sh`，引用的快照包装器与工作台脚本也必须各自与源码字节相同。首次 schedule 尚未发生时明确未验收，不用 manual 冒充成功。
   - auto_vad6yvkpdeq（Go/Bazel 缓存修剪，每小时 37 分）：70 分钟。
   - auto_kvzl_osgotu（BB Turbo 缓存修剪，每天 02:20）：25 小时，timeout=600 秒。构建活跃时保留缓存。
   - auto__ohu8t7rafm（npm 缓存修剪，每天 02:30）和 auto_wflhafoj6ho（旧测试产物和旧 DSH 版本，每天 02:45）：各 25 小时。
   - 等用户决定的两份名单：没有容器在用的数据卷（`retained_volumes` 除外）；在跑但用户没确认要用的容器（建了超过 14 天）和 `/etc/systemd/system` 里的服务。各发一条，名单变了才再发。
   - auto_hukidoavox0（Git 树清理，每天 03:00）：25 小时。保存脚本调用不可变快照的 `devcloud_sweep_run.sh --execute`，BB timeout=120 秒。BB succeeded 只表示 systemd 单元已启动，执行结果由第 8 项检查。
   - auto_3jiqtmzreq8（旧 tmp clone）：必须 enabled=false，存储脚本必须为空操作且不含旧清理调用，不要求周期运行；不得手动触发或恢复。
   - auto_yfr5p14dvnc（pnpm 常见根和一层项目 store 逐格式 owner prune，周日 05:30）：8 天。核最近计划轮在 900 秒内结束，JSONL 是否覆盖 HOME 默认 store 的物理根与已发现的项目根；busy/unknown 逐版本列原因，发现或 prune 错误算不符合。
   - auto_idedelow-3g（水位刹车，每 15 分钟）：25 分钟。无输出的 skipped silent tick 正常；重复 warning 即使已派发清理也可能静默。150 GiB 至不足 160 GiB 保留水位刹车状态，不派发、不通知；达到 160 GiB 才清除该盘状态。两盘水位仍按第 5 项的 150 GiB 线检查。
   - auto_uj15re2dgsw（Cursor SDK 会话清理，每天 06:10）：25 小时。核对已启用、Asia/Shanghai、600 秒上限，存储脚本调用不可变快照里的 `cursor_session_sweep.mjs --execute`。最近一次 schedule 必须 succeeded。读取 `/var/lib/devcloud-storage-upkeep/cursor-sessions/latest.json`，要求 `schema_version=1`、`mode=execute`、`complete=true`、`errors=[]`、`run_id` 与该次 schedule 的 ID 一致，时间在该轮运行内。报告候选、已删除、保留原因和 `removed_bytes`，盘可用空间净变化另列；零候选正常。任务刚启用且尚未到首个计划时间，记“等待首次定时运行”，人工首轮不作 schedule 证据。
   - auto_u4kos3to-di（增长计量，每天 07:00）：25 小时。
   有不正常的运行时，用同样的 `--output <runId>` 取那次运行的输出作为证据。
2. 核对 `go env GOCACHE` 返回 `/root/.cache/go-build`，且该路径与 `/root/.cache/golangci-lint` 都是真实目录（`test -d` 成功、`test -L` 失败）。分别核对 `du -sx -B1 "<缓存目录>"` 不超过 107374182400（100 GiB），且 `find "<缓存目录>" -mindepth 2 -maxdepth 2 -type f -name '*-[ad]' -mmin +1520 -print -quit` 无输出。每小时修剪 24 小时没用过的条目，分别列出实测路径、大小和最老条目检查结果。同一任务也清理工作区已不存在、且无活 Bazel server 的 output base；有清理时从任务输出列删除路径和计量字节。
3. `/data/system-tmp` 与 `/var/tmp` 里 14 天没改动的顶层项由 Git 树清理删除，见第 8 项。
4. systemd-tmpfiles 不再按年龄清 /tmp。`/etc/tmpfiles.d/tmp.conf` 里 `/tmp` 那一行的第 6 列（年龄）是 `-`；`systemctl show systemd-tmpfiles-clean.service -p Result --value` 输出 `success`。
5. 两块盘的容量。`df -B1 --output=avail /data` 和 `df -B1 --output=avail /`（系统盘）的可用字节都不少于 161061273600（150 GiB）。
6. 读取 `/var/lib/devcloud-storage-upkeep/metrics/latest.json`：`schema_version` 为3，`ts` 距 NOW 不超过25小时；07:00计量任务必须已经结束，单根预算780秒、全轮840秒、任务超时900秒，应在07:30前完成。
   - 列 `top5` 的根、`daily_bytes`（按 `interval_seconds` 折算日增）、`owner`。归属按当前计量任务指向快照内的 `storage_growth_fingerprints.md` 核对，unknown 不猜测项目；父子根不相加。子项 `timeout` 单列路径和耗时，不计入 unknown owner。
   - 核 `fingerprint_coverage`：`missing_exact` 非空须报告准确路径并算不符合；`unmatched_globs` 单列观察，临时生产者当天无目录可以正常不命中。
   - `/data/code` 与 `/data/system-tmp` 按子项独立计量，共用全轮 8 路并发。父根 `partial` 时只显示已测直接子项之和，列 `incomplete_children`，不作增长比较；单列 `timeouts`，不混入 unknown owner。
   - 单列 `/root/.cache/go-build`、`/root/.cache/golangci-lint`、`bb:threads`（`thr_*` 真实目录合计）、`bb:non-thread`（thread-storage 的其余空间，含目录元数据）的 bytes、归属与可用的日增。Go/lint 来自 `/root/.cache` 的直接子项，由第 2 项检查大小和年龄，增长告警排除原因见 `alert_excluded`。父根 `/data/bb-data`、`/data/bb-data/thread-storage`、`/data/system-tmp`、`/data/code`、`/root/.cache` 只观察 Top5。code/cache 按直接子项展示，父子根不叠加。
   - Cursor CLI 旧版本由 Personal 的 `auto_bgngb9bbyqk`（04:22）更新后清理；核对该任务的最新 schedule 记录及 `~/.local/state/agent-cli-updates/cursor.json`。版本校验失败或清理错误算不符合；有活进程引用的版本保留。
   - 单列 `/data/root-storage-20260912/root/.local/share/cursor-agent/versions` 和 `/data/root-storage-20260912/root/.local/share/pnpm/store` 的 bytes、日增、owner 与清理任务；迁移父根和中间节点只观察。两个已登记子项也适用下述三次持续增长规则。
   - 单列 `/data/code/opencraft`：owner=opencraft，清理方=owner `maintenance:local-runtime`，由 `auto_-vwoibpctju` 每天 06:20 调度；展示 bytes、可用日增和保留原因。按 #670 契约，Compose 保留 current/previous、回收符合条件的更旧 releases；工作台只回收确认可重建的依赖和构建产物，或 `.opencraft-disposable.json` 明确登记的整目录验收产物，按第 1 项的两个闲置门槛。工作簿元数据、凭据、恢复状态及容器引用继续保留。若仍增长，报告 owner 的候选/保留原因；不改 opencraft 或绕过 owner 工具递归删除。
   - `/root/.cache/bb-ci`（owner=BB fork 本地 CI 缓存，由 `ci-docker.mjs` 每次运行自限：turbo ≤4 GiB、pnpm-store ≤20 GiB 且删 30 天以上、workspaces 删 24 小时以上）不按增长告警、不纳入本仓清理。只在计量 bytes >32212254720（30 GiB），或 `find /root/.cache/bb-ci/workspaces -mindepth 1 -maxdepth 1 -mmin +2880 -print -quit` 有输出（owner 清理未运行）时算不符合。
   - 单列 `/data/bb-archives`（owner=devcloud 存储维护的本地 git bundle 归档；父根同时包含历史归档）。
   - 单列 `/data/code/opencraft-wt`（owner=opencraft linked worktrees，清理方=Git 树清理）。
   - 单列 `/data/code/mono2/.worktrees`（owner=mono2 agent worktrees，清理方=Git 树清理；`/data/code/mono2` 总量只观察）、
     `/data/root-migrated/agent-state/cursor/projects`（owner=BB Cursor provider sessions）和
     `/data/root-migrated/agent-state/bb-deployment-checkpoints`（owner=BB deployment checkpoints）。Cursor SDK 会话由 06:10 的 14 天清理任务处理；BB 检查点保留当前和上一次成功部署，旧检查点由部署维护方核对引用后清理。root-migrated 父根及中间目录只观察，子项按三次持续增长规则。
   - 只读执行 `bb storage retention`，核对 `archiveAfterDays=30`、`deleteAfterDays=null`、`deleteStorageOnArchive=false`；偏离策略算不符合。
   - Docker四类必须有数值 bytes：`docker:images`、`docker:containers`、`docker:volumes`、`docker:build-cache`；来自Docker system df，不再用du /data/docker。分类缺失、失败、超时均不得当0。docker:images 仍展示增长，但以第 1 项的清理后保留告警为准。
   - `status=ok` 且带 `vanished` 的根表示du有本根合法总量、stderr全为条目消失（No such file or directory）；列诊断行数 `vanished` 与最多5条 `vanished_examples`，此情况不算不符合。分项扫描只在扫描父根附这些字段，避免重复计数；混有权限/I/O等错误、无本根合法总量或超时仍记unknown。
   - `data_top_unknown` 必须为空；非空时逐一列根、原因并算不符合。其余未测根列 `unknown_count`，按原因汇总，最多5个路径示例。`comparisons` 的真实比较要求前后都ok且有bytes；前次缺项的新指标允许0作合成基线进入Top5，但必须显示 `baseline=new`，不表示目录当天新建，且不参与告警。前次明确unknown仍不得当0。首次没有时间间隔时daily_bytes为null，不虚构日增。
   - 只对非排除项且有真实历史的指标检查 `alerts`：unknown和上述两个迁移子项的持续增长，必须最近三个独立样本（本次＋前两次）均有效、严格递增，累计 `growth_total_bytes` ≥3221225472（3 GiB），才算不符合并通知协调线程；已登记来源仍按本次和前次两个有效样本的单日 >21474836480（20 GiB）判断。检查 `history_samples` 与 `growth_status`，unknown不足三个连续有效样本应明示insufficient_samples而不判；缺项或未测不能向更早样本补凑，latest和其时间文件不能算两份。列 `insufficient_history_count`。小增长仍可列Top5。指标过期、缺失、关键分项未测或07:30时任务仍未完成也算不符合。

7. 原 prompt 同步检查随 agent 模式下线。发布时先核对不可变快照及回放，再读回 BB 的保存脚本和调度配置。
8. Git 树清理：在 `~/.local/state/devcloud-storage-upkeep/devcloud-sweep-<UTC>.json` 中取最新的 `mode=execute` 报告。
   没有报告、`started` 早于 NOW 26 小时以上，或 `complete=false`（列 `error`）算不符合。
   列 `summary` 各类（结果、动作、原因）的数量与字节、`archived` 写入的分支与去向、`decide` 等 owner 决定的仓库、`tmp` 删除的项数、大小、最大项和 `lost`，以及两盘前后可用字节。

9. BB 原生存储盘点：核对 `auto_ziaxnfa6kx4`（同项目每天 05:45）最近一次定时运行，须成功且距 NOW
   不超过 25 小时。用 `bb automation runs auto_ziaxnfa6kx4 --project proj_8d3wrcajxn --output <runId> --json`
   查 JSON 输出：列孤儿目录、缺失 checkout 的开发实例、待重试 worktree 的对象数和候选字节；
   开发实例仅在 checkout 确认不存在且运行检查通过时用 named 模式删除；列实际删除数量和字节。
   有 `deferred`、无测量或任务失败算不符合，单列原因和可用路径；成功删除的实例不算 `deferred`。
   来源未知的开发实例保留，不计候选。零候选表示本轮不执行删除。Git 树仍由第 8 项的清理处理，retention 策略不变。
   同一轮须有 `upgrade_retention.mode=execute`，记录保留的最新升级备份、运行包和回滚包及逐项删除字节；缺报告或验证失败时列原因，仍有进程引用等跳过项按路径列出。

## 结果和回放

检查完成且无新增或恶化项时，stdout/stderr 为空、exit 0（BB silent tick）。包括重复异常在内的完整结果保存在 `~/.local/state/devcloud-storage-upkeep/daily-storage-check/`，不把缺采样写成 0。

同一项、同一原因（有路径时按路径）首次出现时通知；持续存在时，累计比上次通知恶化至少 20 GiB 才重报。Git 清理等 owner 决定的清单（`decide`）例外：清单有变化即重报，消息给总数、最大 5 项和报告文件路径。新增告警根独立通知；恢复结束这一轮异常，下次重新出现可通知。仅把应通知的异常合成一条发给 DSH 线程（只报告，不处理），使用固定模板：

```text
[每日存储检查 NOW] 不符合预期：
- 第 N 项 <名称>｜<路径或任务>｜实测：<关键数字或状态>｜原因：<判定依据>
```

`--preview` 采集本机证据并输出 JSON，`--replay <json>` 用归档的 `now` 和 `evidence` 跑同一套判断。两者都不通知、不写通知状态；回放清楚记录无法恢复的历史证据。
