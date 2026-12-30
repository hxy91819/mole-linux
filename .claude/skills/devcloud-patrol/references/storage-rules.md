# DevCloud 存储清理规则

本机存储调查沉淀的持久规则，按目标分组，是磁盘侧分类与清理的唯一规则源。
设计原因、布局、决策和踩坑记录见
[DEVCLOUD_STORAGE_DESIGN](../../../../docs/DEVCLOUD_STORAGE_DESIGN.md)；
现行任务和复现见 [DEVCLOUD_AUTOMATION](../../../../docs/DEVCLOUD_AUTOMATION.md)。
新规则按 [本机账本与晋升条件](../../../../docs/DEVCLOUD_STORAGE_DESIGN.md#linux-devcloud-audit-ledger) 记账并晋升到这里。

## Git 树清理

owner 2026-12-22 确认的流程，原文与决策见 [Git 树清理 Spec](../../../../docs/DEVCLOUD_GIT_SWEEP_SPEC.md)。tmp 按 14 天硬清；tmp 之外只治理 Git 仓库（clone 和 linked worktree，连同检出的 submodule），不是 Git 仓库的目录一律不删。

执行器：`devcloud_sweep.py`（`devcloud-storage-upkeep/scripts/`），由 `devcloud_sweep_run.sh --execute` 经 systemd `devcloud-sweep.service` 运行；每天 03:00 定时（auto_hukidoavox0），水位刹车不触发它。不带 `--execute` 为预演。报告：`~/.local/state/devcloud-storage-upkeep/devcloud-sweep-<UTC>.json(l)`。

**范围**：`/` 与 `/data` 上找到的所有 Git 仓库（含 `/data/system-tmp` 和 BB worktree 目录 `/root/.bb/plugins/environment-git-worktree/host-data/worktrees`），逐个判断；tmp 见本节末尾。其他工具的存储和数据（会话、记忆、服务、其他用户）不归这里清，整棵不进入：
- 系统与服务：`/proc /sys /dev /run`、`/var/lib`、`/data/docker`
- 工具插件与缓存：`/root/.cache`、`/root/.npm`、Cargo registry/git、Go module cache（`/root/go/pkg/mod`、`/data/root-dev-cache/go-pkg-mod`）、`/root/.pyenv`、`/root/.tmux`、`/root/.codebuddy`、`/root/.factory`、`/root/.agentflow`、`/root/.deepseek`、`/root/.codexl`、`/root/.codexm`、`/root/.codexb`、`/root/.codex-profiles`、`/root/.gemini`、`/root/.copilot`，以及名为 `node_modules`、`.pnpm-store`、`.venv`、`site-packages` 的目录
- BB 自己的数据：`/root/.bb`（上面的 worktree 目录除外）、`/data/bb-data`
- 会话与记忆：`/data/codex`
- 状态、回收站：`/root/.local/state`、`/data/.Trash-0`
- 其他用户的 home：`/data/home/*`

submodule 随父仓处理：从最里层开始各自按下面的规则判断、存密钥、归档，全部存好才删整棵；有一个存不下，整棵保留并进日报。

**在用**（任一条即不动）：
1. 树内任何文件或目录 14 天内修改过（`.git` 里的 Git 对象库除外，含 submodule 的；linked 树含它的 gitdir，连同该目录自身）。删除前用同一条件再核一次。
2. 有进程的 cwd、可执行文件、打开的文件、映射文件、unix socket 或挂载点在树内。容器等另一挂载命名空间里的进程，路径和挂载按宿主机路径换算后同样计入（同一挂载点叠了几层只认最上层，并核对进程看到的是同一目录）。`/proc` 读取失败（进程退出除外），整轮中止；执行中途失败时，从失败处起不再删除。
3. 线程检查（辅助）：有线程的工作目录在树内，且最后活动在 14 天内。只看工作目录和最后活动时间，不看是否归档、是否在运行。目前的线程来源是 BB；没装 BB、读不到或只读到一部分时，用已读到的部分加前两条，不中止。

**主工作区**：接收密钥和本地分支，自己不被清理。主工作区指（tmp 里的除外）：`/data/code/<名字>` 顶层仓库、挂着 linked worktree 的仓库（按磁盘上 worktree 自己的 `.git` 认，Git 登记为 prunable 的也算）。别的 Git 树借用其对象库（alternates）的 clone 不删，进日报。linked worktree 的主工作区是它所属的主仓（其 gitdir 的反向登记必须指回它自己，否则进日报）。clone 的主工作区按顺序找：origin 是本机路径时，该路径所属仓库的主仓；origin 地址相同的主工作区（比较主机/路径，不看协议、端口、用户名、`.git` 后缀和大小写）；HEAD 历史的根提交集合相同的主工作区；多个候选时优先 `/data/code` 顶层、目录层级浅的。树内还有别的 Git 树（submodule 除外）时先保留，等内层处理完。

**不在用的 Git 仓库**：
1. Git 读不了的（`.git` 已坏或对象丢失、暂存区写不出来、主仓已不存在的孤儿 worktree、登记指向别处的 worktree），以及要用主工作区却找不到的（有密钥文件；或没有合并，又没有远程能收）→ 不动，写进每日报告由 owner 决定。已合并的、能推到远程的，没有主工作区也照常处理。
2. 有密钥文件 → 复制到 `<主工作区>/.local/devcloud-secrets/<日期>/<目录名>/`，保留相对路径，文件 600、各层目录 700；`devcloud-secrets/` 里放内容为 `*` 的 `.gitignore`，不改主仓配置。密钥文件由 gitleaks（默认规则，树内自带的 `.gitleaks.toml` 照用）认定：报出的文件里，尚未进 Git 历史的（新增、按内容比较有修改或被忽略的），`*.example` 除外。密钥文件不进任何分支。
3. 已合并 → 删除。已合并指除密钥外没有 HEAD 以外的内容（暂存区和工作区按内容逐个文件重新计算，都与 HEAD 相同；稀疏检出不在磁盘上的 skip-worktree 项不算删除；clone 还要无 stash），且每个本地分支头（linked 只看 HEAD）都是 origin 默认分支的祖先（实时查询；origin 的 HEAD 要指向一个分支）。补丁等价但提交不同（如 rebase 合入）不算，走归档。没有任何提交也没有改动的空仓同样算已合并。origin 不可达或默认分支查不到，一律不算已合并。
4. 未合并 → 提交到 `devcloud-archive/<北京日期>/<目录名>`：树是工作区（含未跟踪文件，按内容重新计算），父提交是 HEAD、与 HEAD 不同的暂存区（密钥文件另有不同的暂存版本时，暂存版本留在这里）、clone 的其他本地分支和 stash。推送前用 gitleaks 扫这次要上传的全部提交（不在 origin 默认分支上的部分；origin 没应答时扫全部），没有发现才推到 origin 的每个推送地址（按行读取，公开仓库也推；已有同一 SHA 的地址不重推），逐个读回 SHA 一致。任一地址拒收（没权限、要登录、仓库不存在、远端拒绝）→ 推到 owner 的 GitHub fork，没有就先建；GitHub `openclaw` 组织的仓库有权限也不推，直接推 fork。没有 origin、都不收或扫出密钥 → 同一分支写入主工作区（linked 写入所属主仓），读回一致。gitleaks 报错或报告读不出，视为扫描失败：那棵树保留。网络、超时等临时失败的保留，下一轮再试。
5. 删除前当场再核一次：Git 目录位置、HEAD/分支/stash/暂存区、工作区内容、各密钥文件内容（且与副本一致）都与保存时相同，linked 的登记指回它自己（不一致的、Git 这时读不了的进日报）；然后重采进程、核 14 天修改。任何一条不符就保留。linked worktree 用 `git worktree remove --force` 删除（改动已保存；locked 的 Git 会拒绝，保留）；clone 确认是 Git 顶层仓库后删目录；Git 读不了的一律不删。

**tmp**（`/data/system-tmp` 即 `/tmp`，和 `/var/tmp`）：不存长期的东西，按顶层项硬清，不看进程和线程，也不管是不是 Git 仓库。
1. `systemd-private-*` 不动；整项 14 天内有任何修改（Git 对象库除外）不动。
2. 其余删除。里面的 Git 仓库先按上面的办法存密钥、归档；没有任何去处、Git 读不了的照删，记进报告的 `tmp.lost`。origin 是 tmp 里的目录时算没有远程。
3. 到期也保留的：临时没存成（下一轮再试）；里面有挂载点，或还有不删的 Git 仓库要用它（linked worktree 或对象库），这两种进日报。

## BB 宿主机升级备份

- 每天随 BB 原生存储任务盘点 `/data/bb-backups`、`/data/bb-cutover-backups`、`~/.bb-backups`、`~/bb-upgrade-<日期>`（2026-12-22 补入，此前没扫，攒了 25 份），以及宿主机 `~/.local/state/{bb-cutover,bb-upgrades}`、`~/.local/share/bb/maintenance` 已知升级目录、`~/.local/opt/bb` 下的线程搜索发布和数据库备份。按修改时间只留最新一份含数据库的备份，另留当前切换的 rollback CLI 文件；只处理已知命名的旧 rollback 项，不删 rollback 容器或其他文件。线程内的手工备份和 BB 运行数据不在规则内。
- 程序包保留运行中 host-daemon/CLI 引用的版本，以及最新成功 cutover 回执和 rollback CLI 共同确认的回滚版本；BB 自带更新器的回执只写 `targetDir`，回滚版本取自 rollback CLI。回执缺失、版本不一致或最新备份晚于回执时，本轮不删。候选逐项确认无进程 cwd、exe、打开文件和子挂载；删前再核路径身份和版本证据。仍有引用的旧包留到后续轮次。
- 报告逐项记录原目录 `du` 字节及结果；共享区段不可重复当作释放量，系统盘净变化单独用 `df` 记录。

## 保护规则的证据

- `/data/tmp` 和其他测试产物需要结合 owner、持久数据及活动证据逐项审查；
  年龄和无进程引用不足以授权删除；目录叫 `tmp` 不构成可弃证据。

Bazel output base 只在自身 `DO_NOT_BUILD_HERE` 指向的工作区已不存在、且该 output base
没有 Bazel server 或 worker 进程时清理；孤儿 worker 先结束，再对该 base 提权写权限删除。
这是防止删除仍被构建使用的 output base；`cache` 和 `install` 保留，未知来源不处理。

BB 开发实例优先用 BB 存储盘点确认归属。仅对 checkout 已确认不存在、且无 cwd/exe/argv、
PID 或监听端口证据的非当前实例执行 named 删除，防止误删仍可用的开发数据或停止活进程。
来源未知的实例单列保留；不使用可能停止进程的批量删除。

优先用数据 owner 自带的登记清单与最终判断。比如，以 `git worktree list` 确认登记，
交给 `git worktree remove` 在不加 `--force` 的情况下拒绝不安全的删除。每新增一条保护，
都要写清它防的是哪个具体问题、证据从哪里取。只有确实缺少可靠证据、无法把保护收窄到
受影响对象时，才允许整体宽保护；同时记录缺失的证据和当前可证明的最小范围。

BB 原生库存优先用于盘点；只有能把删除范围绑定到已核实对象、并保住活进程的接口才自动执行。
当前孤儿删除仅提供汇总预览，开发实例批量删除会停止进程，残留 worktree 重试会重新选择退休环境，
都先纳入每日盘点。BB 的 external worktree 删除不用于自动清理；Git 树按「Git 树清理」处理。

## 本机可再生残留的长期授权

- **owner 2026-11-03**：「所有不是近期在用、可恢复的东西都能清理。」按本机现有年龄及引用判据，
  自动处理须同时满足：非近期在用（至少 72 小时，完整检查待清对象与相关活动）以及恢复性已验证
  （可重新下载、重新生成，或按「Git 树清理」推送到 origin）。查询不明、扫描不完整或恢复校验失败时保留。
  授权长期有效，在范围内自主 preview、执行、逐对象记录，不重复请求批准。
- 仍保护活跃/排队任务、共享引用、会话、凭据、唯一数据、受保护主 checkout、数据库及明确 retained/备份。
  活跃的 Go/npm/pnpm 混合缓存不能因为部分对象旧就整库清空；对象的恢复性不等于整个父目录都可删。
  服务停启和未知数据处置不从本授权推导。
- **owner 命令也是删除入口**：`go clean`、`npm cache clean`、`pnpm store prune`、
  `uv cache clean`、`docker ... prune` 不因“命令在手册里”或“数据可再生”豁免年龄、预览、
  锁和末端引用证据；受测计划之外不直接调用。2026-11-03 的纠偏回执和证据已移入设计文档
  「决策记录」与本机账本，本文不再重复历史叙事。

## owner 2026-11-04 存储维护策略（与旧条款冲突时以本节为准）

owner 在 `thr_tikzbd34dg` 看过增长诊断后确认：紧急释放「可以」；worktree「可以，只在本地的，如果是我的
fork或者我的个人项目，推送上去，以分支形式存在不就行了。我觉得worktree，除了当下正在用得，没啥不能推送
上去的吧」（现行规则见「Git 树清理」）；长期做法写成 `$devcloud-storage-upkeep` 技能。**底线（owner 2026-11-04 原话）**：
「如果是正在用的业务和 Agent 一定不要影响他们使用。这个是底线，我们要清理的那些是没有正在用的。」
按恢复契约分三类：

- **go-build 与 golangci-lint 每小时只删 24 小时以上没用过的条目
  （2026-11-04 建立，2026-11-14 扩展共享 lint 缓存）**：owner 原话：
  「我觉得有意义啊，可以考虑加上，而且落地为仓库的规则。不然这个点确实会很坑。」
  为什么是 24h、为什么缓存键会让旧条目永不命中、Go 的 1 小时 mtime 刷新依据，见
  设计文档 3.1 与「经验教训」。2026-11-14 owner 批准 24 小时（每日检查上限 100 GiB、
  最老条目阈值 1520 分钟），保留日内与隔夜复用，同时清掉超过 24 小时未用的冷条目。
  只删名字匹配 `^[0-9a-f]{64}-[ad]$` 的普通文件；目录、README、trim.txt、
  testexpire.txt、fuzz 和符号链接不动。脚本 `scripts/go_cache_trim.py`，默认预演、`--execute` 才删。
  本机缓存位于 `/root/.cache/go-build` 与 `/root/.cache/golangci-lint`。Go 根取 `go env GOCACHE` 的 realpath，lint 根取标准路径的 realpath。新建空目录等工具初始化。
  README 第一行分别必须为 `This directory holds cached build artifacts from the Go build system.` 和
  `This directory holds cached build artifacts from golangci-lint.`，不符则该缓存不删并报错。
  哈希桶和 README 共同确认缓存归属；非哈希控制文件、fuzz 数据和指向外部的软链不在删除计划内。
  两者复用同一 24h、哈希普通文件、桶和末端复查规则。pnpm 每周 owner prune 见下条；npm 既有策略不变。
  原 30/10/20 GiB 整体重置作废。回归：
  `test_old_go_cache_entries_are_deleted`、`test_recent_go_cache_entries_are_kept`、
  `test_non_matching_go_cache_names_are_kept`、`test_go_cache_symlink_is_kept_and_target_is_untouched`、
  `test_missing_go_cache_readme_deletes_nothing_and_exits_1`、`test_go_cache_dry_run_deletes_nothing`、
  `test_go_cache_quiet_is_silent_when_nothing_is_deleted`。
- **Docker 残留由 `docker_leftovers.py` 清（每小时定时任务）**，清理满 1 小时的匿名测试 DB 卷、
  满 24 小时的悬空镜像，以及下述带标签镜像和 BuildKit 缓存。
  小时、手动及水位触发共用 Docker 清理专属锁 `/run/devcloud-docker-cleanup.lock`，防止两轮清理
  同时使用各自的候选库存。执行最多等 60 秒，预演不等；锁忙明确标记未执行和缓存上限未检查，
  日检对连续两轮计划任务锁忙告警。fork-maintenance 的 Git/修复队列锁不参与。
  启动时及每条删除/prune 前复核宿主 Docker/Compose/Buildx/BuildKit 构建或推送客户端；
  有活动或探针失败则停止本轮剩余动作。Docker 自身保护容器引用和 BuildKit 正在使用的记录；
  镜像删除不加 force。进程探针用于避开本机客户端，不是对直接调用 daemon API 的全局锁。
  删卷前先排除 `/data/metrics/ai-storage-maintenance/local-data-modes.json` 的 `retained_volumes`。
- **2026-11-28 owner 修订：带提交/版本标签的镜像按构建批次保留**，替代原 30 天规则。
  同 repository 内，纯 7–64 位十六进制提交 tag 或以 `-`/`_` 接提交哈希的变体 tag
  （如 `hands-<sha>`、`full-<sha>`）按同一哈希分组；纯或变体前缀后的 `v?N.N[.N]`
  （可带 prerelease/build 后缀）按同一版本分组。以每组最大的镜像 Created 判最近构建，
  保留最新整组全部变体，Created 并列最新的组也都保留。镜像 Created 不能证明 tag 的赋值时间，
  不将其称为 last-used。无法识别为提交/版本的 tag 按固定别名保留，包括 latest、local、stable。
  旧组的镜像 Created 严格超过 24h、没有任何容器（含 stopped/created）引用 image ID 时才删。
  带 registry digest 的版本 tag 还检查本机 `Metadata.LastTagTime`、Docker 拉取/创建/启动事件及容器日志：
  24h 内有拉取、赋标签或使用证据就保留。本机 tag 时间缺失或为零时，用每轮镜像清单按 image ID
  记录的首次见到时间；初次见到起保留 24h，之后按原规则及近期使用证据判断。台账只记录仍在本机
  清单中的 ID，预演不写入。
  计划、删前复核和清理后可删校验用同一判定；commit 批规则保持不变。
  `mole.protect=true` / `devcloud.protect=true` 一律保留，悬空 prune 同样排除这两个标签。
  删除前复查精确 tag 指向、保护标签、24h、最新组证据和完整容器引用；未知即保留并 exit 1。
  单 tag 复查失败继续报告其他项；只用 `docker image rm <repo:tag>`，不加 force。
  `image_size_bytes` 含共享层，不作为独占可回收量。
- **镜像 14 天没用就清，不看标签**（用户 2026-12-22）：构建超过 14 天、最近 14 天没用过、没有任何容器（含已停的）引用的镜像都删，包括 latest、最新批次和只剩 digest 的无标签镜像。名称带 `rollback`、`retain`、`protected` 的回滚镜像和保护标签照留。上一条的 24 小时批次规则继续管 14 天以内的镜像。
  “用过”由每小时一轮的台账 `docker-image-first-seen.json` 记录：正在运行，或 24 小时内有日志、拉取、启动证据，就记为当时在用；`docker run --rm` 不留容器，只能这样知道。没有记录时从首次见到算起。
- **停了 14 天的容器就删**（用户 2026-12-22）：exited、created、dead 状态满 14 天执行 `docker container rm`，不加 `-f`、`-v`，数据卷和挂载目录都留着。保护标签的留着；数据放在无名卷里的也留着，因为无名数据库卷没有容器后 1 小时就会被上面的规则清掉。
- **旧测试和发布产物、旧 DSH 版本**（用户 2026-12-22）：`old_outputs_trim.py` 每天 02:45 跑。`/data/output` 顶层项 30 天没有文件改动，且没有进程、服务、定时脚本、容器在用就删；里面有 Git 仓库的先等「Git 树清理」归档。`/opt/dsh-fork` 只留 `dsh` 命令指向的当前版和上一版，比当前版新的（正在安装）不动。
- **脚本判断不了的交给用户**（用户 2026-12-22）：没有容器在用的数据卷，以及还没确认要用的常驻容器（建了超过 14 天）和本机自装服务，由每日检查各列一条，名单变了才再发。确认要用的写进 `daily_storage_check.py` 的 `CONFIRMED_IN_USE`。
- **BuildKit 10GB 总量上限（2026-11-14 批准，2026-11-28 补成效检查）**：保留
  `docker builder prune -f --filter until=72h`，另跑不带年龄过滤的总量 prune。
  先查 `docker builder prune --help`，优先 `--max-used-space 10000000000`，其次 `--keep-storage 10000000000`。
  新 buildx help 可能列出 max-used-space，但 Docker 27.3.1 内置旧 BuildKit 执行前返回
  `buildkit v0.17.0+ is required for max-used-space and min-free-space filters`；仅此明确拒绝
  可回退 `--keep-storage 10000000000`，不对权限/daemon 等真实错误重试，失败 exit 1。
  参数传明确字节，避免 buildx 的 MemBytes/RAMInBytes 把 `10GB` 解释为10GiB，与十进制告警线不一致。
  上限动作以原生 prune 的退出状态判断；成功表示已执行容量目标，仍被锁定或共享的记录可能不可回收。
  清理及日检不另跑容量复核；07:00 分类计量继续观察占用。
- **匿名测试 DB 卷满 1 小时即清**：无任何容器引用、名称为 64 位十六进制且只带
  `com.docker.volume.anonymous` 标签、内容是 MySQL/PostgreSQL 数据目录或为空，创建满 1 小时即
  `docker volume rm <id>`。容器已删的匿名卷没有任何程序还能挂回去；命名卷、compose 卷与 retained 登记照旧。
- **BB Turbo 构建缓存**（owner 2026-12-30）：每天 02:20 仅扫描系统盘 `/root/.cache/bb-turbo` 顶层。
  BB 的 `scripts/run-resource-isolated` 默认在这里缓存构建输出，未命中时 Turbo 重跑对应任务。
  同一 16 位小写十六进制键的 `.tar.zst`、`-meta.json`、`-manifest.json` 全为单链接普通文件，
  三者访问和修改时间均超过 30 天才整组删除。扫描前及每组执行前查 Turbo 进程，活跃即停止，探测失败报错。
  复查文件身份和时间，变化或不完整就保留。预演及执行记录组数和已分配字节。独立的 `bb-ci` 不动。
- **npm 下载缓存 14 天没用就清**（用户 2026-12-22）：`npm_cache_trim.py` 每天 02:30 删 `/root/.npm/_cacache` 里访问和修改时间都超过 14 天的下载内容。指向它们的索引先删：只删内容时 `npm pack` 会报错，两者都没有时 npm 自己重新下载。`_npx` 不动。
- **pnpm store 每周日 05:30 owner prune**：2026-11-21 扩至本机发现的所有根。枚举 PATH、
  NVM、pnpm 自管理工具目录和 Corepack 已下载的 pnpm，分别在任务目录、HOME 和中立目录运行 `store path`；
  加入 HOME/XDG 默认 store、本地 npmrc 的 `store-dir` 和具有 CAS 桶与格式标记的物理 store，按真实路径及设备/inode 去重。
  不进入 Git 元数据和 node_modules 查配置；解析失败单列，宿主文件清单不完整则不执行。
  逐个存在的版本目录执行对应 pnpm 的 `--store-dir <共同根> store prune`；禁止把 `vN` 目录再当 store 根。
  本机实测选用 pnpm 9 → v3、pnpm 10 → v10、pnpm 12 → v11；工具通过现有 pnpm 或 `npx --yes pnpm@<major>`
  获取，先核版本及同一显式根下的 `store path` 精确匹配；工具不可得、格式未知或路径不符则跳过该版本并记原因，
  避免在另一版本或另一个根执行 prune。
  仅可能写 store 的 pnpm 子命令阻塞：install/i/ci/install-test、add/update/up/remove/fetch/import/dlx/rebuild、
  create/pipeline、store add/prune 等及其已核实别名（含 pnpx/pnx）；recursive/multi/m/pm 按内层命令判断。
  正确消费 pnpm/Node 前置取值选项与 `--`，不把选项值或脚本参数误当写命令；
  pnpm run/exec/start/脚本、npm、npx、yarn、vite 不阻塞，pnpm 子进程按自身命令判断。`/proc` 未知仍跳过，
  每次 prune 前再查一次，避免索引被并发改写或安装器刚写入的对象尚无引用。只调用 owner 命令，不直接递归删 store。逐版本 JSONL 记录前后字节及结果；真实 prune
  失败记账并继续其余版本，最终非零。默认预演、`--execute` 执行、`--quiet` 无动作静默。
  版本和内容根拒绝软链、布局不符和子挂载；命令边界复查身份。人工可用 `--root` 限定已发现根。
- **Cursor Agent 版本由更新器收尾**：Personal 的 `auto_bgngb9bbyqk` 每天 04:22 调
  `~/.local/share/agent-cli-updates/update.py --tool cursor`。版本校验成功后，保留 `agent`
  软链实际指向的当前版本、紧邻的上一版及有活进程 exe、cwd 或 maps 引用的版本；仅处理
  `~/.local/share/cursor-agent/versions` 内的物理版本目录，其他数据不动。
- **2026-11-25 owner 批准 Cursor SDK 会话保留 14 天**：每天北京时间 06:10，由 `cursor_session_sweep.mjs`
  扫描物理 projects 根下的 SDK SQLite store。以 index 的 agent ID、ACP JSONL 中的 `session_meta` /
  `session_checkpoint` 和 BB 的 `thread/identity` 对齐归属；所有对应 BB 线程都必须已归档或 idle/error
  超过 14 天，且没有排队消息、未解决交互。逐会话取 store.db 及其伴随文件、ACP 历史和 run owner，
  以及 SQLite 对应 agent/run/event 记录的最新活动时间；共享 index.db 的文件 mtime 不作单会话活动。
  满 14 天、无运行中的 SDK run 且无进程 cwd/fd 引用才进候选，归属不明的会话保留。
  执行逐项复核活引用、BB 状态和文件身份，有 ACP SQLite owner 锁则持锁执行。
  仅使用本地 Cursor SDK 删除对应 checkpoint、run、event 和索引条目，同步移除该会话的 ACP 锁和 run receipt。
  ACP JSONL 与 BB 历史保留；已过期的原生会话和 checkpoint 无法再恢复。默认预演，执行使用 `--execute`；
  首批额外绑定预演清单，定时任务按同一规则重新发现。
- **数据类不自动删**：会话（codex、bb-data）、凭据、在用数据库、命名卷、备份与迁移副本只列给 owner 决定。
- **2026-11-25 owner 批准的 BB 保留策略**：部署检查点保留当前成功部署和上一次成功部署，以版本或部署记录确认身份；旧检查点须确认无进程、配置或软链引用才可清理。目录 `~/.bb/deployment-checkpoints` 的物理路径为 `/data/root-migrated/agent-state/bb-deployment-checkpoints`，核对时也要查部署流程记录的实际检查点位置。BB 线程闲置 30 天自动归档（`archiveAfterDays=30`），`deleteAfterDays=null`、`deleteStorageOnArchive=false`，用 `bb storage retention` 核对线上策略和运行结果。

执行入口：`$devcloud-storage-upkeep` 的 `scripts/devcloud_sweep.py`（规则见「Git 树清理」）、`scripts/docker_leftovers.py`、
`scripts/go_cache_trim.py`、`scripts/pnpm_store_prune.py`，默认预演。回归：`tests/test_devcloud_sweep.py`、
`tests/test_devcloud_sweep_acceptance.py`、`tests/test_devcloud_storage_upkeep.py`；go_cache_trim：`test_old_go_cache_entries_are_deleted`、
`test_recent_go_cache_entries_are_kept`、`test_non_matching_go_cache_names_are_kept`、
`test_go_cache_symlink_is_kept_and_target_is_untouched`、
`test_missing_go_cache_readme_deletes_nothing_and_exits_1`、`test_go_cache_dry_run_deletes_nothing`、
`test_go_cache_quiet_is_silent_when_nothing_is_deleted`。定时任务现状以 `bb automation list` 为准。

## 盘点的计量与只读要求

### 水位刹车与增长归因（2026-11-14）

冷却避免同一波写入反复触发重扫，升到危险水位则及时重试。跳过运行中、查询结果未知和锁忙的任务，
防止定时任务与水位同时清理同一批对象。

每 15 分钟读取 `/` 与 `/data` 的 `statvfs` 可用字节；低于 150 GiB 预警、低于 50 GiB 危险。首次越线、warning→danger 升级或 12 小时冷却结束后照常派发。每盘仅在首次预警、danger 的每次派发、触发或运行查询失败、可用空间较上次成功通知又降低至少 20 GiB 时通知 DSH 报告线程 `thr_fzszc4xf2h`（只报告不处理，用户 2026-12-21 起替代协调线程；每日检查同此收件人）；其余 warning 派发无输出、退出 0。运行中或查询未知的任务仍跳过；恢复到 160 GiB 或以上才清除该盘状态；150 GiB 至不足 160 GiB 保留状态，不派发、不通知。派发任务：`/data` → Docker 残留 `auto_1ih1erjpbqo`、pnpm `auto_yfr5p14dvnc`；`/` → Go/Bazel 缓存 `auto_vad6yvkpdeq`。Git 树清理只在每天凌晨跑，刹车不再触发它（用户 2026-12-22）。派发后先保存冷却，通知成功后记可用字节；旧状态缺采样时以下次静默派发的值作为临时基线。通知失败仍非零退出。`--dry-run` 仅打印计划，不写状态、不调用 BB。有通知时 stdout 输出一行摘要，正常/冷却完全静默。每日07:00以全轮最多8并发、ionice空闲级计量，优先安排已登记的拆分子项；单根最多780秒、全轮840秒，BB超时900秒，须在07:30检查前结束。/data/docker不du，改Docker system df分类数值比较（镜像、容器、卷、构建缓存）；/data顶层未测根单列data_top_unknown。超时/失败/缺类不当0比较，历史保留30天。

thread-storage由一次物理du遍历拆成共享go-build、共享golangci-lint、thr_*真实目录合计（bb:threads）、非线程条目合计（bb:non-thread）；后者排除两共享Go缓存，包含共享缓存其他项与目录元数据。各项按下表登记归属。/data/bb-data、thread-storage、/data/system-tmp、/data/code与/root/.cache父根只进Top5、不重复报警；/data/code和/data/system-tmp分别计量直接子项，父根汇总不叠加嵌套指纹；失败标为partial，只加已测子项，不参与比较。独立du可能重复计入跨子项硬链接。/root/.cache仍以单次du遍历输出子项；两共享Go缓存也只观察，由每日检查第2项核≤100GiB与无超过1520分钟的哈希条目。`/root/.cache/bb-ci` 是 BB fork 本地 CI（`bb-codex-home-package/scripts/ci-docker.mjs`）的缓存，owner 每次运行自限（turbo≤4GiB、pnpm-store≤20GiB且删30天以上、workspaces删24h以上），不纳入本仓清理、不按增长告警；每日检查第6项仅在合计>30GiB或 workspaces 有超过48h的条目（owner 清理未运行）时报。unknown分项只在本次与前两次三样本有效、严格递增、累计≥3GiB时告警；缺测/缺项中断连续性，不足三样本明示insufficient_samples。已登记分项仍按单日>20GiB告警；Docker 镜像只观察体积，清理成功后的重新盘点发现仍符合旧批删除规则的标签才告警。前次无指标的新子项以0作合成基线进Top5并标baseline=new，告警只用真实历史，不把前次unknown改成0。

计量du固定LC_ALL=C；非零退出仅在stdout有本根合法总量、stderr每行全为条目消失（No such file or directory）时记ok，附vanished诊断行数与最多5条vanished_examples，不作为每日检查不符合。分项遍历只在扫描父根附备注，不重复计数。混有权限/I/O等错误、无本根合法总量、信号退出或超时仍记unknown；此例外只用于只读计量，不用于清理候选扫描。

- 同一对象跨扫描批次出现时，先按路径/物理身份合并；单独运行的`du`不跨调用去重硬链接，
  路径实占相加不能称文件系统物理下界或独占可回收量。登记worktree按目标device区分主checkout、
  附加worktree及异盘，再与output/ops/tmp父scope去重。未完成扫描是unknown，不是recent；
  已闭合删除证明为0不表示实际可回收量为0。未来可处理时间只从本轮精确对象证据推导，历史批次日期不复用。
- 增长计量对 linked worktree 使用 `git rev-parse --git-common-dir` 归属主仓；工作树可以位于任意共享目录，
  不按所在路径推断 owner。普通目录仍按原指纹和项目源规则处理。
- 只读Git盘点复用owner helper，或设置`GIT_OPTIONAL_LOCKS=0`/`git --no-optional-locks`；
  普通`git status`即使输出为空，也可能刷新stat cache及index mtime，制造虚假近期活动。
  2026-11-03父fixture已验证默认status刷时间、关闭optional locks不刷；生产index缺before快照时影响记unknown，
  不回改mtime制造闲置。当前`core.command`和`maintenance.run`已有此设置，临时盘点脚本也必须沿用。
  计量重复与只读Git复现证据在`/root/.local/state/worktree-cleanup-review/runs/single-dsh-inventory-20261103T143000/parent-review/`。

## Docker

- `overlay2` 不是按路径的清理目标：它对挂载层双重计数。只用 Docker 自己的
  metadata/owner 命令，绝不递归删除其目录。
- Dangling image 先分类容器引用再谈清理：仍有引用时一揽子批准不安全；虚拟
  大小共享层，不能当可回收字节估计。
- **dangling 镜像**：现行年龄与清理见上文 owner 2026-11-14 策略（24 小时、精确 ID、
  排除任何容器引用、保护标签）。只用精确 `docker image rm <id>`；禁止无过滤
  `docker image prune` / `system prune`。旧 14 天规则、`repo==<none>` 误判、
  `sha256:<hex>` 与裸 hex 比较导致复查失效的教训见设计文档「经验教训」。
- **BuildKit**：现行规则见上文（72h prune + 总量 10GB）。`until` 按 last-used；
  121 条都落在 14 天窗口内、只回收 130B 是正常结论，不得为凑数放宽门槛或改用创建年龄。
  新客户端列出 `--max-used-space` 但旧服务端拒绝时，只在明确的 v0.17 诊断下改用
  `--keep-storage 10000000000`；其他错误不重试。owner 命令也要持锁、fresh 计划、末端证据，
  16:10 直调未持锁的回执不能计为收益；历史执行细节见设计文档。
- **命名 Go 缓存卷**：旧 `auto_clean.py` 的 14 天规则随执行器退役，不再有定时执行器。
  若 owner 重新授权，判据必须是“树内最新文件 mtime”，不能用目录自身 mtime；命名卷和
  retained 卷仍不自动删。
- **`docker system df`（含 `-v`）在本机稳定约 29s**（daemon 端开销，2026-09-17 实测
  29.0/28.9/29.1s）：每轮最多各取一次并落 `raw/.df_cache.json` 复用，禁止在循环里重复调用；
  测量回收量用 `df -h /data`。回归检查：单轮所有脚本对 `docker system df` 的调用 ≤2 次。
- 容器清理以标签为准：`mole.protect=true` / `devcloud.protect=true` 是显式保留标记；
  stopped、test-like 命名、无标签但在运行，都只是审查分类。Docker 不支持原地加标签——
  在 owning Compose 文件里加，且仅在服务 owner 批准中断后重建。
- **旧登记镜像规则**：`lighthouse-workflow-agent` 的 14 天旧标签规则随
  `auto_caovoqtwj9e` 于 2026-11-05 退役，不再有定时执行器；现行带标签镜像按上文
  2026-11-14 的 30 天规则。`dsh-*`、`tkc-*`、`hermes-m1a-*` 等未登记仓库仍不得套用；
  镜像不记录 last-used，不用 Created 冒充不活跃时间。历史原文见设计文档「决策记录」。

## 数据库卷

- `pg_snapshots` 是 PostgreSQL 标准数据目录（与 `base`/`global`/`pg_wal` 同级，活体
  PG16 集群同样存在），**不得作为备份/快照/恢复依赖证据**。回归检查：活体 PG 集群
  `ls $PGDATA` 必含 `pg_snapshots`；探针不得把它计入 backup/restore 依赖。
- 无主 MySQL 卷的 binlog 不构成自动清理的保留理由（批次日 + 冻结 + 无引用已覆盖），
  但**命名** E2E MySQL 卷仍按 binlog 规则处理：检查 owning container，用
  `PURGE BINARY LOGS` 加持久化 retention 设置收敛；MySQL 运行中绝不直接删 `binlog.*`。
- 精确容器 `lighthouse-ailab-e2e-mysql` 的可弃规则仍有效，但该容器/卷当前不存在。
- 其他 MySQL/PostgreSQL/Qdrant/MinIO **命名**卷即使名字像测试也按高风险处理，
  不在自动清理范围内。
- **owner 指定的项目级保留策略（2026-09-17）**：`schedule` 项目只保留**最新一个**残留对象，
  其余按项目精确删除；`SaiensCreditSystemRails` 名下的卷 owner 明示**不保留**，含命名卷
  `saiens_bundle` 与三个 compose 声明卷（`saienscreditsystemrails_redis_data`、
  `fast-feedback-rules-followup_postgres_data`、`scan-preview-drag-experiment_postgres_data`），
  compose 卷删除后下次 `up` 会重建为空。该授权**只覆盖这两个项目**，其他项目的命名卷仍按
  “永不自动删”处理。执行记录：2026-09-17 删除 schedule 5 个 + Saiens 4 个，0 失败。

## 本地数据模式（显式 rebuildable / retained）

- **原则（owner 2026-09-17）：清理资格来自显式模式声明，不得用“匿名卷”或“年龄”推断某份配置是唯一真源。**
  过程数据（构建/发布/部署/事件/运行/同步游标/审计）默认丢弃；需要长期保留的历史必须先转成脱敏、
  可审查的 fixture，而不是延长卷寿命。
- 声明源：① `.local-test.yml` → `database.mode: rebuildable`（默认）/ `retained`（显式例外），
  见 mason-skills@a70f0fc `common-skills/local-test`；② Operations 本地数据重建契约
  `docs/LOCAL_DATA_SEED.md`（`operations-worktree-local-seed@5e26812`）：仓库基线 `deploy/local/seed/baseline.json`
  + 应用内置配置 + 0600 私有 overlay `.local-test/seed.private.json`；`bin/dev seed:status|seed:apply`
  做空库回读验证；`bin/dev stop/destroy/gc` 精确删除本环境库，最后一个环境停止后停共享 MySQL。
- **确定在用、不能停的容器**（用户 2026-12-22）：知识库检索（`kb-vector-qdrant` 和 `kb-vector-service.service`）、`itfs`。OpenCraft（`opencraft-mason-vela-*`）、`lighttools-*` 和 `lighthouse-ailab-mysql` 已于同日按用户决定删除，两个数据卷的压缩备份在 `/data/backups/containers-20261222`；OpenCraft 的宿主机服务和定时器也已停用，不要重新启动；它的演练环境（`/data/opencraft-cd` 和 `/var/lib` 下的演练目录）与旧发布包也已删除，单元文件备份在同一目录。
- 机器可读登记：`/data/metrics/ai-storage-maintenance/local-data-modes.json`
  （`retained_volumes` + `project_modes`）。`auto_clean.py` / `attribute_sources.py` 必须先读它，
  **retained 优先级高于容器引用与一切启发式**。
- `lighthouse-ailab-mysql-data` 原为 retained，用户 2026-12-22 明示可清，已备份后删除并从登记中移除。
- **退役登记是保护声明源**：`~/.local-test/operations-template/retired-databases.json`
  （schema `lighthouse-local-database-retirement/v1`）记录 `status: retired-read-only` 与 `delete_after`。
  `delete_after` 之前一律保护——不清理、不建议清理、不扩大范围；到期后也只由 owner 指派的自动化按精确
  对象删除。当前条目：库 `ailab`（48 表 / 10876 行；备份 SHA256 `72458c1e…aa4f`；
  `delete_after=2026-10-17T08:23:30Z`；owner 通报删方为 automation `auto_nxymfdcsy5c`）。
- **`.local-test/backups/**` 是审计证据，不是空间回收目标**：0600/0700 备份一律不清理、不建议；
  只按退役登记的 `delete_after` 由 owner 指派方处置。登记未列明的备份同样保护，不推断。
- retained 例外必须登记“不可重建内容 / owner / 清理方式”；未登记的命名卷不因“看起来没人用”被自动删。


## 报告形式

- owner 于 2026-09-17 决定：DB 存储巡检**不再产出 HTML 报告**；证据（JSON + 原始采集）
  落 `/data/metrics/ai-storage-maintenance/<round>/`，结论与执行量在回复中简报，
  并追加本仓 `storage-audit.log`。**owner 2026-09-18 扩展到全部自动化**：DB、Worktree、
  每周系统盘复盘一律不产出 HTML，产物只保留 JSON / Markdown / `raw/`；需要图文材料时
  由 owner 单独一次性要求，不写回流程默认值。
- **每轮必须给出“待确认对象的来源项目”**（owner 2026-09-17 追加要求）：卷/镜像/构建缓存逐项标注
  项目 + 证据 + 置信度，不能只写“无主/未确认”。唯一执行器
  `/data/metrics/ai-storage-maintenance/<round>/attribute_sources.py --out raw/attribution.json --table`
  （只读，约 3s）。判定链路：compose 标签 → 同名检出目录/分支 → 内容特征 → 镜像 label/repo/层重叠。
  归属仍不明确时写“未确认”，并列出已被排除的候选。
- **最终报告一律用表格**，每张表至少含：**归属项目、年龄、不活跃时间、结论**（外加数量/大小）。
  口径：年龄 = now − 创建时间；不活跃 = now − 树内最新文件 mtime（卷）或 `Last used`（构建缓存）；
  镜像不记录 last-used，写“不可得”，年龄用 Created。跨轮比较必须用同一口径。
- **“结论”列只能取四类**：`已清理` / `自动清理（本轮）` / `不清理（原因）` / `需决策（原因）`。
  判定优先级：**owner 项目级策略 > 容器引用 > 通用规则**。凡因“未到期”不清理的，必须写出
  `MM-DD HH:MM 起自动清理`；到期时间按 0.1 天精度（约 ±2.4h），只作排期参考，执行时刻以脚本实算为准。
  表末给一行汇总：`自动清理 N · 不清理 M · 需决策 K`。**不允许只写“待确认”而不给处置。**
- **回复格式统一契约**：`devcloud-patrol` 巡检报告的 owner 回复形状
  由 [automation-report-format.md](automation-report-format.md) 定义（一屏汇总表 → 按结论分组明细表 →
  安全边界表 → 下一步表），各任务不再自行发明格式；worktree 的对象级内容契约仍见
  [worktree-report-format.md](worktree-report-format.md)。

## 已知来源指纹

用内容、运行状态和路径证据确认归属。本机例子见 `.local/devcloud/publication-backup/.claude/skills/devcloud-patrol/references/storage-rules.md`。

### 增长计量的路径指纹

以下为上述已知来源中可仅凭路径确认归属的部分。运行时还会读取 BB 项目 source 清单，按真实 source 路径动态归属为 `BB project <name> (<project_id>) source`，不扩展为 `/data/code` 的宽泛归属。发布时将表复制为 `storage_growth_fingerprints.md`，
与 `storage_growth_measure.py` 同目录入 manifest；运行仅读该快照内副本，规则修改须重新发布。
BB/Codex 会话根与 pnpm 根按本机布局登记；混合根（如 `/data/code`、`/root/.cache`）、
匿名数据库卷和泛称 Go 缓存仍需内容/进程证据，不凭目录名套用项目归属，未匹配为 `unknown`。

<!-- growth-fingerprints -->
| 路径指纹 | 归属 |
|---|---|
| `/data/itfs` | itfs |
| `/data/bb-archives` | BB 旧 checkout 备份（legacy-checkout-*） |
| `/data/.pnpm-store` | pnpm store (pnpm_store_prune.py) |
| `/data/root-storage-20260912/root/.local/share/pnpm/store` | pnpm store (pnpm_store_prune.py) |
| `/data/root-storage-20260912/root/.local/share/cursor-agent/versions` | agent-cli-updates 更新器 |
| `/data/code/opencraft` | opencraft（owner maintenance:local-runtime；mole-linux 每日调度） |
| `/data/code/opencraft-wt` | opencraft linked worktrees（linked/clone sweep） |
| `/data/code/opencraft-workspace` | opencraft agent 工作区暂存（闲置后清理 `.local` 可重建旧版本） |
| `/data/code/mono2/.worktrees` | mono2 agent worktrees（linked/clone sweep） |
| `/data/code/mono2-worktrees` | mono2 agent worktrees（linked/clone sweep） |
| `/data/root-migrated/agent-state/cursor/projects` | BB Cursor provider sessions（cursor_session_sweep.mjs 每日） |
| `/data/root-migrated/agent-state/bb-deployment-checkpoints` | BB deployment checkpoints（保留最近两次成功部署的检查点） |
| `/data/codex` | Codex sessions |
| `/root/.cache/go-build` | shared Go build cache |
| `/root/.cache/golangci-lint` | shared golangci-lint cache |
| `/root/.cache/bb-ci` | BB fork 本地 CI 缓存（owner 自限） |
| `bb:threads` | BB thread directories |
| `bb:non-thread` | BB root non-thread entries |
| `docker:images` | Docker images |
| `docker:containers` | Docker containers |
| `docker:volumes` | Docker volumes |
| `docker:build-cache` | Docker build cache |
| `/data/bb-data` | BB |
| `/data/bb-data/thread-storage` | BB thread storage |
| `/root/.bb/*` | BB |
| `/data/system-tmp/oc-local-smoke-*` | opencraft |
| `/data/system-tmp/saiens_bundle*` | SaiensCreditSystemRails |
| `/data/system-tmp/saienscreditsystemrails_*` | SaiensCreditSystemRails |
| `/data/system-tmp/fast-feedback-rules-followup_*` | SaiensCreditSystemRails |
| `/data/system-tmp/scan-preview-drag-experiment_*` | SaiensCreditSystemRails |
<!-- /growth-fingerprints -->

## OpenCraft checkout 本地运行目录

- owner 是 opencraft，清理方是其 `npm run maintenance:local-runtime -- --apply`；主检出的删除仍由此 owner 命令处理。工作目录固定 `/data/code/opencraft`，包装入口为 upkeep 的 `scripts/opencraft_local_runtime.py`（默认预演，`--apply` 执行），Node 26.7.0。保存任务脚本逐字使用仓库的 `opencraft_local_runtime_run.sh`，该脚本只调用不可变快照中的入口；发布时核对快照字节与仓库一致。
- 扫描根显式固定为 checkout 的 `.local` 与 `.runtime`，进程根固定为宿主 `/proc`，不能继承测试 proc/root 覆盖。凭据、`team-credentials`/`credentials`/`private`、工作簿/Git 历史、审计记录、活进程 cwd/root/exe/maps/fd、Docker bind mount（含 stopped/created 容器）和显式保护根保留；无法完整检查进程、Docker、声明或指针时保留。删除前由 owner 重新检查声明、指针、引用与保护条件，无引用历史目录不按年龄等待。
- PR #670 已修复显式下载/暂存的生产端。`record-core-official`/`record-core-669-official` 使用临时 artifact workspace，结束或失败即收尾；验收凭据与小型 receipt 保留。维护工具单独检查 `.local/<owner>/compose/releases`，保留 `current` 和 `previous`，旧部署无 previous 时保留最新其他 release；缺失/无效/断链指针保留全部。过期 release 仍受凭据、其他链接、进程、容器和显式根保护。工作簿只回收 direct stage 中 `.opencraft-disposable.json` 明确登记且已完成验收的可重建产物，不删除工作簿本身、Git 历史、receipt 或恢复状态。
- 11-18 恢复契约沿用，11-28 owner 将旧 `.local/personal-relay` 整棵保护收窄为 20 个精确路径（以包装器 `PROTECTED_PATHS` 为执行清单）：`.runtime`、`.local/devcloud-secrets`（Git 树清理保存的密钥文件，2026-12-22 补入）、`.local/execution-separation`；`.local/personal-relay/` 下的 `__pycache__`、`deployment`、`releases`、`reports`、`private`、`current`、`artifacts`、`backups`；其 `compose/` 下的 `known_hosts`、`mason-env-new.json`、`site.env`、`compose.sh`、`migration-receipt.json`、`mason-smoke-expected.json`、`sync-codex-auth.py`、`compose.mason.yaml`、`migrate-mason-state.py`。外部额外保护根只追加。不得重新保护整个 personal-relay、compose 或 compose/releases，否则会阻止 owner 的细粒度回收。
- 每天 06:20 执行 owner apply，900 秒 BB 任务超时、owner 命令限时 700 秒、工作台扫描预算 150 秒，达限保留已完成的结果并报告未扫描余项；180 秒外层限时及 5 秒终止宽限继续兜底。枚举复用只读挂载表，删除前重新核对挂载与 Docker 引用。结果由 BB 保存 stdout/stderr/exit，owner 删除记录在 `.local/maintenance/local-runtime-retention.jsonl`。首次预演和执行已在 owner #670 维护记录中完成；后续按上述规则自动执行，不修改 opencraft 源码或绕过 owner 工具递归删除。
- **独立 agent 工作台** `/data/code/opencraft-workspace/.local` 不在上述 owner 命令的扫描根内。
  06:20 任务随后运行 `opencraft_workspace_trim.mjs`，按目录形态发现生成目录（如有包锁的依赖、
  Cargo 生成的 target、可证明由 Git 忽略的包构建目录及只有 .pyc 的缓存）；直属阶段含 steward 的子阶段。
  自动路径要求阶段和产物闲置至少 72 小时、无活引用、无宿主挂载、无 Git 跟踪文件及凭据/数据库。
  `.opencraft-disposable.json` 仍可声明整目录可丢弃，声明目录的产物闲置门槛仍为 7 天；工作簿、发布包、验收回执、恢复资料和
  凭据不登记、不按名字猜测。

## 包缓存

- `/data/.pnpm-store` 这类 package store 是 owner 管理的缓存，不是通用递归
  删除目标；按 owner 策略节逐版本调用 `pnpm store prune`，仅 pnpm store 写入命令阻塞，unknown 跳过；npm 和脚本进程不阻塞。

## Python 站点包

- pyenv 全局解释器的 site-packages 不按“目录大、名字像缓存”判死重：daemon 化
  的项目服务可能正在导入其中的包（2026-09-01 实证：lighthouse 的
  kb_vector_service.py 常驻导入 pyenv 3.12 的 torch/nvidia/triton）。卸载任何
  站点包前必须先跑 `./mo devcloud who-uses <路径>`（扫 /proc 的 exe/cwd/fd/maps），
  发现引用进程即停手、转 owner 决策；maps 里的 mmap 和 fd 一样算引用，
  “看起来没人用”不构成证据。回归检查：who-uses 对活进程必须能报出引用
  （活体探针；卸载动作无法离线固化测试）。

## 日志

- 每轮清理明细记录来源项目及归属证据（Git主checkout/远端项目、owner清单或制品标签），
  并按项目汇总移除数量与大小；证据不足写“未定位”。上游镜像repository只说明镜像来源，
  不能据此断言哪个本地项目使用过它。对象实占、镜像共享层显示大小与同期df净变化分别列示。

- `/var/log/messages`、`/var/log/cron` 归 logrotate/journald 管辖；绝不按
  `rm` 或 shell 重定向截断活跃日志。
- AnyDev 轮转文件 `trpc.log.bk-*` 是 owner 管理日志：轮转要有 age 与
  open-file 证据；当前 `trpc.log` 绝不视为可弃。

## 对账

- 下"只剩几个 GB"的结论前，先用可见 du 对账 df；Docker overlay 遍历超时
  时，把差额记为调查发现并改用 Docker metadata/owner 命令，绝不按路径删
  overlay 目录。

## 分析器要求

- 分析器必须暴露：有界 deep inventory、BuildKit 可回收字节、容器标签状态、
  `/proc/*/fd` deleted-open 证据，让每轮可横向比较；一次性测量留在
  `storage-audit.log`，不进规则。
- 分析器默认只读；保持 Mole 工作流：inspect → classify → preview → 执行
  一个 owner 批准的动作。
