# DevCloud 存储清理规则

linked 登记扫描不把 uv `sdists-vN` 目录中零字节的 `.git` 缓存占位文件当作登记失败；真实 Git 标记仍逐个核验。

BB Git worktree 环境以 BB 为 owner。环境与线程清单必须显式翻页，并用独立线程总数及未归档线程引用的环境 ID
核验完整性。清单异常必须报告并停止本轮删除；不能把缺失记录当成无线程。位于 BB worktree 环境根的路径按
provider 实例目录解析线程 ID；只要原线程仍未归档，即使它已切到其他环境，原路径也保留。无法确认线程归档
或环境归属时保留，交 BB owner 核对；独立 clone 清理不处理该 provider 存储。

linked 先处理有远端证明的普通 Git remove，再处理限时归档。Git 登记使用的 bind mount 路径拼写须和实际 Git 管理指针一致，并证实主仓和 gitdir 身份不变；不得修写登记或绕过 Git 拒绝。删前继续刷新 BB 环境和活进程证据，匹配到仍存在的环境重新做全量归属检查；短清单不可视为无线程。clone 发现允许盘内子树并发，但不按父目录 mtime 跳过其后代，避免漏掉新的引用和嵌套仓库。

增长计量对 linked worktree 使用 Git rev-parse --git-common-dir 归属主仓；工作树可以位于任意共享目录，不按所在路径推断 owner。普通目录仍按原指纹和项目源规则处理。

本机存储调查沉淀的持久规则，按目标分组，是磁盘侧分类与清理的唯一规则源。
设计原因、布局、决策和踩坑记录见
[DEVCLOUD_STORAGE_DESIGN](../../../../docs/DEVCLOUD_STORAGE_DESIGN.md)；
现行任务和复现见 [DEVCLOUD_AUTOMATION](../../../../docs/DEVCLOUD_AUTOMATION.md)。
新规则按 [本机账本与晋升条件](../../../../docs/DEVCLOUD_STORAGE_DESIGN.md#linux-devcloud-audit-ledger) 记账并晋升到这里。

## BB 宿主机升级备份

- 每天随 BB 原生存储任务盘点宿主机 `~/.local/state/{bb-cutover,bb-upgrades}`、`~/.local/share/bb/maintenance` 已知升级目录、`~/.local/opt/bb` 下的线程搜索发布和数据库备份。按目录修改时间只留最新一份，另留当前切换的 rollback CLI 文件；只处理已知命名的旧 rollback 项，不删 rollback 容器或其他文件。线程内的手工备份和 BB 运行数据不在规则内。
- 程序包保留运行中 host-daemon/CLI 引用的版本，以及最新成功 cutover 回执和 rollback CLI 共同确认的回滚版本。回执缺失、版本不一致或最新备份晚于回执时，本轮不删。候选逐项确认无进程 cwd、exe、打开文件和子挂载；删前再核路径身份和版本证据。仍有引用的旧包留到后续轮次。
- 报告逐项记录原目录 `du` 字节及结果；共享区段不可重复当作释放量，系统盘净变化单独用 `df` 记录。

## 保护规则的证据

- linked 工作树使用自己的 Git index；主检出 `index.lock` 不阻断其他 linked 工作树。
  工作树自己的 index 锁、其他既有 Git 操作保护照常；不删除或修改锁文件。

- 临时目录中的 PEM 仅对 Python 安装包自带的 `certifi/cacert.pem` 和
  `pip/_vendor/certifi/cacert.pem` 放行；须在对应包的物理 `RECORD` 中匹配路径、SHA-256 和大小，
  且没有私钥。其他 PEM 和既有凭据保护不变。
- 名称引用扫描不把 Chrome/Chromium 自带的 `ZxcvbnData` 文本词典作为配置；真实路径引用照查。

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
都先纳入每日盘点。BB 的 external worktree 删除缺活 cwd、闲置和实时恢复证明，继续使用现有 linked 判据。

## Git 本地 bundle 归档


- 满 30 天且其他脏树保护通过时，若 Git attributes 可能改写内容，Git 归档保存 HEAD、暂存树和
  stash；在本地 bundle 归档根的独立 `raw-*` 目录另存 `worktree.tar` 和回执。只打包通过
  原凭据规则的已改动和非忽略未跟踪普通文件，回执逐路径记录已跳过的凭据名文件、删除清单及
  SHA-256。先在临时目录试恢复并逐文件验 SHA-256，持久化后删前再核对源内容和归档身份。
  遇到原规则必须保护的凭据，仍保留整树。该 tar 同样不自动清理；独立 Git bundle 路线的
  linked 工作树仍不用 --force。

- 无合规远端归档目标、工作副本闲置满 30 天且其余 Git 清理保护均通过时，使用
  `/data/bb-archives/devcloud-git-bundles` 下的本地 bundle。该目录不自动清理。
  有合规远端时仍优先走已有推送流程；网络、认证或推送失败不当作确认没有合规远端。
  本地 bundle 不处理标记为备份、会话快照、Trash 的目录，也不处理工具自管的插件和包缓存 checkout；
  这些 Git 副本属于恢复数据或工具库存，不能替换成仅保留 Git 内容的归档。
  Issue Review、LightX Review、AgentFlow knowledge-cache 和 BMAD external-modules 的自管缓存也排除。
- 保存未获远端恢复证明的 refs；没有远端时保存全部 refs。始终保存原 HEAD，bundle
  自包含恢复所需历史。脏副本沿用临时 index 快照、stash 和原保护判据。
- 在独立空仓用 `git bundle verify` 核验，再验证包内容和 refs；持久化相邻的
  `receipt.json`（原路径、原 HEAD、refs、恢复命令）后才复核并移除。独立 clone
  沿用现有删前复核和删除路径；本地 bundle 路线下 linked 只用普通 `git worktree remove`，
  Git 拒绝脏工作树时保留已验证 bundle 和原树，不改动工作区或原 index。

- 本地打包前，若所有待归档 refs（含原 HEAD 和脏树快照）都能从同一份已核验 bundle，
  或另一仍保留且拥有独立对象存储的仓库恢复，则只保存 `*.reuse.json` 回执，记录已有副本、
  引用与恢复命令。仓库副本用专用 refs 固定对象，并由 sweep 保留；删除原树前复核该副本。
  无法证明全部覆盖时按原流程打包，`/data/system-tmp` 测试仓不因来源而排除。

- **用户 2026-12-21 批准（仅 `/data/system-tmp` 下的 clone，不含根本身）**：
  - 脏树和空仓的归档闲置门槛为 14 天，与规则 A 一致；干净但未推送的 clone 以及其他位置仍为 30 天。
  - 未填充的子模块指针（gitlink 没有 checkout，也没有 `.git/modules`）随快照提交按原 commit ID 保存。已填充的子模块仍保留整树。
  - 没有任何提交的空仓：用固定日期做一个无父的根提交，保存暂存区和工作区，同时保存仓里已有的 refs。恢复后是原来的未出生分支、暂存 index 和工作文件。
  - 用 `git clone --shared` 借用稳定仓库对象的 clone：被借仓库须不在 tmp、自身没有 alternates、不是浅仓、没有 promisor。bundle 只打包该仓库没有的对象；作为前置的提交用 `refs/devcloud-retained/bundle/<key>/prereq-*` 固定在该仓库。验证仓只借用该仓库的对象。回执的恢复命令先从该仓库取固定 refs，再取 bundle。
  - Git 不认的 `.git` 目录（缺 HEAD 或 config），以及 gitdir 已丢失的 gitfile，没有历史可保留，按普通目录处理。须同时满足：整树（含 `.git`）闲置 14 天，没有凭据名文件，没有 socket、FIFO 或设备文件，没有嵌套仓库。工作区文件（不含原 `.git`）打包到归档根下的 `plain-<key>/`，包含 `worktree.tar.gz`、带逐文件 SHA-256 的 manifest 和 receipt；回读逐项核对后才删除。没有文件的树直接删除。
  - 删除前：所有候选共用一次 BB 项目源、未销毁环境、进程和挂载快照，每 60 秒刷新；每一项再逐个复核元数据摘要、目录身份和 Git 标记。
  - 不变：含凭据改动的树保留，凭据不写入归档；活进程和未销毁 BB 环境的底线不变；归档永不自动删除。
  - 本地归档和恢复验证逐项进行；每项开始前，归档盘可用空间须容纳该项恢复大小（du）加 20 GiB，否则顺延；试恢复目录验证完立即删除（用户 2026-12-21 追加）。

## 本机可再生残留的长期授权

- **owner 2026-11-03**：「所有不是近期在用、可恢复的东西都能清理。」按本机现有年龄及引用判据，
  自动处理须同时满足：非近期在用（至少 72 小时，完整检查待清对象与相关活动）以及恢复性已验证
  （可重新下载、重新生成，或按已有 worktree 规则完成远端归档）。查询不明、扫描不完整或恢复校验失败时保留。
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
上去的吧」；长期做法写成 `$devcloud-storage-upkeep` 技能。**底线（owner 2026-11-04 原话）**：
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
- **2026-11-18最新方向：linked 与独立clone分开判定**：每天06:30（Asia/Shanghai）的同一launcher先回收遗弃BB环境（5分钟），再运行 `worktree_sweep.py` 的Git登记路径（15分钟），再运行 `git_tree_sweep.py` 的全盘独立clone路径（预演/执行各30分钟）；systemd整体硬限为均53分钟。`tmp_clone_sweep.py` CLI转发独立clone路径，旧两个文件的helper仅供兼容。新规则预演后按owner授权直接执行一次，改动留工作区，不提交。
  - **2026-11-19运行时CLI绑定**：launcher只接受BB script注入的BB_CLI，缺省时从bb-dev-server.service当前MainPID的exe安装包定位node_modules/bb-app/host-daemon/dist/bb；不存在或必需选项探测不通过，明确点名原因与下一步，拒绝启动，不使用PATH bb。以systemd --setenv传入worker；各Python阶段的command对bb重写为该绝对CLI，并覆盖陈旧子环境BB_CLI，禁止PATH兜底。JS入口的探针和阶段调用共用command_for，以同包bin/node启动，不依赖PATH的Node；缺解释器或非零探针保留具体错误。三份JSON/JSONL记录bb_cli，避免交互线程验证正确却在每日干净PATH下命中旧shim。
  - **2026-11-18遗弃BB环境（linked/clone共用）**：完整读取含hidden和archived的线程库存。有任一未归档线程的环境始终保护；不能用idle线程状态代替archivedAt。全部归档或没有线程，且环境/线程最后活动满24h，才解除环境保护。年龄取createdAt、updatedAt、archivedAt、latestAttentionAt、lastReadAt的最大值；缺失必需时间、未来/无效时间、运行/排队活动、未知库存均保留。BB已接受异步回收且仍在running/removing时继续保护，让provider完成；拒绝/failed则按Git兜底。此解除同时适用于clone的环境anchor和项目unknown兜底中的环境路径，其他引用与判定不变。
    每天先运行`bb_environment_sweep.py`（5分钟）再linked15分钟和clone30分钟，整体硬限53分钟。provider实际拥有路径（managed=true且有provider ID）时，用`bb environment cleanup <id> --json`请求BB回收，不加recover；BB自行执行teardown和目录/登记清理。该owner命令可能强制移除并停止cwd进程，因此调用前重读线程/环境，检查本地cwd、共享环境和工作文件至少24h未活动，避免影响活业务。路径型/managed=false（即使providerId=project-checkout）不调用cleanup，不直接改BB数据；BB拒绝回收的遗弃环境也不再提供保留证据，工作树仍过原linked/clone规则。
    cleanup返回成功只表示请求已接受；show观察destroyed才报已回收，否则报pending并在后续检查读回。BB原生delete对无provider的路径环境可仅记destroyed而不删目录，故不用它冒充磁盘清理。遗弃判定每次删除前重新读取，不把预演结果做永久豁免清单。
  - **linked worktree专用规则**：已知主仓库取BB项目source、BB环境所属仓库及最近一次完整两盘发现的Git路径（报告中的完整发现库存）；每轮重新向Git执行 `git worktree list --porcelain -z`，不在全盘通用判定里处理linked。完整clone扫描继续登记新发现的主仓库/linked marker，供下一次快速路径使用。
    仅当未locked、不是仍受保护的BB环境（非遗弃或正在回收，含环境路径落在该树内）、没有活进程cwd落在该树内、当前分支/ detached HEAD已有实时远端分支证明或已按原SHA归档核验、闲置满24小时，才从主仓库执行 `git worktree remove -- <登记路径>`，不加 `--force`。预演用Git status报告dirty/untracked，最终以Git remove是否接受为准；Git拒绝即保留并记录原因，无原始目录删除fallback。
    24小时活动证据只含工作树文件、它自己的gitdir及所在分支的ref/reflog；主仓库fetch或其他worktree的共同元数据活动不重置本树年龄。只证明当前分支/HEAD，不要求其他共享分支、tag或stash满足clone规则。归档仍使用允许的同主机个人/内部origin、`archive/git-tree/*`原SHA并远端核验，拒绝不改写历史；mono2不归档到GitHub。
    BB环境/cwd/登记/HEAD/24h活动在每项网络IO后、Git remove前复核，未知保留。名称引用、项目兜底、嵌套、alternates、HOME/XDG、配置/容器等全盘clone保护不用于linked；Git对ignored条目和子模块按自身remove语义处理。理由：linked的所有权和状态由主仓库登记及上述实时证据决定，不让clone的通用范围保护阻止Git管理自己的副本。
    每个主仓库随后执行 `git worktree prune --verbose`（预演加 `--dry-run`），仅由Git清理失效的登记；不直接删除残缺gitfile目录。无法解析的Git路径列为unresolved_mains/保留，主仓库自身仍走下面原clone保护。首次人工执行绑定专用完整预演 `--reviewed-preview`，报告schema_version=3、policy=linked。
  - **2026-11-25 owner 批准的脏副本归档（linked/clone）**：有未提交改动、未跟踪文件或 stash，
    且工作区、HEAD、index、reflog 的最新 mtime 距今至少 30 天（`/data/system-tmp` 下 14 天），才可走本例外；原有活跃保护照常适用。
    锁、进行中的 Git 操作、凭据、嵌套仓库、
    子模块（含残留的独立对象存储；`/data/system-tmp` 下未填充的子模块指针除外）、挂载、活进程、未销毁 BB 环境及 BB 项目源仍保留。原 index 不改；临时 index 保存暂存树
    和当前工作树（含未跟踪、排除 ignored），所有 stash 保留原 SHA；不能无损归档时保留。
    只推仓库自己的同一私有 origin（现场配置声明的内部 Git 主机，fetch/push 必须是同一仓库），
    mono2 不推 GitHub。推 `refs/archive/devcloud/<host>/<日期>/<路径哈希>` 下的唯一 ref，
    独立 `ls-remote` 核 SHA，报告写恢复命令。归档后复核树内容、登记、身份和活引用；
    只有已核验的脏 linked 副本走 Git 的 `worktree remove --force`，且路径祖先须受信任。
    干净 linked 仍不加 force；主仓共享的 stash 不会随干净 linked 副本删除。
    首批先分别完整预演，再绑定各阶段预演清单；缺目的地、推送失败、校验失败或状态变化一律保留。
  - **以下规则仅适用于独立clone，保持原严格策略不变**：全盘入口仍发现所有Git标记并把linked作为引用来源/已知主仓索引，但只把独立clone送入通用计划与删除路径；不套用旧131项路径白名单，自然闲置到期按原规则处理。
  - **发现**：物理遍历 `/` 和 `/data`，每根 `-xdev`，按 device/inode 去重，不跟随软链，
    跳过 `/proc /sys /dev /run`；没有深度、隐藏目录、项目路径或 BB thread-storage 排除。
    `.git` 为目录是独立 clone，为文件是 linked/gitfile；发现仓库后仍扫描其后代，包含 ignored 下的仓库。
    bare 仓库只作为引用来源。损坏 gitfile、gitdir 丢失、未登记 gitfile（含 submodule）均列出保留；`/data/system-tmp` 下 Git 不认的 `.git` 目录和 gitdir 丢失的 gitfile 例外，按「Git 本地 bundle 归档」中的普通目录规则处理。
  - **仅排除 owner 存储**：Docker 实时 data root、containerd、Nix/Guix store、npm `_cacache`、
    pnpm store、pip/uv 缓存、Cargo registry/git、Go module/VCS 与 Go/lint build 缓存；解析迁移软链的真实根。
    依赖容器 `node_modules/vendor/.venv/venv/__pypackages__` 仅在 package.json、Go/Composer/Bundler/Cargo 元数据、pyvenv.cfg 或 PEP 582 布局等 owner 证据存在时裁剪，pnpm 按版本/files 布局确认；仅同名目录仍遍历。
    理由：其中的 Git 结构是安装器/缓存的实现状态，生命周期归 owner 命令；整库删除会破坏依赖和工具复用。
    `.pyenv`、`.nvm` 等工具安装本身不按名称排除，依赖实际使用引用保护。排除路径及理由写入报告。
  - **占用保护**：BB 项目全部 source 路径、非遗弃或正在回收的未 destroyed 环境路径、原有忙碌/近期 BB 线程、
    进程 cwd/exe/fd/maps 与 PATH、`*_HOME/*_ROOT/*_DIR`，容器（含 stopped）挂载、挂载点、外部软链，
    shell 初始化文件、systemd 系统/用户单元、crontab、BB 自动化保存的命令引用，均保护包含该引用的工作树。
    引用父容器本身不等于引用其中每个子 clone；不借引用保护恢复路径白名单。未成功物化、无 path/instance 的
    error 环境不表示磁盘上有环境；有 provider input path 时仍保护该路径。其他 BB 路径未知整轮保留。
    shell 不执行；保留引号内空格，展开 HOME、普通变量赋值、默认/必填/替代参数（:-、:=、:?、:+）和已有 glob 匹配，动态路径赋值传播 unknown；for 序列同样先展开，命令替换保留原单词字面前缀。
    先替换已读取真实进程环境的全部可能值，以及自动化显式 env、确定的 BB 项目/环境 cwd；不臆造 BB 注入变量。
    系统 profile 的固定 `$(/绝对路径/go env GOPATH)` / GOROOT 仅以同一 Go 可执行文件的只读 `go env -json` 元数据替换，其他命令替换保持未知。
    **引用未知按可能范围保留**（暂停/过期一次性任务同样适用）：每个动态操作数分别取第一个未解析变量、glob 或命令替换之前的绝对字面前缀（纯 glob 无论有无匹配都建范围，无匹配 for 仍分析 body），
    保留前缀下及包含前缀的所有 Git 树；目录名中途截断的前缀按字节前缀匹配，软链和 `/tmp` bind alias 先归一父目录；未完成的最后组件保留拼写，并补充已有物理目标的子树范围。
    无前缀时，保留该自动化所属项目的 source checkout、未销毁环境 worktree，以及与Git源或项目元数据具有相同有效 remote URL 的 clone树；项目source为非Git容器时，只保护source点及项目登记环境的包含树，不保护容器后代，不从环境remote扩展其他项目。无source的remote-only项目仍按已知remote归属；source/环境/remote均无法定位才整体保留。
    URL 比较（含项目元数据）应用 Git fetch/push 重写，并统一常见 SSH/HTTPS 表示及网络 `.git` 后缀；本地只按物理路径及 `/.git` 地址归一，不把不同目录 foo/foo.git 合并，不使用已缓存远端 ref 代替恢复证明。
    只有既无前缀又无可定位项目时才因引用表达式未知整轮保留；完整库存/权限/进程扫描失败仍整轮保留。
    缺 HEAD 等残缺树自身保留；其可读 remote/URL rewrite 配置可在自建临时 bare Git 上下文解析，不写原仓库。条件 include、不可读配置或仍无法解析均整轮保留，不静默丢弃引用。报告逐条记录 source、expression、scope、prefixes、project_id 和 protected_paths，
    即使路径已被其他规则保护也列全；global_unresolved 点名全局阻断来源。scoped unknown 不使 complete=false，删除前所有复核复用相同范围策略。
    Python3 自动化按声明的解释器用 AST 只读分析，不把 Python 数据循环当 shell 未知路径；跟踪字面 Path、文件调用、有限 glob 循环、已观测环境及 BB 实际 cwd。对标准json.load/json.loads从可证明路径读取的当前≤1MiB普通JSON文件，只读解析字段及get值；校验读取前后文件身份，缺失/字段未知/解码定制/值被不可证明修改时回到unknown，不执行脚本或导入。已知helper的*args逐参数传播；不透明展开仍unknown。动态文件操作数没有可证明前缀时仍按项目兜底；不得通过执行 Python/shell 求值。原子写入的 with_suffix/with_name 保留已知目录，datetime.replace 不当作文件替换。每条未知包含自动化ID、名称、启停、最后运行时间/状态和实际保护路径；暂停任务同样适用。
  - **2026-11-17追加证据规则**：remote 的 owner/repo，或长度≥4且非通用词/纯版本号的目录名，出现在配置中即保留；
    匹配大小写归一的完整名称/路径组件，网络 .git 后缀归一，同remote的副本中，若有树已因非名称证据保留，名称引用归属该树，其余副本继续全部条件判定；不以名称证据循环满足另一名称引用。没有非名称保留副本时仍全部按歧义保留，不设置路径豁免。报告记录satisfied_by、other_reason、protected_by_name。
    配置范围为 passwd HOME 下一层 dotfiles、~/.config/**、/etc/** 的≤1MiB普通文本；跟随配置目录的软链并按物理目录去重，
    二进制、大文件、shell/editor历史及历史临时副本不是此处配置来源。读取失败不消费部分结果。
    活进程（含清理器自身）的cwd只保护包含cwd或根等于cwd的Git树，不保护cwd下面的树；HOME、XDG_*_HOME保护完整子树，若值为 /、挂载点（含物理别名）、或该进程真实 UID 的 passwd home，
    则仅保护该目录及其包含树，不把保护扩散到后代。普通 home 的子目录（如 ~/.config、~/.cache）仍保护子树；UID无passwd记录时保留较大的子树范围。
    清理器worker的cwd设为/；cwd=/data/code不再使该容器下全部仓库受保护，cwd位于某仓库内部仍保护该仓库。
  - **本轮执行授权条件**：旧034c预演131项的子集核验已于11-17完成，用于验证当次规则变更没有扩大范围；不作为日常候选白名单。闲置自然到期不需审批；tmux-resurrect/continuum、实例HOME下codebuddy、异源dmca/upstream和evidence仍受保护。本轮11-18三项引用规则收窄按本节开头的owner追加授权判定。
    满足本次规则来源核验即视为owner已审核通过：发布执行版、开启06:30并手动执行一次；发现其他规则被意外放宽时保留并回报。首批执行用 `--reviewed-preview <新完整预演>` 在任何归档/删除之前比较，
    有新候选先整批不执行；自然到期可自主重做完整预演后继续，意外规则扩大才恢复预演并回报。此比较是本批授权核验，不成为日后按路径白名单清理；后续06:30按同一全盘证据规则运行。
    owner核验的 account-limits/v0.3.2、devcloudtool/vim、bats-core-1.13.0 及 lighthouse-bak 不加路径例外；名称碰撞按上述同源归属规则处理；没有其他保留副本时才保留并说明。
  - **本地全条件**：所有非 `.git` 条目及 Git 元数据（含 FETCH_HEAD、ORIG_HEAD、refs 与 reflog）最新 mtime 满 7 天（168h），所有位置统一；
    用 Git porcelain 的 NUL 格式看全部 status。clone 仅当变动全部是未跟踪的可重建产物时，
    才按 clean 继续判其余条件：`node_modules`、`.venv`、`.next` 安装或生成目录的普通文件，
    以及 `dist`、`build`、`target` 内的已知编译制品、`__pycache__` 的字节码、
    `coverage` 的已知报告、`*.egg-info` 的生成元数据。仅有宽目录名不能证明任意文件可重建。
    Git 跟踪的变动、未跟踪源码/独有文件、凭据、软硬链接及类型未知项仍阻止删除；例如
    `node_modules` 内的本地 workspace 链接可能指向源码，不能当作安装包。linked 仍用原判据和 Git 最终判断。
    clone 还须无 stash、无进行中的 Git 操作/锁、无已填充子模块，
    ignored 中无凭据；`node_modules`、`vendor`、`.venv`、`site-packages` 和 pnpm
    `vN/{files,index}` 格式布局内的安装产物不参加 ignored 凭据探测，避免依赖自带测试证书锁住整树。
    仓库自身的 `.env`、`id_*`、`*.key` 等仍保护；没有主 checkout 同内容豁免。
    包含嵌套标记的父树仍保留；对子树，只有 `git rev-parse --show-toplevel` 证明
    父目录是其自己的 Git 工作树才适用嵌套规则。探针未知时保留子树；Git 已明确否定的
    标记单列报告，保留原标记，建议独立核查；不再把空 `.git` 当作拥有全部后代的仓库。
    在有效父树内，Git 登记同主仓或有效 remote 同源的子树继续判定其余条件；异源、无 remote 或关系
    未知仍保留以保护项目所有的克隆和取证快照。删前实时重验父 Git 根、common gitdir 和有效 fetch/push URL；
    多层逐界判断，不能以多 remote 跨过异源父树。
    主仓库还有登记 linked worktree 时保留；被其他发现仓库（含 bare）的 remote URL /
    pushurl（含 Git insteadOf/pushInsteadOf 展开后的全部有效 URL）/ alternates 引用时保留。借用对象的一方自身存在 `objects/info/alternates` 不构成保留理由；删除仅作用于借用方自己的目录，不会删除外部对象库。借用方仍须满足干净、7天、所有refs实时远端证明或先归档核SHA等全部条件；借用配置文件的近期mtime仍计为Git活动。主 checkout 仅在这些保护下判定，不再按路径或身份一律排除。
  - **恢复证明**：每个本地 branch、HEAD 和 tag 都要在实时远端上证明；tag 验 exact object SHA，
    branch/HEAD 可验位于实时远端分支历史。网络超时在既有预算内重试一次；网络、认证或权限未知
    仍保留且单列诊断。指向待删树自身/内部的 local/file remote 不算独立恢复证明；外部本地 remote 的
    包含仓库由完整 URL 引用索引保护，bare 库只作引用源。已证实路径不存在的 local/file remote 没有
    可恢复的 refs；排除后按未推送处理，不能用旧 tracking ref 代替实时证据。缺失 ref 只能向既有授权规则
    选出的个人命名空间或内部 origin 的 `archive/git-tree/*`
    推原始对象，逐 ref `ls-remote` 核 exact SHA；tag 用 tag ref，不能用压缩快照替代原历史，不 force push，
    mono2 不推 GitHub，无目的地/归档失败均保留。预演只查询，不推送。
  - **2026-11-19 owner 性能边界**：全盘发现、remote/alternates、配置/名称/容器/自动化引用库存在本轮完整建立一次并复用；报告global_inventory记开始、发现完成和引用完成的UTC时间。轮内新增但未活跃读取的全局消费者下轮发现；不做每树全盘重扫。owner确认候选已闲置7天，新增borrower仍可从已经证明/归档的远端恢复，接受此快照边界。
    每棵clone删除前实时重查：该树的进程cwd/fd/argv（含git clone --shared/--reference的源操作数；同时保留exe/maps/环境保护）、git status含untracked、stash及锁、该树每个refs/HEAD的实时远端或原SHA归档证明、是否已成为受保护BB环境。每树重新查询远端，不能复用上一树的远端证明。所有网络操作后再次核本地状态，再扫进程，实时mountinfo还须证明候选根及其后代无挂载（包含同设备bind mount），最后核物理身份并再次检查截止时间才fd-based删除。
    10 秒仍是性能目标；单棵删前复核用 120 秒上限，且不能超过剩余阶段预算。
    超时或证据未知仍保留；超时另外列出路径、实占及单棵/整轮超时类型。递归删除开始后不因时限中途取消，delete耗时单列，不把已删除报为保留。全局进程快照在启动本轮du前取得，避免计量进程污染占用保护；du随后与无依赖的全局引用/配置工作并发，全部结果在执行前汇合；原始SHA同目的地批量push并逐ref核验，不能压缩/force。execution_timings与execution_subprocess_seconds分列阶段/子命令成本，total不重复相加。clone整轮预算30分钟；此修订替代之前每sink重扫全机的规定。
  - **删除与复核**：按上述本轮快照和逐树实时证据执行；
    unknown 或预算不足即保留。linked 必须从主 checkout 调 `git worktree remove -- <path>`，不加 `--force`；
    文件系统根和挂载点只列出保留；clone 仅 fd-based 删除该目录，逐级打开 ancestor 时 O_NOFOLLOW，不跟随任何软链。预演与执行共用判定。
    不删除 BB 环境。每对象 JSON/JSONL 包含路径、类型、实占（失败为 null）、
    决定/原因、refs/SHA、归档证据和耗时；嵌套占用不相加冒充可回收量。完整发现或引用扫描失败整轮保留。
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
- **数据类不自动删**：会话（codex、bb-data）、凭据、在用数据库、命名卷、备份与迁移副本只列给 owner 决定。 `/data/opencraft-cd` 是 OpenCraft 的 Vela 复刻环境，内含会话与演练状态，仅计量，不列为自动清理目标。
- **2026-11-25 owner 批准的 BB 保留策略**：部署检查点保留当前成功部署和上一次成功部署，以版本或部署记录确认身份；旧检查点须确认无进程、配置或软链引用才可清理。目录 `~/.bb/deployment-checkpoints` 的物理路径为 `/data/root-migrated/agent-state/bb-deployment-checkpoints`，核对时也要查部署流程记录的实际检查点位置。BB 线程闲置 30 天自动归档（`archiveAfterDays=30`），`deleteAfterDays=null`、`deleteStorageOnArchive=false`，用 `bb storage retention` 核对线上策略和运行结果。

执行入口：`$devcloud-storage-upkeep` 的 `scripts/git_tree_sweep.py`、`scripts/docker_leftovers.py`、
`scripts/go_cache_trim.py`、`scripts/pnpm_store_prune.py`，默认预演；全盘 Git 按本轮子集条件核验后开启执行。全盘回归 `tests/test_git_tree_sweep.py`；旧 helper 回归：`tests/test_devcloud_storage_upkeep.py`（已合并删除、仅本地提交归档、WIP 快照、
凭据文件保留、进程占用保留、近期活动保留、凭据类 ignored 文件与主 checkout 不同内容则整树保留、
node_modules/虚拟环境内凭据不阻塞、ls-remote 失败保留、/proc 非退出错误整轮保留、docker ps/inspect
失败整轮保留、删除后同步处理精确匹配 BB 环境与拒绝/故障 fail-open、busy 锁跳过、retained_volumes 排除；go_cache_trim：`test_old_go_cache_entries_are_deleted`、
`test_recent_go_cache_entries_are_kept`、`test_non_matching_go_cache_names_are_kept`、
`test_go_cache_symlink_is_kept_and_target_is_untouched`、
`test_missing_go_cache_readme_deletes_nothing_and_exits_1`、`test_go_cache_dry_run_deletes_nothing`、
`test_go_cache_quiet_is_silent_when_nothing_is_deleted`）。定时任务现状以 `bb automation list` 为准。

## 盘点的计量与只读要求

### 水位刹车与增长归因（2026-11-14）

冷却避免同一波写入反复触发重扫，升到危险水位则及时重试。跳过运行中、查询结果未知和锁忙的任务，
防止 cron 与水位同时清理同一批对象。旧 tmp clone 入口已经退役，水位不再派发这个空操作。

每 15 分钟读取 `/` 与 `/data` 的 `statvfs` 可用字节；低于 150 GiB 预警、低于 50 GiB 危险。首次越线、warning→danger 升级或两小时冷却结束后照常派发。每盘仅在首次预警、danger 的每次派发、触发或运行查询失败、可用空间较上次成功通知又降低至少 20 GiB 时通知 DSH 报告线程 `thr_fzszc4xf2h`（只报告不处理，用户 2026-12-21 起替代协调线程；每日检查同此收件人）；其余 warning 派发无输出、退出 0。运行中或查询未知的任务仍跳过；恢复到 160 GiB 或以上才清除该盘状态；150 GiB 至不足 160 GiB 保留状态，不派发、不通知。clean-tmp 与 cron 共用 `clean_tmp_runner.py`，非阻塞锁由后台执行链持有到结束，两盘同时越线合并为同一 worker 顺序执行两根；新入口用 `-I`，旧执行器仍用 `-B`（同目录依赖）。路径、timeout、预算与 JSONL 记账只有一个入口。派发后先保存冷却，通知成功后记可用字节；旧状态缺采样时以下次静默派发的值作为临时基线。通知失败仍非零退出。`--dry-run` 仅打印计划，不写状态、不调用 BB 或包装器。有通知时 stdout 输出一行摘要，正常/冷却完全静默。每日07:00以全轮最多8并发、ionice空闲级计量，优先安排已登记的拆分子项；单根最多780秒、全轮840秒，BB超时900秒，须在07:30检查前结束。/data/docker不du，改Docker system df分类数值比较（镜像、容器、卷、构建缓存）；/data顶层未测根单列data_top_unknown。超时/失败/缺类不当0比较，历史保留30天。

thread-storage由一次物理du遍历拆成共享go-build、共享golangci-lint、thr_*真实目录合计（bb:threads）、非线程条目合计（bb:non-thread）；后者排除两共享Go缓存，包含共享缓存其他项与目录元数据。各项按下表登记归属。/data/bb-data、thread-storage、/data/system-tmp、/data/code与/root/.cache父根只进Top5、不重复报警；/data/code和/data/system-tmp分别计量直接子项，父根汇总不叠加嵌套指纹；失败标为partial，只加已测子项，不参与比较。独立du可能重复计入跨子项硬链接。/root/.cache仍以单次du遍历输出子项；两共享Go缓存也只观察，由每日检查第2项核≤100GiB与无超过1520分钟的哈希条目。`/root/.cache/bb-ci` 是 BB fork 本地 CI（`bb-codex-home-package/scripts/ci-docker.mjs`）的缓存，owner 每次运行自限（turbo≤4GiB、pnpm-store≤20GiB且删30天以上、workspaces删24h以上），不纳入本仓清理、不按增长告警；每日检查第6项仅在合计>30GiB或 workspaces 有超过48h的条目（owner 清理未运行）时报。unknown分项只在本次与前两次三样本有效、严格递增、累计≥3GiB时告警；缺测/缺项中断连续性，不足三样本明示insufficient_samples。已登记分项仍按单日>20GiB告警；Docker 镜像只观察体积，清理成功后的重新盘点发现仍符合旧批删除规则的标签才告警。前次无指标的新子项以0作合成基线进Top5并标baseline=new，告警只用真实历史，不把前次unknown改成0。

计量du固定LC_ALL=C；非零退出仅在stdout有本根合法总量、stderr每行全为条目消失（No such file or directory）时记ok，附vanished诊断行数与最多5条vanished_examples，不作为每日检查不符合。分项遍历只在扫描父根附备注，不重复计数。混有权限/I/O等错误、无本根合法总量、信号退出或超时仍记unknown；此例外只用于只读计量，不用于清理候选扫描。

- 同一对象跨扫描批次出现时，先按路径/物理身份合并；单独运行的`du`不跨调用去重硬链接，
  路径实占相加不能称文件系统物理下界或独占可回收量。登记worktree按目标device区分主checkout、
  附加worktree及异盘，再与output/ops/tmp父scope去重。未完成扫描是unknown，不是recent；
  已闭合删除证明为0不表示实际可回收量为0。未来可处理时间只从本轮精确对象证据推导，历史批次日期不复用。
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

## 历史执行器与旧报告

- **历史 worktree 执行器**：旧 `auto_o3pwesztbpg` 及 fork-maintenance 09:00 闲置工作区
  清理已于 2026-11-05 退役。72 小时/30 天门槛、分支治理、reflog 事件时间、总锁竞争、
  引用树指纹、工蜂身份等实现细节只用于解读旧报告，已移到设计文档「决策记录」与
  「经验教训」；现行 worktree 规则见上文 owner 2026-11-17 策略和 `git_tree_sweep.py`。
  当前保护以 2026-11-17 规则为准；旧的全量主 checkout 豁免与删除 BB 环境已被替代。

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
- 机器可读登记：`/data/metrics/ai-storage-maintenance/local-data-modes.json`
  （`retained_volumes` + `project_modes`）。`auto_clean.py` / `attribute_sources.py` 必须先读它，
  **retained 优先级高于容器引用与一切启发式**。
- **当前 retained：`lighthouse-ailab-mysql-data`**（Operations 共享主卷）。2026-09-17 状态：seed 实现已整合
  到本地主干 `0216358`（记录 `d04cc52`，clean commit 黄金 smoke 通过 build 238663998 / deploy 238665437），
  但 owner 明确“当前不要提前清理或扩大范围”，故**继续 retained**，解除需 owner 明示。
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
| `/data/bb-archives` | devcloud 存储维护的本地 git bundle 归档 |
| `/data/.pnpm-store` | pnpm store (pnpm_store_prune.py) |
| `/data/root-storage-20260912/root/.local/share/pnpm/store` | pnpm store (pnpm_store_prune.py) |
| `/data/root-storage-20260912/root/.local/share/cursor-agent/versions` | agent-cli-updates 更新器 |
| `/data/code/opencraft` | opencraft（owner maintenance:local-runtime；mole-linux 每日调度） |
| `/data/opencraft-cd` | opencraft Vela 复刻演练环境 |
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
- 11-18 恢复契约沿用，11-28 owner 将旧 `.local/personal-relay` 整棵保护收窄为 19 个精确路径（以包装器 `PROTECTED_PATHS` 为执行清单）：`.runtime`、`.local/execution-separation`；`.local/personal-relay/` 下的 `__pycache__`、`deployment`、`releases`、`reports`、`private`、`current`、`artifacts`、`backups`；其 `compose/` 下的 `known_hosts`、`mason-env-new.json`、`site.env`、`compose.sh`、`migration-receipt.json`、`mason-smoke-expected.json`、`sync-codex-auth.py`、`compose.mason.yaml`、`migrate-mason-state.py`。外部额外保护根只追加。不得重新保护整个 personal-relay、compose 或 compose/releases，否则会阻止 owner 的细粒度回收。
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

## 临时目录与 worktree

- **owner 2026-11-14 批准**：`/tmp` 即 `/data/system-tmp` 的 bind mount（数据盘），
  `/var/tmp` 是系统盘普通目录；两根普通项整树闲置 3 天、结构缓存满 24h，自动清理由
  每日北京时间 03:30 cron 与水位刹车共用不可变快照内 `clean_tmp_runner.py`（crontab `# devcloud-clean-tmp` 行）。包装器持 `/var/lib/devcloud-storage-upkeep/clean-tmp.lock`，子进程继承 fd，锁忙不等待；外层 timeout 1790 秒，
  顺序执行 `/usr/bin/python3 -B <执行器> clean-tmp --path <固定根> --execute --age-days 3 --json`，
  先 `/var/tmp`（内部预算 300 秒、timeout 325 秒），再 `/data/system-tmp`（内部预算 1400 秒、timeout 1435 秒），
  均 kill-after 10 秒，外层仍为 1790 秒。
  包装器加 `--dry-run` 即预览，不接受其他路径。
  `systemd-private-*`（及已有 `systemd-*`）始终跳过。普通项保留期 3 天。
  **用户 2026-12-21 批准（规则 A）**：仅 `/data/system-tmp`，整树（含目录、链接）最新 mtime 超过 14 天、且无活进程/挂载/inotify 引用时，“database or SQL data”“credential or backup”两条文件名拦截不再保留该项（实测其中真正的 SQLite/`.bak` 只有 0.36 GiB，其余是 `.env.example`、补丁、迁移 SQL 与测试密钥）；Git 状态仍交 Git 清扫，`/var/tmp` 与 3 天保留期不变，Mole 保护照旧。唯一执行器为固定部署版
  `/data/tools/devcloud-maintenance/releases/2c5c10d280dc648f/bin/devcloud.py`；上一版
  `2825c1d66d4a55f2`、`64a16a707b7a1da1`、`cbb5caf329a61b57` 及旧版 `7ca528d7c5f3f004`、`df3e2b353d8e1c72`（仅 /tmp）、
  `f1e330c325c73fd0`、`1c2d71d3ab21cc79` 保留作回滚。后续升级先验收新快照，再同步 cron、
  水位入口与每日 DSH 检查，不执行共享工作区。
- **systemd-tmpfiles 自 2026-11-04 起不再按年龄清理 `/tmp`**：`/etc/tmpfiles.d/tmp.conf` 为
  `q /tmp 0700 root root -`（age 一栏为 `-`）。原 3d 规则逐个文件删除，曾把闲置 worktree 里的已跟踪
  文件删掉（32 个 /tmp worktree 中 7 个受损）；遇到孤立 FIFO 时还会卡死，10-30 起整个 tmpfiles 清理
  因此停过 4 天 20 小时。活体探针：`systemd-tmpfiles --cat-config | grep -E '^q /tmp '`。
- 升级必须新建快照：目录名 = `manifest.json` 规范化内容的 sha256 前 16 位，全部文件逐项
  记录 sha256 与 mode，目录/文件置只读；验收 = 清单复算 + 两根真实预览，再改 cron 与水位入口，
  按需同步每日 DSH 检查（改完回读核对）。
  回归：`tests/test_devcloud_cleanup.py::test_policy_shards_cover_every_candidate_exactly_once`
  与 `::test_policy_shard_refusal_discards_the_whole_candidate_set`。
- 2026-11-04 的分片吞吐验证、容量统计口径修正和旧快照升级过程只用于解读历史报告，
  已移到设计文档「决策记录」和「经验教训」；现行预算、分片和容量规则见本节和
  `/data/tools/devcloud-maintenance/releases/2c5c10d280dc648f/` 的部署清单。
- 容量统计固定用 statvfs：总量 `f_blocks`、物理空闲 `f_bfree`、普通可用 `f_bavail`，
  保留差额为 `f_bfree - f_bavail`；同时输出物理已用与含保留块的占用百分比，不能混用分母。
  零、负或不一致容量拒绝；`used_percent` 兼容字段明确表示物理已用。
- 策略阶段逐候选约 50ms（`validate_path_for_deletion` ~25ms + `should_protect_path` ~17ms），
  候选数上千后**禁止**用「按大小取前缀」省时间：绝大多数候选会被策略拒绝，取前缀会让允许项
  永远排不进来。只能分片并行（`POLICY_SHARDS`），任一分支片失败或超时必须整轮 fail-closed，
  不得接受部分结果。
- 清理器要求数据盘和别名身份正确，根及祖先为 root 所有且不对其他用户可写。
  `/var/tmp` 是唯一例外：根本身允许 sticky 写权限，祖先仍须可信，必须在系统盘且不是挂载点；
  所有候选仍须 root 所有且不对其他用户可写。隔离区分别为
  `/data/metrics/devcloud-maintenance/` 和 `/var/lib/devcloud-maintenance/`，均在源文件系统且祖先可信。
  完整扫描检查 cwd/exe/fd/maps、绝对 argv、各 mount namespace 和 inotify；
  证据未知则拒绝。Mole 保护与用户 whitelist 同时约束原路径、/tmp 别名和删除入口。
- **临时项目录和文件的证据**：
  - 入口是软链时保留：该入口未绑定已批准物理子项。物理子树中的普通软链只解除链接、不访问目标；
    `.git`、凭据名和近期 mtime 等仍按目录项本身检查。硬链接只 unlink 本目录项，不改其他名字或文件内容；
    只有树内包含某 inode 的全部链接时才把它的块计一次，外部链接仍在时不申报它的块。
  - 其他 UID 的对象保留，避免替其他账号删除数据；对组或其他用户可写的非软链保留，
    避免在 root 扫描、隔离和删除期间被外部账号改写或替换。普通软链的 Linux mode 不是写权限。
    挂载树保留，避免清理穿过文件系统或 bind 边界。
  - FIFO、设备和 Unix socket 本身不证明有人使用。FIFO/设备用通常的进程引用及 inotify 检查；
    socket 还以各可见活进程网络 namespace 的 Unix socket 内核表核 VFS 设备和 inode，
    所以改名或临时路径别名不会漏掉仍绑定的地址。探针拒绝、截断或无法完成时保留该 socket 树；
    隔离后及真实删除前重新检查。只 unlink 节点，不打开 FIFO 或设备、不跟随软链。
  - `.git` 和 bare Git 标记继续保留，因为临时清理不能证明 refs 已恢复；由 06:30 的 linked/clone 路径判定。
    凭据、备份、补丁和原始数据库或转储可能是唯一副本；`.db` / SQLite、journals 和 SQL 文件不因三天没开
    就变成可重建内容。测试库如要自动清理，应由其生成器证明专用位置、可重建 schema/fixture 和运行状态，
    不能用通用扩展名、目录名或 mtime 推断。pnpm v11 owner 索引仍用既有结构缓存契约。
  - 普通树有近期写入时整树保留，避免删除仍跨多个文件工作的任务或破坏同一批产物；持续写入的生产者应自己
    轮转自己的产物。系统私有运行目录、X11/ICE IPC 与 staging 收据也是独立生命周期，不交通用扫描。
    Playwright 浏览器 profile 可能含 Cookie/会话库；DSH、CodeBuddy 的 daemon 以及 Node addon
    运行目录仍由其生产者管理，不能因某次探针没看到打开文件就用通用清理替代。
- **结构缓存按整目录闲置 24h**：仅两批准根的非符号链接直接物理子项可执行。普通项仍为 3 天；
  精确匹配的 Go build cache、pnpm store、Node compile cache 以树内最新普通文件 mtime 判 24h，不用根 mtime。
  Go 要求固定 README 首行、完整 00–ff 桶、对应哈希的 -a/-d 产物；pnpm 要求版本目录及 files、index/metadata
  布局（v3 内嵌 *-index.json，v11 可为 SQLite index.db），校验桶、文件、已知元数据；Node 要求官方
  版本–架构–V8 tag–uid 目录与 8 位十六进制文件。识别不出走原规则；混入仓库、凭据、未知内容或非空
  pnpm 部分安装树则保留。软链、特殊文件不符合这些缓存的已知布局；普通文件硬链接可按上述规则解除。
  foreign owner、外部可写内容、挂载、inotify 仍保留。
- **批量 /proc 快照与吞吐**：每批最多 128 项共用一次完整 PID/starttime/引用快照，未知整批拒绝。
  owner 2026-11-14 明确授权：隔离后和 Mole 最终 sink 逐项只增量检查新增或 starttime 变化的 PID；
  既有 PID 的可变引用不重扫。所有新增探针 unknown 仍拒绝；每项删除前重核结构、年龄、物理身份与完整指纹，
  仍经 Mole dry-run 和最终 guard。最多 8 项并发；取消信号停止排队、终止 Mole 子进程组、恢复在途隔离项再退出，
  遗留隔离项阻止下一轮。完整计划扫描上限 240 秒，单普通树计划扫描 5 秒、隔离前复核 20 秒，
  结构缓存树 60 秒。隔离前单项超时保留原路径并继续，整轮预算超时仍报错；不设数量上限，余项递延。
  读取 /proc 时进程退出窗口错误只在有界复核证实消失、僵尸或 PID 重用时视为退出，证据仍不全则拒绝。
- Git 工作树统一由每日 06:30 的 `git_tree_sweep.py`（模式按本轮授权条件），旧 06:45 任务停用；
  不再补删 BB 环境，pnpm 每周日 05:30 逐版本 owner prune。
- 每日账本 `/data/metrics/devcloud-clean-tmp.log`：intent/deleted/skipped/failed 事件与每根各一条
  summary 分开，`path` 区分两个根；错误日志为同名 `.stderr.log`。summary 记录两盘前后容量和
  部分失败，失败非零。复核发现活引用或候选变化时保留该项，已隔离项先恢复原名，再继续后续批次。
  逐项记跳过原因，按 `skipped`/`skipped_reasons` 汇总，扫描阶段的过滤另记 `scan_skipped`。
  Mole 拒绝、I/O 或恢复失败时逐项写错误，已发批次收尾后停止发下一批。summary 还记录 cache_roots（路径、类型、allocated bytes、
  最新文件 mtime）、relaxed_candidates 及 deleted_bytes；删除事件用 relaxed_rules 标明放宽项，组合互斥汇总。logrotate 每日检查，保留 14 份/最长 30 天、
  5 MiB 检查阈值，不截断活跃日志。回归：`tests/test_devcloud_cleanup.py`；本机
  挂载与真实 Mole 路由另以专属测试文件验收，结果入 `storage-audit.log`。
- 每日 DSH 检查只读两根 summary、比较容量并解释增长，必要时预览同一执行器；
  没有第二套删除流程，也不执行迁移。当前告警线是 `/` 与 `/data` 普通可用都不少于
  150 GiB；旧的 70% 报告线见设计文档「决策记录」。/tmp 清理释放数据盘，/var/tmp 释放系统盘。
  `/etc/tmpfiles.d/tmp.conf` 继续遮蔽系统默认 `/var/tmp` 30 天规则，禁止恢复逐文件年龄清理。
  每日 DSH 检查第 3 项分别核对两个根最近一次 03:30 后的 summary，均需 complete/ok、failed=0。
- `/data/tmp` 和其他测试产物需要结合 owner、持久数据及活动证据逐项审查；
  年龄和无进程引用不足以授权删除；目录叫 `tmp` 不构成可弃证据。

### 历史 worktree 巡检规则（仅供解读旧报告）

旧 `patrol_worktrees.py --execute` 和 `cleanup_worktrees.py` 的流程已退役；7 天/分支政策、
工蜂 MR 核验、执行器 token、`--sweep-only` 等细节只用于解读旧报告，已移到设计文档
「决策记录」和「经验教训」。现行入口是 `git_tree_sweep.py`，规则见上文 owner 2026-11-17
策略；旧报告不构成删除授权。

- 含 submodule 的工作树不进入自动执行：git 会拒绝非 `--force` 的 `worktree remove`。
  不得改用 `--force`，也不得先 `git submodule deinit`——后者要先改动工作树，属 owner 决策。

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

linked年龄补充：计算工作树文件/目录和自身gitdir的实际文件（index、HEAD、FETCH_HEAD、reflog等）mtime，不以Git管理目录自身mtime作为活动。实测3棵mono2树仅管理目录被临时锁/探针刷新，实际文件均旧于24h；目录mtime不应使它们永久刷活。此修正只用于linked，clone保持原7天全部元数据规则。
