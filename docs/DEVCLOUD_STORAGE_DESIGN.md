# Linux DevCloud 存储设计

本机（Linux DevCloud）存储布局、设计取舍、决策与踩坑记录的唯一设计入口。
本文回答“为什么这样放、为什么这样清、哪些坑已经踩过”；具体到某个路径当前能不能清，
以 [storage-rules](../.claude/skills/devcloud-patrol/references/storage-rules.md) 为唯一规则源；
现行任务、命令、部署和复现步骤见 [DEVCLOUD_AUTOMATION](DEVCLOUD_AUTOMATION.md)。
本文的数字是撰写时实测（2026-11-14），容量与挂载以 `lsblk` / `df` 现场输出为准。

## 1. 目标与底线

### 目标

- 两块盘长期可用，不再回到“可用空间为 0、进程随机 ENOSPC”的状态。当前每日检查的告警线是
  `/` 与 `/data` 普通可用都不少于 150 GiB（见每日检查 prompt）。
- 不影响正在使用的业务、Agent、会话、数据库和正在跑的任务。
- 只清“非近期在用且可恢复”的东西；数据类默认不动，交 owner 决定。
- 在一台新机器上，除密钥外可以按文档复现同一套布局、软链、定时任务和检查。
- 知识和证据留在本仓库；一次性数字留在本机账本，不随仓库传承。

### 底线

owner 2026-11-04 的原话是这套体系的底线：

> 如果是正在用的业务和 Agent 一定不要影响他们使用。这个是底线，我们要清理的那些是没有正在用的。

由这条底线派生出三条硬规则：

1. **进程引用三态**：0 = 没有引用，1 = 有引用，2 = 查不清。2 一律保留；只有 0 才进入删除候选。
2. **数据类不自动删**：会话、凭据、在用数据库、命名卷、备份、迁移副本、唯一私有文件，
   未经 owner 明确批准不自动删除；`retained_volumes` 等显式保留声明优先于任何启发式。
3. **恢复性先于可回收性**：能重新下载/生成，或已经完成远端归档并核验 SHA，才算可恢复；
   目录叫 `cache`、`tmp`、`old` 都不构成证据。

### 范围

本文覆盖宿主机的磁盘布局、缓存、临时目录、Docker、包管理器 store、worktree/clone、
BB 数据与自动化形态。它不覆盖 Mole 产品自身的清理逻辑，也不覆盖服务暴露巡检
（后者见 `$devcloud-patrol` 与 `devcloud-exposure/`）。

## 2. 本机存储布局

### 2.1 盘与挂载

| 设备/挂载 | 容量 | 文件系统 | 角色 | 2026-11-14 实测 |
|---|---:|---|---|---|
| `/dev/vda` → `/dev/vda1` → `/` | 500 GiB | xfs | 系统盘：OS、工具链、`/root` 下大部分状态、`/var/tmp`、根 swap | 272G used / 229G avail / 55% |
| `/dev/vdb` → `/data` | 1000 GB 级，ext4 可用 984 GiB | ext4 | 数据盘：项目源码、Docker、缓存、会话、备份 | 722 GiB used / 222 GiB avail / 77% |
| `/dev/vdb[/system-tmp]` → `/tmp` | 同 `/data` | ext4 bind | 临时目录，物理在数据盘 | 与 `/data/system-tmp` 同一 inode |
| `/var/tmp` | 同 `/` | xfs | 系统盘上的持久临时目录 | 不在数据盘 |
| `/swapfile` | 8 GiB | file | 根盘 swap，当前启用 | `swapon --show` 可见 |
| `/data/swapfile` | 16 GiB | file | 数据盘旧 swap，2026-06-23 停用 | 文件仍在，未自动删 |

两条最容易记错的结论：

- `/` 是 **500 GiB**，不是 1 TiB；`vda` 也只有 500 GiB。历史上曾把控制台扩容或 `vdb`
  的容量误记到 `/`，之后一律以 `lsblk` / `df -B1` 为准。
- `/tmp` 不是系统盘。清空 `/tmp` 腾的是 `/data`；真正腾系统盘的是 `/var/tmp`、`/root`、
  `/var` 和 Docker 的根盘残留。`findmnt /tmp`、`stat -c '%d %i' /tmp /data/system-tmp`
  可以在一秒内证明这一点。

### 2.2 数据放在哪里

| 位置 | 内容 | 为什么在这里 | 清理/恢复 |
|---|---|---|---|
| `/root/.cache`（除两个共享缓存） | 浏览器、Playwright、工具缓存 | 2026-11-14 从 `/data/cache-migrated` 迁回；系统盘已有空间 | 可重建；不自动整目录清 |
| `/root/.cache/go-build`、`/root/.cache/golangci-lint` | 全机共享 Go/lint 缓存 | 系统盘真实目录，见 3.1 | 只由 `go_cache_trim.py` 按 24h 修剪 |
| `/root/.npm` | npm 的 `_cacache`、`_npx`、`_logs` | 2026-11-14 迁回系统盘；`_npx`/`_logs` 可能被在跑的 `npm exec` 持有 | `_cacache` 可重建但不自动清；不整目录删 |
| `/root/go/pkg/mod` → `/data/root-dev-cache/go-pkg-mod` | Go module cache | 体积大、跨项目共享、重下载成本高 | 只有 owner 批准的 `go clean -modcache` |
| `/data/.pnpm-store` | 共享 pnpm store，内含 v3/v10/v11 | 版本化 store 体积大、跨项目共享 | 每周日 05:30 逐版本 `pnpm store prune`；见 3.4 |
| `/data/docker/lib` | Docker data-root（overlay2、volumes、buildkit） | 数据盘容量大；日志走 journald | 只用 Docker owner 命令；见 3.3 |
| `/data/code` | 主 checkout、`*-worktrees` 附加 worktree | 这里是工作负载本身 | 按「Git 树清理」判定；见 3.5 |
| `/data/codex` | Codex home、sessions、worktrees、backups | 会话数据，体积大，不能当缓存 | 不自动删；备份待 owner 决策 |
| `/data/bb-data` | BB `thread-storage` | BB 的线程产物，`/root/.bb/thread-storage` 软链到这里 | 线程目录按 BB/线程状态处理 |
| `/root/.bb` | BB 主库 `bb.db`、artifacts、插件状态 | 系统盘上的 BB 自有数据 | 不自动删；升级备份按 3.6 处理 |
| `/data/artifacts`、`/data/backups`、`/data/bb-backups`、`/data/bb-archives` | 产物与备份 | 数据类，可能含唯一副本 | 不自动删；owner 决策 |
| `/data/root-storage-20260912` | 2026-09-12 迁到数据盘的 13 个目录的剩余部分 | 早期系统盘只有 100 GiB 时的迁移目标 | 现存 `.acpx/sessions`、`.cursor`、`.local` 等会话/状态；不按日期清 |
| `/data/root-migrated` | Cursor/BB 部署检查点等 | 同上 | 增长计量拆为 Cursor provider sessions 与 deployment checkpoints；Cursor SDK 会话按 14 天策略清理，BB 部署检查点按部署保留策略处理 |
| `/data/system-tmp` | `/tmp` 的物理目录 | 数据盘承接临时写入 | 每天 03:00 按「Git 树清理」处理；见 3.5 |
| `/data/ops`、`/data/output`、`/data/metrics`、`/data/tools` | 运维产物、任务输出、账本、不可变快照 | 运行证据与部署物 | 各自保留策略；不是通用缓存 |
| `/data/itfs` | ITFS FUSE 缓存与运行数据 | 长期服务，承载 Codex CLI 与凭据 | 全部保留；见 storage-rules「已知来源指纹」 |
| `/data/swapfile` | 停用的 16 GiB 数据盘 swap | 历史遗留，`swapoff` 会拖慢关机 | 待 owner 决策；当前不自动删 |

`/data/cache-migrated` 已于 2026-11-14 删除，不再存在。`/data/root-dev-cache` 现在只剩
`go-pkg-mod`。`/data/root-storage-20260912` 是 13 项原路径的正式后端，混合会话、工具链和缓存；不能整棵清理。

### 2.3 为什么是这个形状

- 2026-10-10 之前系统盘只有约 100 GiB，大量缓存和工具目录被软链到 `/data`；同日在线扩容到
  500 GiB。2026-11-14 owner 批准把可重建的缓存/工具目录搬回系统盘，共 11 项：`.nvm/.cache`、
  `.pyenv/cache`、`.codenexus/cache`、`.rustup`、`.cursor-server`、`.kiro-server`、
  `.codebuddy-server-cn`、`.pulumi`、`.chromium-browser-snapshots`、`.cache`（排除 `go-build`）、
  `.npm`。首轮迁回 9 项；`/root/.cache` 与 `/root/.npm` 因浏览器和 Vite 持有引用，第二轮重启
  进程后迁回。迁回后 `/data` 可用空间明显回升，系统盘仍有充足余量。
- 仍留在 `/data` 的东西分三类：**会话/数据**（codex、cursor、bb-data、backups、数据库）、
  **大而共享的缓存**（Go module、pnpm、Docker、共享 Go/lint）、**工作负载本体**（code）。它们
  不是“懒得搬”，而是搬回去会碰到活跃进程、需要停写窗口，或会把数据盘的问题变成系统盘的问题。
- 系统盘放“系统 + 工具链 + 可重建缓存”，数据盘放“工作负载 + 大数据 + 会话/备份”。这个分工
  比“所有东西都塞数据盘”更稳：系统盘满会直接影响登录、包管理和 Agent 启动；数据盘满主要影响
  项目和缓存，二者故障面不同。

### 2.4 计量规则

- `df -B1` / `lsblk` 是容量与挂载的唯一事实源；`du` 只用于归因和找候选。
- `/data` 的 inode 用量是千万级（历史口径约 2900 万；2026-11-14 `df -i` 实测 19.5M used /
  65.5M total）。无论哪个量级，单线程 `du` 都会跑十几分钟并被超时打断；按顶层目录并行测，
  输出写到 `/var/tmp`，不要写到 `/tmp`（那会把测量结果又写回数据盘）。
- `du -x` 不跟随软链。共享缓存、`/root/go/pkg/mod`、`~/.codex` 这类入口必须先
  `readlink -f` 或 `du -sL`，否则会把软链本身当成几十字节。
- 一次扫描只报“候选”或只报“总量”都会误导：必须同时给总量与候选；超时、权限错误、
  扫描不完整一律记“未测”，不能记 0。2026-11-14 曾出现 `/tmp` 体量很大但测量超时，
  报告里只剩候选 0 的教训。协调线程提到过漏看 196 GiB；本机账本里找不到这个数字
  （唯一的 196 是 `/var/log/cron` 的 196 MiB），因此只把它当作“测量超时会漏看”的案例，
  不当作已核实容量。
- 管道会掩盖退出码：`timeout ... du | sort | head` 的 `$?` 是最后一个命令的 0，不是 `du`
  的 124。每个目录单独记 rc 和耗时；不完整扫描不参与总量，也不喂给删除计划。
- “0 字节”可能只是错误/超时的哨兵值：深度盘点曾把 `/data/docker`、`/data/codex` 等报成 0，
  有界 `du` 补测后是 95/33/33/12 GB。看到 0 先重测并标注 unknown，不要拿它和 `df` 对账。
- `du` 逐目录相加会重复计算硬链接和共享层；`df` 的净变化又包含并发写入。回收量以执行前后
  `df` 为准，同时把对象实占、镜像显示大小、df 净变分列，不把三者混成一个“已释放”数字。
  使用率也要写清分母：`used/(used+avail)` 会排除 ext4 保留块，和 `used/total` 能差几个百分点。

常用只读入口（都不会删除）：

```bash
./mo devcloud
./mo devcloud --json
./mo status --json
./mo analyze --json /data
```

任何清理动作都要另配 dry-run、owner/进程检查、精确路径证明和可恢复策略；上面的命令本身
只用于发现和取证。

## 3. 关键设计

### 3.1 共享 Go/lint 缓存

本机 Go 构建与 golangci-lint 缓存分别位于系统盘的真实目录
`/root/.cache/go-build` 和 `/root/.cache/golangci-lint`，供各项目共享。

早期 BB 只下发工作区、`TMPDIR`、Git 目录和 thread-storage 等可写根，lightspace 曾将两处缓存
软链至 thread-storage 的 `.shared-cache`。从本机部署的 BB `fork-v0.49.0-20261122.1` 起，
`provider-codex` 的 `readCodexWorkspaceWriteRoots` 读取实际 `CODEX_HOME/config.toml`，
将 `sandbox_workspace_write.writable_roots` 合并到 BB 下发的沙箱根。两个标准目录可以直接写入。

**维护**

- 每小时第 37 分，`go_cache_trim.py --execute --quiet`。
- 根路径取 `go env GOCACHE` 的 realpath，lint 根取 `readlink -f /root/.cache/golangci-lint`；
  不假设物理路径固定在某个日期目录。
- 只删名字匹配 `^[0-9a-f]{64}-[ad]$` 的普通文件，且 mtime 超过 24 小时；目录、README、
  `trim.txt`、`testexpire.txt`、fuzz、符号链接都不动。
- 修剪前核对 README 首行：Go 是 `This directory holds cached build artifacts from the Go build system.`，
  lint 是 `This directory holds cached build artifacts from golangci-lint.`；不符就不删并报错。
- Go 只会在条目被使用且 mtime 超过 1 小时时刷新 mtime（`cmd/go/internal/cache` 的
  `mtimeInterval`）。因此 24 小时门槛不会误删日内或隔夜还会复用的条目；2 小时会太激进，
  5 天则会让冷条目长期占盘。
- 每日 DSH 检查标准路径及真实目录，核对各缓存不超过 100 GiB 且无超过 1520 分钟的 `*-[ad]` 文件。
  增长计量从 `/root/.cache` 的同一遍历取得两项，水位刹车按系统盘水位派发 Go 缓存修剪。

新机器配置见 [DEVCLOUD_AUTOMATION](DEVCLOUD_AUTOMATION.md) 第 6 节。

### 3.2 临时目录

- `/tmp` 是 `/data/system-tmp` 的 bind，清它只腾数据盘；`/var/tmp` 在系统盘。
- systemd-tmpfiles 自 2026-11-04 起不再按年龄清 `/tmp`：`/etc/tmpfiles.d/tmp.conf` 为
  `q /tmp 0700 root root -`（age 列为 `-`）。原来的按文件 3 天删除曾把闲置 worktree 里
  已跟踪的文件删掉（32 个 `/tmp` worktree 中 7 个受损），遇到孤立 FIFO 还会卡死，
  导致 tmpfiles 清理停过 4 天 20 小时。
- `/data/system-tmp` 与 `/var/tmp` 不存长期的东西：每天 03:00 的 `devcloud_sweep.py` 按顶层项删除 14 天没改动的，里面的 Git 仓库先归档；
  不看进程，只留 `systemd-private-*`（owner 2026-12-22）。按整项判断，不会像逐文件清理那样弄坏还在改的 worktree。要长期保留的东西不要放 tmp。

### 3.3 Docker

- data root 是 `/data/docker/lib`；日志驱动是 `journald`，所以没有“Docker 日志文件”可以按
  路径删，日志归 journald 管。
- `overlay2` 不是按路径的清理目标：它会对挂载层双重计数；只使用 Docker 自己的 metadata
  和 owner 命令，绝不递归删目录。
- 每小时第 7 分，`docker_leftovers.py --execute --quiet`：
  - 满 1 小时的匿名测试 DB 卷：无任何容器引用、64 位十六进制名称、仅
    `com.docker.volume.anonymous` 标签、内容是 MySQL/PostgreSQL 数据目录或空；
  - 满 24 小时的悬空镜像；
  - 旧提交/版本批次 Created >24h 且无任何容器引用的标签；保留同仓库最新整批和固定别名；
  - 14 天没用的镜像（不看标签，回滚镜像除外）和停了 14 天的容器（数据卷留着）；
  - BuildKit：既有 `until=72h`，再用 `--max-used-space 10000000000`（旧 BuildKit 不支持时改用
    `--keep-storage 10000000000`）限总量，执行后复测，超限或未测报警；
  - `mole.protect=true` / `devcloud.protect=true` 一律保留；`retained_volumes` 优先于一切；
  - 在 fork-maintenance 的 `run.lock` 上最多重试 60 秒；拿不到锁明确报告未执行，不绕锁。
- `docker system df` 在本机约 29 秒，每轮最多取一次并复用，不在循环里重复调用。
- 镜像不记录 last-used，`Created` 不是“最后使用”。报告只写实际取得的年龄/引用证据；
  镜像大小含共享层，不能逐个相加当可回收字节。回收量以 `df` 为准。
- 卷的规则比镜像更严：命名卷、compose 卷、任何被容器（含 stopped/created）引用的卷、
  retained 卷都不在自动范围；匿名卷也必须先证明“容器已删、没有程序能挂回去”。

**生产端边界（以 lightspace 为例）**：各项目只清自己的产物，不做全机清理。lightspace 的
`scripts/dev_machine_cleanup.py` 每天只处理它自己的 `/tmp` Go/lint/pnpm 缓存、源码副本、
Python venv 和工具副本，条件是结构可判定、归属明确、无进程占用、未被文档引用且最新 mtime
满 24 小时；归属不明只列出。它的 `scripts/cicd_watch.sh` 只用 `du -sL` 观测共享 go-build
是否超过 60 GiB，不执行删除。2026-11-04 之前的全机 `go clean -cache` 和 Docker prune 已从
lightspace 侧收窄；全机共享资源统一由本仓的 `go_cache_trim.py`、`docker_leftovers.py` 维护。

### 3.4 包管理器 store

- `/data/.pnpm-store` 是共享 store 根，里面按格式分版本目录：
  **v3 = pnpm 9，v10 = pnpm 10，v11 = pnpm 12**。当前项目 `pnpm store path` 返回
  `/data/.pnpm-store/v11`。
- 每周日 05:30，`pnpm_store_prune.py --execute --quiet`：
  - 工作目录固定 `/data/code/mole-linux`，PATH 用已安装 pnpm 的 Node 24.22.1；
  - 先用 `pnpm store path` 取共同根，再逐个存在的版本目录执行对应 pnpm 的
    `--store-dir /data/.pnpm-store store prune`；
  - 不能把 `vN` 目录本身当 store 根；每个版本先核 `--version` 和显式根下的 `store path`
    精确匹配；工具不可得或格式未知就跳过并记原因；
  - 只有可能写 store 的 pnpm 子命令才阻塞（install/ci/add/update/remove/fetch/import/dlx/
    create/pipeline/rebuild/store 等及已核实别名）；`npm exec vite`、`npx`、`pnpm run/exec`
    不阻塞；`/proc` 未知仍跳过。
- pnpm 的 `store prune` 没有 dry-run；预演只能报当前 store 大小，不能推算出“可回收量”。
  执行后以前后 `du` 和 `df` 分别记账，不把整个 store 大小当收益。
- npm 不自动清。`/root/.npm` 根里的 `_npx`、`_logs` 可能被正在跑的 `npm exec vite` 持有；
  只允许在明确 owner 命令下处理 `_cacache`，不整目录删。
- Go module cache 在 `/data/root-dev-cache/go-pkg-mod`，由 `/root/go/pkg/mod` 软链访问；
  它不参与自动修剪。重下载成本和“删了还能再下”是两件事，只有 owner 批准的
  `go clean -modcache` 才动。

### 3.5 Git 树

Git 仓库（clone 与 linked worktree）由 `devcloud_sweep.py` 按 owner 2026-12-22 确认的流程逐个处理：
14 天内有改动、有进程或有线程在里面活动就不动（线程只看工作目录和最后活动时间，来源目前是 BB；没有 BB 也照常判断）；
gitleaks 认出的密钥文件先复制到主工作区 `.local`；
进了 origin 默认分支（实时核对）的删除；其余提交成 `devcloud-archive/` 分支推到 origin，
没权限就推到 owner 的 GitHub fork；没有 origin、都不收或要上传的提交里扫出密钥，就写进主工作区本地分支，然后删除。
网络等临时失败的留到下一轮；没有任何去处的写进每日报告由 owner 决定。
submodule 从最里层开始同样处理，有一个存不下就整棵保留。tmp 之外不是 Git 仓库的目录不删；tmp 见 3.2。方案原文与 owner 决策见
[Git 树清理 Spec](DEVCLOUD_GIT_SWEEP_SPEC.md)，规则全文见
[storage-rules「Git 树清理」](../.claude/skills/devcloud-patrol/references/storage-rules.md#git-树清理)，
任务与部署见 [DEVCLOUD_AUTOMATION](DEVCLOUD_AUTOMATION.md)。

### 3.6 BB 环境与 BB 自有数据

- `/root/.bb` 在系统盘，放 `bb.db`（2026-11-14 约 12.7 GB）、artifacts、插件和部署检查点；
  `/root/.bb/thread-storage` 软链到 `/data/bb-data/thread-storage`，放线程产物和共享缓存。
  BB 自有数据（主库、artifacts）不在自动清理范围。
- 存储清理器不删除 BB 环境；线程 14 天内有活动的工作目录按「Git 树清理」视为在用（是否归档、是否运行不看）。
  BB 本身的环境生命周期仍由 BB 管理，不由存储清理器代管。
- 升级备份：`/data/bb-data/thread-storage/<thread>/upgrade-*` 只有在新版本稳定、owner 同意、
  且 `who-uses` 无引用、最新 mtime 早于升级窗口时才删。2026-11-14 已删 0.47 的
  `upgrade-047`（约 11 GiB）；0.49 的 `upgrade-049` 等新版稳定后按一次性提醒处理。

### 3.7 自动化形态

- 维护脚本任务跑在 `/data/tools/devcloud-storage-upkeep/releases/<sha16>/` 的不可变快照里，
  不是仓库工作区。目录名是 `manifest.json` 规范化内容 sha256 的前 16 位；文件 `0444`，
  目录 `0555`；用 `python3 -I` 运行（任务里是 `/root/.pyenv/versions/3.12.12/bin/python3`），
  不生成 `.pyc`。改仓库不会影响正在跑的任务，
  必须显式发布会话：新快照 → 复算 manifest → `--help` 验证 → 改 BB 命令 → 回读。
- `--quiet` 在“没有实际动作且没有命令失败”时保持安静，BB 记为 `skipped`；`skipped` 是正常
  无事，不是失败。每日 DSH 检查只看 `trigger=schedule` 的运行，`manual` 测试不算周期成功。
- 2026-11-05 起存储自动化统一为一套；重叠的旧任务（每周系统盘复盘、每周 DB 巡检、
  独立清理检查、fork-maintenance 09:00 闲置工作区清理）已退役。systemd 定时器不并入这套
  体系，继续由生产端自己维护（见自动化文档）。
- 锁竞争是正常状态：Docker 使用 fork-maintenance 的 `run.lock`，Git 树清理以 systemd 单元 `devcloud-sweep.service` 单实例运行，拿不到就静默
  跳过；跳过不等于清理有效，但也不创建诊断会话、不重试、不把锁竞争当故障。

## 4. 设计原则

- **先取证，再分类，再预览，最后只执行一个 owner 批准的动作。** 这是 Mole 的工作流，
  也是本机所有清理器的共同形状。
- **按恢复契约分类，不按目录名分类。** 可重新生成、可重新下载、已完成远端归档，才是
  可恢复；`cache`/`tmp`/`old` 只是名字。
- **owner 命令优先于递归删除。** `pnpm store prune`、`go clean -modcache`、`docker image rm`、
  `git worktree remove` 都是 owner 命令；路径级 `rm -rf` 不是。
- **未知即保留。** 进程引用、挂载、权限、扫描超时、BB 查询失败，任何一项查不清都保留。
- **系统目录和内核接口不是清理目标。** 不把 `/proc`、`/sys`、`/dev` 当作可清理目录
  （`/proc` 只用于进程引用探针），也不按路径删活动容器的挂载层；Docker 只走 owner 命令。
- **高风险数据只报告。** 数据库 binlog、PostgreSQL/MySQL 数据、Qdrant/MinIO、活动容器和
  源码依赖默认高风险，只列给 owner，不直接清理。
- **总量与候选同时报，未测不是 0。** 只报候选 0 会制造“没有空间可清”的假象。
- **共享资源集中维护，项目只清自己的产物。** 全机 Go/lint 缓存、Docker、pnpm store 由本仓
  统一维护；各项目不要自行做全机 `go clean -cache` 或 `docker prune`。
- **先修生产端，再清存量。** 每小时写十几 GiB 的流程不修，清理永远追不上。
- **不可变发布。** 定时任务不直接跑共享工作区；新脚本先做快照、清单、权限和真实预览。
- **一份规则只写一处。** 设计写“为什么”，storage-rules 写“能不能清”，自动化文档写
  “怎么跑/怎么复现”，skill 写“操作流程”。
- **不在仓库里放密钥。** 代理、token、凭据只在本机配置文件；文档不引用其值。

## 5. 决策记录

| 日期 | 决定 | 原因 |
|---|---|---|
| 2026-08-25 | 一次性测量留在本机账本，长期规则只留可复用条款 | 避免把某天的容量、路径、命令当成永久规则 |
| 2026-09-01 | 确认 `/tmp` 是 `/data/system-tmp` 的 bind | 清 `/tmp` 腾数据盘，不是系统盘 |
| 2026-09-12 | 系统盘低于 70% 的一次性迁移：13 个目录软链到 `/data`，写入路由做 20 项验收 | 当时 `/` 只有约 100 GiB，必须先保系统盘 |
| 2026-09-17 | 数据库卷按显式模式/retained 声明管理；不产出 HTML 报告 | 匿名/年龄不能证明唯一真源；证据用 JSON/Markdown |
| 2026-10-10 | 在线把根分区扩到 500 GiB；Cursor/BB 检查点迁到 `/data` | 控制台扩容后分区未扩；系统盘 100% 影响服务 |
| 2026-11-03 | owner 长期授权“所有不是近期在用、可恢复的东西都能清理”，按 72h/引用/恢复校验执行 | 空间告急，需要可复用的授权边界而不是逐项请示 |
| 2026-11-04 | 建立 `$devcloud-storage-upkeep`；Go 缓存按小时修剪；停用 tmpfiles 的 `/tmp` 年龄规则 | 增长源是缓存/卷/worktree，旧规则追不上；tmpfiles 会删坏 worktree |
| 2026-11-05 | 存储自动化统一为一套，退役 4 个重叠任务 | 同一件事只留一个执行器，避免互相抢锁和口径分裂 |
| 2026-11-14 | Go/lint 修剪年龄从 2h 调到 24h | 保留日内/隔夜复用 |
| 2026-11-14 | 11 个缓存/工具目录从 `/data` 迁回系统盘；保留会话、数据和大共享缓存 | 系统盘已扩容；`/data` 仍是工作负载盘，不能继续吞缓存 |
| 2026-11-14 | pnpm 按 v3/v10/v11 逐版本 prune；共享 lint 缓存纳入同一 24h 规则 | 当前 pnpm 不会清旧版本 store；lint 和 Go 共用同一套缓存边界 |
| 2026-11-14 | 本设计文档取代旧根目录设计文档 | 旧文按日期堆叠，过时小节多；设计、决策、教训需要单一入口 |
| 2026-11-25 | BB 的 Codex `writable_roots` 已上线，Go/lint 缓存迁回标准路径 | provider 合并每个 Codex home 的两个可写根，缓存可在系统盘重建 |
| 2026-11-25 | BB 部署检查点保留当前成功部署和上一次成功部署，较旧且无引用的检查点可清理。BB 线程闲置 30 天后自动归档（`archiveAfterDays=30`、`deleteAfterDays=null`、`deleteStorageOnArchive=false`） | 保留回滚所需的两次部署资料，缩短闲置线程积压时间。线程自动删除关闭，归档时保留线程存储 |
| 2026-12-21 | Git 树与 tmp 由 `devcloud_sweep.py` 按一条规则处理：在用保留，不在用的已合并删、未合并推 origin 后删、无 origin 删 | 判据少、可审、可测；恢复性由 Git 和 origin 证明 |
| 2026-11-25 | Cursor 会话清理覆盖 ACP `checkpoints/` 中的按 agent 共享归档 | 归档服务于历史分叉，存放在 SDK 目录之外。按 ACP 历史与 SQLite 内容核对归属，等源 SDK 会话退役、归档满 14 天并取得 SQLite 排他锁后再清理。报告另列归档候选和删除情况 |

## 6. 经验教训

| 现象 | 原因 | 规则或防护 | 落点 |
|---|---|---|---|
| `/data` 99.8%，可见目录只有约 20 GB | Docker overlay2/挂载层重复计数，`du` 又超时 | 账面与可见差额单列；只用 Docker metadata/owner 命令；超时记未测 | storage-rules「对账」；`bin/devcloud.py` |
| 以为清 `/tmp` 能救系统盘 | `/tmp` 是 `/data/system-tmp` 的 bind | 先 `findmnt`/`stat` 证明设备；`/tmp` 记数据盘，`/var/tmp` 记系统盘 | 本文件 2.1 |
| 单线程 `du /data` 十几分钟超时 | 千万级 inode，目录树大 | 顶层并行、输出到 `/var/tmp`、单树超时；不拿半成品做删除计划 | `$devcloud-storage-upkeep`「找增长源」 |
| 报告候选 0 就以为没空间可清 | 只量候选、超时当 0 | 同时报总量与候选；未知/超时明确写“未测” | 本文件 2.4；每日检查第 2 项 |
| `du` 对 `/root/.cache` 只报 27 B | 入口是软链，`du -x` 不跟随 | `readlink -f` 或 `du -sL`；共享缓存物理在 `/data` | `go_cache_trim.py`；本文件 3.1 |
| `who-uses` 并发扫描出现“自己被引用” | 并行探针的 `argv` 互相匹配 | 串行执行；正向命中保留，负向结论仍要复核 | storage-rules「Python 站点包」；ledger 2026-09-16 |
| `/tmp` 别名探针返回 unknown | bind alias 不能按原路径解析挂载 | 传物理路径 `/data/system-tmp/...`，或先 samefile 转换 | `who-uses` |
| tmpfiles 删掉闲置 worktree 的已跟踪文件 | 按文件年龄删除，不理解 Git 树 | `/etc/tmpfiles.d/tmp.conf` 的 `/tmp` age 改为 `-` | `tmp.conf`；本文件 3.2 |
| tmpfiles 卡在孤立 FIFO 上数天 | 逐文件删除遇到特殊文件 | 不恢复 tmpfiles 的 `/tmp` 年龄规则 | `tmp.conf`；本文件 3.2 |
| Go 缓存每小时涨十几 GiB，`go clean` 后又涨 | 缓存键含源码目录；lightspace 每任务复制到新 `/var/tmp` 路径，永不命中 | 生产端在原 worktree 跑或复用二进制/加 `-trimpath`；本仓只按 24h 修剪 | storage-rules「已知来源指纹」；`go_cache_trim.py` |
| 2 小时修剪误伤日内复用 | Go 只在条目使用且 mtime >1h 时刷新 | 24 小时门槛；README/哈希文件/桶规则 | storage-rules「owner 2026-11-04」；`test_recent_go_cache_entries_are_kept` |
| 构建中 `go clean -cache` 返回 rc=1，42.5 GiB 被重置 | 清缓存与活跃构建竞争 | 不做整库 reset；只删冷条目，构建中不执行 | ledger 2026-11-04；`go_cache_trim.py` |
| 匿名 MySQL 卷每天新增上百个 | `docker rm -f` 不带 `-v`，显式 rm 不清匿名卷 | 生产端改 `-v` 或 `--tmpfs`；本仓按 1h/无引用/内容特征清 | storage-rules「匿名测试 DB 卷满 1 小时即清」；`docker_leftovers.py` |
| 镜像/卷大小相加远大于实际释放 | 共享层、硬链接、overlay 重复计数 | 只报非独占口径；回收量看 `df` | storage-rules「Docker」；`docker_leftovers.py` |
| Docker 每小时均 skipped，缓存超过10GB | 与 repair-queue 同时抢锁，非阻塞立即跳过且 quiet 无输出，实际没有跑 prune | 等锁最多60秒；超时明确输出；execute 后复测10GB，超限/未测报警；不能把正常退出当成清理有效 | `docker_leftovers.py`；每日检查 |
| BuildKit 14 天规则只回收 130 B | `until` 按 last-used，条目都在窗口内 | 这是正常结论；不为凑数放宽门槛或改用创建时间 | storage-rules「Docker」；`docker_leftovers.py` |
| 旧标签镜像被误当“很久没用” | 镜像不记录 last-used，`Created` 不是使用时间 | 2026-11-28 改为旧提交/版本批次 >24h + 无引用；保留最新整批/固定别名/保护标签 | storage-rules「2026-11-28 owner 修订：带提交/版本标签的镜像按构建批次保留」；`docker_leftovers.py` |
| 删 worktree 可能丢唯一 `.env` | `git status` 不显示 ignored 文件 | gitleaks 认出、尚未进 Git 历史（新增、修改或被忽略）的密钥文件先复制到主工作区 `.local/devcloud-secrets/`，不进任何分支；要上传的提交里扫出密钥就只存本地分支 | storage-rules「Git 树清理」 |
| 删 worktree 后 BB 子线程无法继续对话 | BB 子线程绑定 worktree 目录；目录删除后 resume 请求全部失败 | 线程 14 天内有活动的工作目录即在用，不删；14 天没动静的，已合并的删，其余先存归档分支再删，没有去处的进日报 | storage-rules「Git 树清理」 |
| 首版清理差点删错树、丢暂存内容 | 删除目标取自 gitdir 反向登记而未核对；归档用 `git add -A` 覆盖了暂存区；本地远程跟踪引用过期仍判已合并 | 删除前核对登记指回自身、内容与保存时一致；暂存区作父提交保存；已合并只认实时 origin 默认分支；容器挂载的树算在用 | [Git 树清理 Spec](DEVCLOUD_GIT_SWEEP_SPEC.md) |
| 单棵树核对都过了，删掉它仍会弄坏另一棵被保留的树 | 主仓的 worktree 登记被标为 prunable（反向登记指向别处），可那棵 worktree 还在；另一个 clone 通过 alternates 借用它的对象库 | 主仓按磁盘上 worktree 自己的 `.git` 认；被借用对象库的 clone 不动，借用方处理掉后再判 | [Git 树清理 Spec](DEVCLOUD_GIT_SWEEP_SPEC.md) 5.2 |
| 稀疏检出被当成几万个未提交删除 | 按内容比较用的临时 index 没有 skip-worktree 标记 | 不在磁盘上的 skip-worktree 项保留标记；稀疏范围外新写的文件用 `git add --sparse` 照样归档 | [Git 树清理 Spec](DEVCLOUD_GIT_SWEEP_SPEC.md) 5.2 |
| Codex 沙箱写不了 `~/.cache/go-build` | 可写根不含缓存目录（只有工作区、TMPDIR、Git 目录和 thread-storage） | 为当前 Codex home 配置标准缓存路径的 `writable_roots` | 本文件 3.1；`go_cache_trim.py`；BB `runtimeWorkspaceWriteRoots` |
| 当前 pnpm 清不到旧版本 store | v3/v10/v11 是不同格式 | 按版本用 pnpm 9/10/12；显式共同根；版本不可得跳过 | storage-rules「pnpm store 每周日 05:30 owner prune」；`pnpm_store_prune.py` |
| `npm exec vite` 被当成包安装阻塞 | 它不是 pnpm store 写入命令 | 只拦 pnpm 写 store 子命令；npm/npx/vite/pnpm run 不拦 | `pnpm_store_prune.py`；`test_pnpm_only_store_writers_block` |
| 清理任务显示 `succeeded` 但从未跑过 | 只看单个状态字段，runCount 仍为 0 | 只认 schedule 触发的运行和真实报告；`skipped` 也记录 | 每日检查 prompt |
| 清理后 `df` 没降甚至上升 | 并发写入/其他任务同时清理 | 分列对象实占、df 净变；不把 df 差全归本轮 | storage-rules「盘点的计量与只读要求」；ledger 多次 |
| 硬链接/共享 inode 让逐目录求和失真 | pnpm/node_modules/缓存共享块 | 按同一文件系统 `df` 记回收；扫描时按 inode 去重 | storage-rules「盘点的计量与只读要求」 |
| 只读 `git status` 刷新了 index，伪造“近期活动” | 默认会刷新 stat cache | `GIT_OPTIONAL_LOCKS=0` 或 `git --no-optional-locks` | storage-rules「盘点的计量与只读要求」；ledger 2026-11-03 |
| 迁移缓存时 `who-uses` 发现 Chrome/Vite 持有引用 | 浏览器/前端服务映射了旧缓存文件 | 先串行 `who-uses`；有引用就停或重启；两次 rsync + 原子 mv；再复核 | 本文件 2.3 / 3.1；ledger 2026-11-14 |
| BB 环境/线程列表只读到首页，漏掉未归档线程的保护 | BB 0.51 列表有默认页长 | 线程清单分页读全；BB 只作辅助来源，读不全时照常按 14 天改动和进程判断，不再整轮中止 | storage-rules「Git 树清理」 |
| 系统盘扩容后仍按旧的 100 GiB 布局思考 | 控制台扩容与分区扩容是两步 | 每次先 `lsblk`/`df`；分区/文件系统都扩了才算 | 本文件 2.1；ledger 2026-10-10 |
| 把 `/data/swapfile` 当活跃 swap | 它 2026-06-23 已停用，根 swap 是 `/swapfile` | `swapon --show`/fstab 证明；停用文件待 owner 决策，不自动删 | 本文件 2.1；ledger 2026-09-12 |
| DB 卷看起来“没人用” | 容器已删但匿名卷仍含数据；`pg_snapshots` 不是备份 | 匿名卷按 1h/无引用/内容；命名/retained 不动；`pg_snapshots` 不作恢复证据 | storage-rules「数据库卷」；`docker_leftovers.py` |
| ITFS 被当成普通残留 | 它是 systemd 管理的长期服务，承载 Codex 凭据 | 全部保留，不再逐轮询问 | storage-rules「已知来源指纹」 |
| Docker 日志找不到可轮转文件 | 日志驱动是 journald | 用 journald 管理；不按路径截断 | `/etc/docker/daemon.json`；本文件 3.3 |
| 管道超时却报成功 | `timeout du` 接管道后，rc 是最后一个命令的 0 | 每段单独记 rc；不完整扫描不参与总量 | `$devcloud-storage-upkeep`「找增长源」；本文件 2.4 |
| 深度盘点把大目录报成 0 | 错误/超时路径返回 0 哨兵；小写 `kB` 没被解析 | 0 先重测并标 unknown；不拿 0 与 `df` 对账 | `bin/devcloud.py`；本文件 2.4 |
| `/tmp` 在一个会话里 0 项，另一个会话 12 万项 | `/tmp` 是 bind，且可能有会话私有 tmpfs；`findmnt -T` 只显示最上层 | 用 `/proc/self/mountinfo` 还原真实挂载，测 bind 源，`who-uses` 传物理路径 | `who-uses`；ledger 2026-09-14/15 |
| `/tmp/.X11-unix` 被第一次执行删掉 | 已绑定 socket 在 `/proc/fd` 只暴露 inode，路径探针证明不了“无人用” | 当时改为不动；owner 2026-12-22 定为 tmp 一律按 14 天硬清，socket 不再例外 | storage-rules「Git 树清理」；ledger 2026-09-01 |
| dangling 镜像漏数 7 个，删除前复查形同虚设 | `repo==<none>` 不是 dangling；`sha256:<hex>` 与裸 hex 比较永远不命中 | dangling 用 tag 判定；复查统一 ID 形式；查询失败 fail closed | `docker_leftovers.py`；ledger 2026-09-17 |
| Docker 的 GB 与系统 GiB 对不上 | Docker 用十进制 GB，账本用 GiB；镜像/层还共享 | 分列 Docker 自报、对象实占、df 净变；不逐项相加 | storage-rules「Docker」；`docker_leftovers.py` |
| 镜像年龄差 8 小时被误判到期 | 把 UTC `Z` 当本地时间解析 | 带时区解析；门限按绝对时间算，不按日期字符串 | `docker_leftovers.py`；ledger 2026-09-20 |
| `git worktree list` 看不到 `/tmp` 的独立 clone | 它只枚举已登记 worktree，不枚举普通 clone | 两盘发现所有含 `.git` 的目录；不把登记清单当全部 | storage-rules「Git 树清理」 |
| 配置写的路径与实际写入路径不同 | 配置是声明，运行时的 fd/cwd 才是事实 | 用 `/proc` fd/cwd、`du` 设备号和 `df` 证明实际落盘；不按配置路径删除 | `who-uses`；ledger 2026-10-04 gitcrawl |
| 保留声明中的对象仍可能消失 | retained 是“不自动删”，不是监控；外部删除不会通知 | 每轮重新核对 retained ID；消失也要记录，不假定是自己的清理 | storage-rules「数据库卷」；ledger 2026-11-01 |
| 同一目录不同轮次的“使用率”不可比 | 分母是否含 ext4 保留块不同；扩容后总量也变了 | 固定写 `used/total` 或 `used/(used+avail)`；跨扩容不直接比百分比 | 本文件 2.4 |

**没有写成规则的未核实项**：这些只留在本机账本，作为调查线索，不当作容量结论或删除授权。

- 协调线程提到的 `/tmp` 196 GiB 漏看数字在本机账本里找不到对应测量行；本文只把它当作
  “超时不能当 0”的案例，不引用为已核实容量。
- `local-data-modes.json` 里退役库的 `delete_after` 删方写作 `auto_nxymfdcsy5c`，但该 ID
  不在当前 automation list 中，无法从实时配置核实；到期对象仍按 owner 指派处理。
- ITFS 的 retained 匿名卷 `37ad2a2e…` 在 2026-11-01 已不存在，账本未记录删除方；
  “retained”是保护声明，不是存活监控，每轮仍要重新核对对象是否还在。
- `/data` 在 2026-10-11/12 的总量增长有 dmesg 的 vdb/EXT4 resize 证据，但执行方未记录；
  跨这次扩容的 `used%` 不可直接比较。
- 旧账本对 pnpm 11/12 与 v11 的对应关系有过不一致记录；现行映射以
  `pnpm_store_prune.py` 的 `STORE_MAJORS`（9→v3、10→v10、12→v11）为准。
- 账本日期混用 UTC 与 `+0800`；跨日比较必须带显式偏移，不能按“同一天”字符串直接比。

### 6.1 共用生产宿主上的大规模删除（2026-12-08，opencraft-team）

在 Join LightVela 宿主（31T ext4 `/data`、约 12.8 亿 inode、7000 多棵 mono2 linked worktree、`dm-0` 长期接近满载）清理时，两次把现网网关打成 503。下面四条都经过实测，在其他机器或脚本里复用本仓的清理方案时直接沿用。参考实现在 opencraft-workspace 仓库 `scripts/vela-storage/`（`upkeep_common.py`、`daily_worktree_sweep.py`、`remove_reviewed.py` 及 unit/timer），部署与现状见该仓 `servers.md` 的 Join LightVela 节。

| 现象 | 原因 | 规则或防护 |
|---|---|---|
| 删树期间每 2–3 分钟全机 `/data` 写入锁死 26–37 秒，负载冲到 90–188，网关反复 503 | 给 `git worktree remove`（紧循环 `unlink()`）的 unit 加了 `IORead/WriteIOPSMax`、`IO*BandwidthMax` 和 `MemoryMax=2G`（`memory.events` 撞 max 5.6 万次）。被限流的 `unlink()` 持着 ext4 `jbd2` 事务句柄卡住，`jbd2` 卡在 `jbd2_journal_wait_updates`，同分区所有写入者（SQLite、kine、fdbserver、journald）都卡在 `wait_transaction_locked`：这是优先级反转 | ext4 上的大量删除不加 cgroup `io.max`，也不用过紧的 `MemoryMax`。做法：同盘原子 `rename()` 进 `<文件系统根>/.worktree-trash/`，立即 `git worktree prune`；再由用户态自底向上 `unlink`，每 50–100 个文件在 syscall 之外睡 0.05–0.1 秒；`load1` 或 `procs_blocked` 超阈值就让步 10–30 秒；回收站支持断点续删。只保留 `Nice=19`、`IOSchedulingClass=idle`、`CPUQuota`。实测约 900 个文件/秒，负载和阻塞进程数与基线一致 |
| 一次预演退出时全机冻结 89 秒，`kswapd` 卡死、全机同步 direct reclaim | 8 并发 `git status` 遍历用 `systemd-run --collect` 跑在无内存上限的临时 unit 里，单个 cgroup 攒到 36.8 GiB（19.9G page cache + 17.0G inode/dentry slab，峰值 47.6G）；退出时销毁成巨型 dying memcg | 亿级 inode、数千 worktree 的宿主不开高并发遍历：串行扫描，用固定 unit，设 `MemoryHigh`/`MemoryMax` 并留足余量（实测 4G/8G 合适），对没有变化的保留结论做缓存，避免每晚重扫。动手前先看规模（`df -i`、worktree 登记数），本机的扫描参数不能照搬 |
| 清理任务可能和夜间发布抢 `/data` IO，甚至让发布拿不到锁 | 发布用非阻塞 `fcntl.flock` 取锁，拿不到就判 `lock_conflict` 失败；用 `flock -n` 试探性加锁，正好撞上就会弄失败发布 | 让清理跟着宿主上的发布信号启停，不要按固定时刻开工：Vela 起初定 04:00 开工、06:30 截止，还要等发车结班；可结班常晚于 06:30，结果连续两晚都跳过。现在的做法：守护进程在窗口内每 5 秒检查一次，发布锁被持有、有未写结果的 CD run 或发布进程在跑，就立即停掉 worker（SIGTERM 后删完当前一批即退）；当晚正式发布出结果后启动 worker；窗口时间取宿主 CD 用的同一个时钟。发布锁只读 `/proc/locks`，按 `(dev, ino)` 匹配，绝不试探加锁。识别发布进程只看命令行前几个参数的文件名，否则排查用的 shell 也会被当成发布。用宿主自己的发布回执（如 `reports/<runId>/started.json` 和 `outcome.json`）判断，不依赖其他机器推送的状态。worker 的 systemd 类型要用 `Type=exec`：`oneshot` 运行时状态是 `activating`，`is-active` 会误判它没在运行 |
| 一次 `lsof +D` 在大目录上残留扫了 12 小时；`du`、`find` 同样会残留 | 远程命令超时后，客户端断开了，远端进程还在跑 | 大目录只读探针一律在远端用 `timeout`，结束后用 `ps` 确认没有残留；停进程按 PID，不用 `pkill -f <模式>`（会匹配到执行它的 shell 自己） |

## 7. 文档地图

### 水位刹车与增长归因

容量问题需要小时内响应：每日检查只能发现已经发生的压力，因此水位脚本以 `statvfs` 做只读判定，沿用现有清理器、锁和记账，不复制删除逻辑。增长计量与清理分离，采用并行且有预算的 `du`，失败保留为未测，避免把超时误报成零增长；连续结果才用于归因和通知。

| 文档 | 职责 | 读它的时候 |
|---|---|---|
| `docs/DEVCLOUD_STORAGE_DESIGN.md` | 本文：布局、为什么、决策、教训 | 第一次接手、改布局、做取舍 |
| `docs/DEVCLOUD_AUTOMATION.md` | 现行任务、命令、部署、复现、验证 | 查任务、改调度、换机器 |
| `docs/DEVCLOUD_DAILY_CHECK_PROMPT.md` | 每日存储检查脚本的规则清单 | 改检查项、核对脚本和部署 |
| `.claude/skills/devcloud-patrol/references/storage-rules.md` | 逐目标规则与授权，唯一规则源 | 判断某个具体路径能不能清 |
| `.claude/skills/devcloud-patrol/SKILL.md` | 只读巡检 + 服务暴露流程 | 做全机巡检、查监听面 |
| `.claude/skills/devcloud-storage-upkeep/SKILL.md` | 长期维护操作流程 | 手工预览/执行清理 |
| `docs/DEVCLOUD_SPACE_RECOVERY.md` | 空间告急时的手工入口 | 盘快满、需要应急 |
| `docs/DEVCLOUD_SPACE_RECOVERY_HISTORY.md` | 历史恢复记录 | 追溯旧轮次，不作当前授权 |
| `docs/WORKTREE_CLEANUP_REVIEW.md`、`docs/WORKTREE_CLEANUP_REVIEW_PROMPT.md` | 已退役监督流程 | 只读历史，不照做 |
| `storage-audit.log` | 本机逐轮账本（git-ignored） | 查某轮证据；不随仓库传承 |
| [AGENTS.md](../AGENTS.md) | Agent 合同与专题入口 | 开始工作前 |


2026-11-14 返工教训：预演的零副作用必须由 BB 桩调用计数和状态原文不变证明；
冷却是无输出的跳过，级别升级才越过冷却。查询失败用 unknown，避免误起并发清理。
千万级 inode 的 `/data` 总量不适合 90 秒计量：改为逐顶层根 60 秒、8 并发、全轮 180 秒，
超时记录 unknown。比较只用连续有效测量，按真实间隔折算日增；重叠根分别观察而不相加。
归属由 storage-rules 的路径指纹表提供，内容证据才能识别的混合根保留 unknown；指标保留 30 天。

独立审查补正：冷却状态在清理派发后、通知之前落盘，通知故障不应使下一 tick 重复派发。

真实计量发现另一个预算陷阱：逐项 fork du 扫数万条 tmp 普通文件会耗尽全轮预算，
即使目录本身很小，也会把排序靠后的 BB 等重点根饿死。固定根及 BB 项先排队，
普通文件/符号链接用 lstat 的已分配块数，只有目录 fork du；保留总预算与 unknown 语义。


2026-11-15：数万根的少量正增长不应逐日报警。unknown 来源折算日增至少 1 GiB 才报警，
已登记来源仍需严格超过 20 GiB；Top5 保留小增长以便观察。
不可变快照也必须冻结归属规则：发布时把 storage-rules 的路径表复制为同目录
`storage_growth_fingerprints.md` 并纳入 manifest，运行只读此副本，更新规则须重新发布。


2026-11-15计量分项修正：BB父根的日增混合共享缓存与会话，按父根报警会把正常夜间构建误判为数据泄漏。
当时一次物理遍历拆出两共享 Go 缓存、`thr_*` 目录合计和非线程条目。2026-11-25 起两缓存由 `/root/.cache` 遍历拆分，thread-storage 保留线程和非线程两项。
60秒对/data大根不足，改顶层优先、单根780秒、全轮840秒、ionice空闲级，BB900秒上限内结束，保持07:30前可验收。
Docker不直接du其物理树，以owner的system df四类数值比较；大根未测须单列，避免众多tmp条目掩盖覆盖缺口。


2026-11-15持续增长修正：混合根的日内项目进出会制造正常正增长。unknown改为最近三个独立样本
严格递增且累计至少3GiB；样本按ts取最近，latest与带时间副本去重，缺测不向前补凑。
code/cache用一次du完整物理遍历输出直接子项，维持总遍历量；这些父根及system-tmp仅供Top5观察。
新指标按合成0进入Top5并标new，方便发现新目录；合成基线与明确unknown均不能作为告警历史。

2026-11-17条目消失修正：临时目录在du遍历期间被正常收尾，会使du退出1但仍输出本根总量。
只读计量在总量合法且stderr全为ENOENT诊断时保留ok，并附消失数量和最多5条例子；
混有权限/I/O错误、无本根总量、信号退出或超时仍为unknown。分项结果仅扫描父根携带备注，
避免同次遍历重复计数；这不改变清理候选扫描必须完整成功的要求。

### 2026-11：迁移后按写入者治理

每日计量曾只看到 `/data/root-storage-20260912` 三天增加 3.9 GiB。这个带日期的目录是线上存储：
Cursor Agent 每次更新留下一整份约 538 MiB 的下载载荷；pnpm 会按执行路径和配置解析 store，单次
`pnpm store path` 只能证明该调用使用哪个根。项目所在盘的 store 定期 prune，并不能覆盖 HOME 默认根。

计量用同一次物理 `du` 按迁移项拆出子行；中间节点只展示，Cursor 版本目录和 pnpm store 的子行沿用
三次持续增长累计 3 GiB 的告警，同时保留已登记来源的单日阈值。不要沿迁移软链重复计量。
把 Cursor 版本回收放在写入者 `agent-cli-updates` 中：只有版本校验成功才收尾，使用同一更新锁，
从 `agent` 的真实目标识别当前和上一版，保留 exe、cwd 或 maps 正使用的载荷。
pnpm 按真实根去重，走各格式匹配的 owner prune，
预演只报占用和可执行性，不能预测释放量；实际以分项 `du` 差值和文件系统可用量变化分别记录。

## Linux DevCloud Audit Ledger

After every storage investigation, append the run details to `storage-audit.log`, a
git-ignored local ledger. It exists only on this machine and does not travel with the
repository: any lesson that must hold across rounds belongs in this document
(why/layout/lesson) or `storage-rules.md` (rule), not only in the ledger. Do not put
one-off capacities, timestamps, deleted paths, or command transcripts in the agent guide.

A new rule is promotable only when it answers:

1. What exact path, mount, volume, container, or owner produced the bytes?
2. Is it active, referenced, rebuildable, disposable, or persistent user data?
3. What is the smallest owner-supported cleanup command, and does it have a dry-run?
4. What must be excluded, and what evidence proves the exclusion?
5. How much space was actually reclaimed, and how will recurrence be prevented?

Promote only rules that hold across runs; land each in `storage-rules.md` with a
regression check, or an explicit reason why only a live read-only probe is possible. The
analyzer stays read-only by default; preserve the Mole workflow: inspect, classify,
preview, then execute one owner-approved action.

## 本机资料的保存与恢复

`.local/devcloud/publication-backup/` 保存已有主机和服务盘点、截图、旧的
存储规则及主机特定的运维记录。这个目录被 Git 忽略；它不跟随 clone，也不
进入发布包。把需要保留的记录备份到主机的受限存储。更换主机时，能从私有备份
恢复的记录原位恢复；缺失的记录从实际挂载、已启用的自动化及其不可变快照和
新的只读盘点重新建立。不要从 Git 历史恢复本机敏感值。

需要内部仓库核验时，从 `devcloud.example.gitconfig` 复制一份到
`.local/devcloud.gitconfig`，再从实际 Git 远端和授权记录重建 host 与登录名；
这里不存放 token 或密码。执行模式缺少 host 时会直接报错；预演不会猜测内部地址。
生产快照如果采用这一配置，可以用 `MOLE_DEVCLOUD_SITE` 指定私有配置的绝对路径。

自动化快照继续由 `/data/tools` 上的部署合约管理。更新每日检查的
prompt 或任何直接读取 checkout 的任务时，先比对它们引用的路径。
