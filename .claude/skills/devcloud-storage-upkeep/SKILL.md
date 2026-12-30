---
name: devcloud-storage-upkeep
description: 本机（Linux DevCloud）数据盘的长期存储维护：查清谁占了空间、谁在持续写入，按恢复契约清理 worktree、可重建缓存和测试残留，并把泄漏修回生产端。用户说磁盘满了、空间清不出来、要清理本机空间，或任务中撞上 /data 写满时使用。修改 Mole 产品自身的清理代码、服务暴露巡检（$devcloud-patrol）不使用。
---

# 本机存储长期维护

设计背景、布局、决策和踩坑原因见 [DEVCLOUD_STORAGE_DESIGN](../../../docs/DEVCLOUD_STORAGE_DESIGN.md)；
现行任务、部署和复现步骤见 [DEVCLOUD_AUTOMATION](../../../docs/DEVCLOUD_AUTOMATION.md)。
本文只写操作流程；逐目标能不能清以 storage-rules 为准。

如果是正在用的业务和 Agent 一定不要影响他们使用。这个是底线，我们要清理的那些是没有正在用的。

这台机器的空间问题是**写入速度**问题：增长源每小时写十几 GiB 时，再谨慎的逐项清理也追不上。每次处理按这个顺序：先找出增长源并修生产端，再按恢复契约清理，最后记账。

逐目标规则统一在本仓 `.claude/skills/devcloud-patrol/references/storage-rules.md` 维护，其中「owner 2026-11-04 存储维护策略」与「Git 树清理」是本技能的授权边界。定时任务现状查实时 CLI；不复用历史候选名单。

## 维护对象

| 类别 | 例子 | 处置 |
|---|---|---|
| 可重建缓存 | go-build、golangci-lint、npm `_cacache`、pnpm 各版本 store、Docker 悬空/旧标签镜像和 BuildKit、无主匿名测试 DB 卷 | Go build 与 golangci-lint 每小时只删 24 小时以上没用过的哈希普通文件（2026-11-14 owner 批准由 2 小时改为 24 小时）；npm 每天 02:30 清 14 天没用过的下载内容；pnpm 每周日 05:30 仅在无 pnpm store 写入子命令且探针完整时用 `scripts/pnpm_store_prune.py` 对 v3/v10/v11 分别用实测匹配的 pnpm 9/10/12 调 owner 命令，显式指定同一根。Docker 残留由 `scripts/docker_leftovers.py` 每小时清：2026-11-28 owner 修订为提交/版本 tag 只保留仓库最新整批及固定别名，旧批 Created >24h 且无容器引用才删；2026-12-22 起 14 天没用的镜像不看标签都删（回滚镜像除外），停了 14 天的容器也删、数据卷留着；owner 保护标签保留；BuildKit 在 72h prune 外限总量 10GB，执行后超限/未测必须报警，锁忙最多重试 60 秒后明确报告跳过，完整判据见 storage-rules 的 owner 策略节 |
| BB Turbo 构建缓存 | `/root/.cache/bb-turbo` | 每天 02:20，按 storage-rules 的 30 天整组规则运行。人工预演用 `python3 -I <本技能根>/scripts/turbo_cache_trim.py` |
| Git 树与 tmp | 两盘所有 clone / linked worktree；tmp 里 14 天没改动的顶层项 | 每天 03:00 由 `scripts/devcloud_sweep.py` 处理，规则见 storage-rules「Git 树清理」 |
| 旧产物 | `/data/output`、`/opt/dsh-fork` 旧版本、BB 升级备份 | `scripts/old_outputs_trim.py` 每天 02:45、BB 原生存储任务 05:45，规则见 storage-rules |
| 数据 | 会话（`/data/codex`、`/data/bb-data`）、凭据、在用数据库、命名卷、备份与迁移副本 | 不自动删；列出大小和归属，交 owner 决定 |

## 1. 找增长源

完成条件：说清楚**最近一小时**是谁、在哪个项目里写满了盘，证据精确到进程或文件，而不是只给一张目录大小表。

- 容量：`df -B1 /data`。普通可用为 0 时 root 仍能写进约 4% 的保留块，此时进程会陆续报 ENOSPC。
- 目录：本盘约 2900 万 inode，单线程 `du` 要十几分钟，而且会被超时中断。按顶层目录并行测，输出写到系统盘（`/var/tmp`），因为 `/tmp` 就在 `/data` 上：
  `find /data -mindepth 1 -maxdepth 1 -print0 | xargs -0 -P 8 -n 1 du -sx -B1 > /var/tmp/du-top.txt`
- 写入者：对 `/proc/*/io` 的 `write_bytes` 做两次采样取差，30 秒就能排出谁在写。写入量大不等于净增长，SQLite、MySQL 的覆写只是流量；再看谁的文件真的在变大。
- 缓存新增：`find "$(go env GOCACHE)" -type f -mmin -60 -printf '%b\n' | awk '{s+=$1*512} END {print s/2^30 " GiB"}'`。
- 悬空匿名卷：用 datadir 里的库名定归属（`ls <卷>/_data`），容器已经不在了，库名是唯一线索。
- 已知生产者指纹在 storage-rules「已知来源指纹」一节；新发现补到那里。

## 2. 修生产端

把泄漏点和修法交给所属项目（它的主会话或仓库），不要只清不修。这台机器上反复出现的三种泄漏：

- 用 `docker run --rm` 起容器，退出时却 `docker rm -f` 不带 `-v`：主动删除时 Docker 不清匿名卷，每次留下一个数据库卷。改成 `docker rm -f -v`，测试库更好的做法是 `--tmpfs /var/lib/mysql`。
- 每次把源码复制到新路径再 `go run`/`go test`：缓存键里含目录路径，永远不命中，每跑一次就整套重新缓存。改为在 worktree 里直接跑，或者 `go build -o` 一次后复用二进制。复制源码再编译的流程加 `-trimpath` 也可以让缓存命中。
- 任务结束不收尾：推送或合并后，删掉自己建的 worktree（`git worktree remove`）和 `/tmp` 产物。

## 3. 清理

脚本默认预演、`--execute`执行；Docker/Go/pnpm的`--quiet`在没有实际清理或命令失败时保持安静，Git 树清理始终保存完整报告。人工维护先读预演结果，再执行同一条命令；下述已获授权的定时任务按相同判据自动执行。

```bash
python3 -I <本技能根>/scripts/docker_leftovers.py            # 预演；确认后加 --execute
python3 -I <本技能根>/scripts/go_cache_trim.py               # 预演；确认后加 --execute
# Git 树：能绑定 BB CLI 就带上线程证据，绑定不到照常按文件和进程判断；默认预演
(
  BB_CLI="$(/usr/bin/python3 -I <本技能根>/scripts/git_tree_sweep_bb_cli.py)" && export BB_CLI
  cd / && python3 -I <本技能根>/scripts/devcloud_sweep.py --state-dir <dir>
)
python3 -I <本技能根>/scripts/pnpm_store_prune.py             # 发现的各 store 大小；可回收量只有 prune 后才能知道
```

- Git 树与 tmp 按 storage-rules「Git 树清理」处理。预演看报告 `summary`；提前执行用 launcher `scripts/devcloud_sweep_run.sh --execute`（与 03:00 定时相同）。
- 删 worktree 之后再跑一次 `docker_leftovers.py --execute`，只清没人用的 Docker 残留。pnpm 按 storage-rules「pnpm store 每周日 05:30 owner prune」发现各根，再逐个存在版本调用 `--store-dir <共同根> store prune`；实测选择 pnpm 9→v3、10→v10、12→v11，当前版本匹配用现有 pnpm，否则通过 `npx --yes pnpm@<major>` 获取。先核 major 与显式根下的 store path 精确匹配，不可得或未知版本则跳过记原因；不能用当前 pnpm 去冒充旧格式。仅可能写 store 的 pnpm 子命令阻塞（含 ci/install-test、create/pipeline、pnpx/pnx 及别名；recursive/multi/m/pm 按内层命令判断，消费 pnpm/Node 前置选项与 `--`），npm/npx/yarn/Vite 及 pnpm run/exec/start/脚本不阻塞；`/proc` unknown 仍跳过。默认预演，执行在命令边界再查一次进程，JSONL 逐版本记录前后占用；真实 prune 失败记账并继续其余版本，最终非零。预演不能推算 pnpm 未引用对象大小，不把整个 store 大小报成可回收量。逐个目录 `du` 的合计会明显大于实际能腾出的空间，回收量以执行前后的 `df` 为准。
- 保留下来的项都写有原因：`in use: ...` 下一轮自然处理；`report` 类（找不到主工作区、Git 读不了、登记指向别处）列进每日报告由 owner 决定。

完成条件：执行前后的 `df`、按项目统计的删除和归档数量、每一类保留原因都已记录；失败项给出原因和下一步。

### OpenCraft owner 本地运行目录

每天 06:20 调用本技能 `scripts/opencraft_local_runtime.py --apply`，在 `/data/code/opencraft` 执行 owner 的 `npm run maintenance:local-runtime -- --apply`。人工先运行不带 `--apply` 的预演。PR #670 后允许 owner 按 current/previous 和已登记验收产物细粒度回收；20 个精确保护路径与恢复契约见 storage-rules 的「OpenCraft checkout 本地运行目录」，不恢复 personal-relay 整棵保护。定时入口为仓库 `scripts/opencraft_local_runtime_run.sh`，发布后读回与源文件逐字比较；只修改本仓调度，不直接改 opencraft。

## 4. 记账

向本仓 `storage-audit.log` 追加一节：时间、前后容量、增长源证据、本轮动作和数量、保留原因、转给生产端的修复。规则有变化时同步改 storage-rules、相关文档与每日检查，并补 `tests/test_devcloud_storage_upkeep.py` 的回归。

## 易错点

- `/tmp` 是 `/data/system-tmp` 的 bind mount：清 `/tmp` 腾的是数据盘，不是系统盘。
- 全局 gitignore 会隐藏凭据，clean status 不能证明没有私有状态；密钥由 gitleaks 扫整棵树（含被忽略文件）认定，先复制到主工作区 `.local/devcloud-secrets/` 再删。
- 归档只推该树自己的 origin，不推其他远端（如 mono2 指向公开 GitHub 的 `gh-public`）；推送被拒（如 committer-check）、失败或要上传的提交里扫出密钥，就写进主工作区的本地分支再删。
- 本机推 GitHub 没有 SSH agent（`Permission denied (publickey)`），要走 `gh` 的 https 凭据。
- 停进程用 PID。`pkill -f <模式>` 会匹配到执行它的 shell 自己的命令行，把自己也杀掉。
- 在其他机器或共用生产宿主上复用这套清理（大量删树、全盘遍历、与发布共存）前，先读[设计文档 6.1](../../../docs/DEVCLOUD_STORAGE_DESIGN.md#61-共用生产宿主上的大规模删除2026-12-08opencraft-team)。要点：ext4 上删文件不加 cgroup `io.max` 或过紧的 `MemoryMax`，改用 rename 进回收站加用户态分批慢删；不开无内存上限的高并发 `systemd-run --collect` 遍历；发布锁只读 `/proc/locks`，不试探加锁；远端大目录探针加 `timeout` 并确认没有残留。
- 清理器按恢复契约分工。`/data/system-tmp`、`/var/tmp` 里 14 天没改动的顶层项直接删，里面的 Git 仓库先归档；一直有新运行写入的容器目录（opencraft 本地 smoke）仍由创建任务自己收尾。
- Go/lint 缓存恢复到 `/root/.cache/go-build` 和 `/root/.cache/golangci-lint`。新机器的 Codex 配置与验证见自动化手册第 6 节。
- systemd-tmpfiles 已不再清理 /tmp（`/etc/tmpfiles.d/tmp.conf` 不再按年龄删），破坏闲置 worktree 的原因见[设计文档 3.2](../../../docs/DEVCLOUD_STORAGE_DESIGN.md#32-临时目录)。
- 定时任务以 `bb automation list/show` 为准；Git 树清理的快照、部署与读回见自动化手册第 2 节，仅更新相关任务，不改其他维护任务的快照。
- launcher 用 `git_tree_sweep_bb_cli.py` 解析 `BB_CLI`：BB script 注入优先，缺省由 bb-dev-server.service MainPID 的安装包推导；不回落 PATH 的 bb。绑定失败时不带 `BB_CLI` 照常启动。
