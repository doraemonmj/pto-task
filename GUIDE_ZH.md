# TaskQueue 使用说明

[提交任务](#提交) · [查看队列](#查看) · [管理队列](#管理) · [时间参数](#时间参数) · [管理员部署](#管理员部署) · [仓库结构](README.md#repository-layout)

[配置项说明](docs/administration.md)和[配置模板](config/)列出了服务器默认值。

共享 NPU 机器的任务队列。提交你的命令，系统给你分一张卡并锁住，不用再和别人抢。

GitHub Actions 中（`GITHUB_ACTIONS=true`）的 `task-submit --run` 自动跟随等待客户端
的生命周期，无需修改 workflow 或提供 Token。daemon 在每轮队列检查中核对客户端
PID、进程启动时间和主机启动标识；客户端被强杀、变为僵尸或已被其他进程替代时，
排队任务直接取消，运行任务通过现有 TERM/KILL 和后代清理流程终止，结果记录
`CANCEL_REASON=client_lost`。维护期间及并发槽已满时仍会回收；取消请求跨调度切换
保留，重复请求不会延长强杀宽限期。任务清理完成后才释放并发槽。
普通终端、未使用 `--run` 的异步提交和旧任务保持原有行为；后续 `--wait` 不转移
原客户端的归属。此机制只检查本机进程，如果 CI 已标记取消但等待客户端仍存活，
不能据此识别平台状态，仍由 `--max-time` 限制执行时长。更新客户端和 daemon 后，
新提交的任务才会启用此机制。

## 管理员部署

**先本地验证，再通过 PR 合入 `pypto-tools/npu-taskqueue` 的 `main`。所有服务器只部署主仓主线版本。**
合入本身不代表要部署。首次安装、手动升级、热修复、自动更新和回退都遵守这条约定。

### 共享主机权限检查

如果要求所有 NPU 任务都经过队列，管理员还需限制用户在队列外直接用卡。
`setup.sh` 和 `deploy.sh` 不会自动收回用户已有的权限。

- 将普通提交用户移出 `HwHiAiUser` 组，保留该组供调度器临时授权。
  核对 NPU 设备节点的属组、权限和 ACL，收回其他直接用卡权限。
- 将 root、无限制的 `sudo` 和宿主机 Docker 控制权限留给管理员。
  同时检查 `docker` 组成员和 Docker 套接字的访问权限。
- 只允许管理员修改队列程序、配置和 systemd 单元。保留下文所述的共享目录和锁文件权限。

调整用户组后，用新登录会话复核权限，已有进程可能仍保留原来的组权限。
在默认 `HwHiAiUser` 模式下，**普通宿主机任务即使指定 `--no-device` 也会获得 NPU 设备组权限**。
队列锁无法强制进程只访问分配到的卡。`DOCKER_ONLY=true` 也只约束经队列提交的任务。

### 安装与升级

1. 部署前按[部署指南](docs/deployment.md)从主仓获取干净的主线副本，记录完整提交 SHA。同一批机器使用同一 SHA，途中主线有新提交留到下一批。
2. 离线传输从该副本执行 `git bundle create ../queue.bundle refs/heads/main`，目标机执行
   `git clone --branch main queue.bundle queue-release`。进入目录核对 `git rev-parse HEAD` 与记录一致，且 `git status --porcelain` 输出为空。禁止部署开发分支、PR head、个人 fork 或临时补丁。回退使用此前验证过的主线提交。
3. 引入短 ID 前先让资源守护和巡检兼容新旧 ID。每台激活后核对 `task-submit --version` 与
   `task-submit --monitor --json` 最新快照中的 `producer.version`，两者都应等于目标 SHA。若不一致，先排查再继续下一台。

普通监控账号可用 `task-submit --monitor --json` 或 `pto-task --monitor --json`
读取整机、所有提交用户的资源摘要，无需 sudo。占用与预留分别表达；过期、离线和
权限失败会明确标记，不能当成全部空闲。查询不受当前项目或设备池环境变量影响。
字段、失败语义及安全升级步骤见 [本地监控接口](docs/task-submit-monitor-api.md)。

卡时接口 `task-submit --usage-monitor --json` 使用任务提交时保存、daemon 接管时
校验的 UID。短任务、失败、超时、终止和重启恢复都保留提交者身份。root 执行不会
把卡时归给 root。完成记录和历史归档也保留 UID，pto-btop 接口无需修改。
运行中任务的提交限额也按已核验的提交者计算。旧历史缺失 UID 时显示未知，只有同一任务存在可信记录时才补齐。
通过现有安全升级流程更新并重启 daemon 后，新接管的任务才使用完整记录链路。

首次安装和后续手动升级都只需一条命令；它会初始化但不覆盖已有配置，完成
程序安装、调度器激活、开机自启和状态验证：

```bash
sudo bash deploy.sh
```

在交互式终端首次执行时，部署脚本会询问本机 NPU 卡数量和最大并发数；直接
回车即可接受自动检测/推荐值。无人值守部署可加 `--non-interactive`，也可以用
`--available-devices` 和 `--max-concurrent` 直接指定而不回答问题。

部署时会一次性创建完整运行目录，不依赖首个用户在使用过程中临时创建：

```text
/home/pypto-tools/pto-task/
├── app/
├── config/                 # taskqueue.conf、pypto-env.conf
├── state/{pending,running,done,locks,kill,fifo,usage}/
├── logs/
└── tmp/
```

重复部署会保留配置和队列数据，同时校正 `pending/`、`locks/`、`kill/`、
`fifo/` 等多用户共享目录及已有设备锁的权限。管理目录和锁文件统一由
`root:root` 持有；共享目录为 `1777`，设备锁为 `0666`，所以所有用户都能使用，
也不需要普通用户修改锁权限。部署会按照最终卡列表预先创建每张卡的持久锁文件，
后续任务只打开并复用同一个锁，不再由首个用户创建。

部署还会安装 `pypto-setup`，用于查看或载入 pypto 公共组件路径：

```bash
pypto-setup
eval "$(pypto-setup --export)"
```

主机公共配置位于 `<tools-root>/pto-task/config/pypto-env.conf`，首次部署时创建，
后续升级不会覆盖。已经导出的同名环境变量优先；普通用户也可通过
`~/.config/pypto-env.conf` 覆盖主机默认值。支持 `PTOAS_ROOT`、
`ASCEND_HOME_PATH`、`GCC15_ROOT`、`CLANG_FORMAT` 和 `MODELS_ROOT`；其中
`GCC15_ROOT` 默认留空，仅在服务器确实安装了共用 GCC 15 时配置。

常用配置可以直接随部署命令传入，不必手改配置文件：

```bash
sudo bash deploy.sh --max-concurrent 8 --available-devices 0,1,2,3 \
  --ptoas-base /usr/local/ptoas --task-execution-mode HwHiAiUser
```

调度策略由 root 管理的独立模块提供。默认的 `backfill` 与历史行为一致：暂时
无法获得设备的任务不会阻塞后面可运行的任务。若要避免持续到来的少卡任务让
多卡任务一直凑不齐卡，可启用 `pool_aware_reservation`（卡池感知预约）：最老的
多卡任务暂时凑不齐卡时，保护它由 `task-submit.conf` 算出的有效卡池，让已运行
任务释放的卡自然积累。
后续任务若能从保护范围之外找到足够的空卡仍可运行；无卡任务也可运行，但会为
多卡任务保留一个并发槽。

```bash
# 历史吞吐优先策略
SCHEDULER_MODE="backfill"

# 或：卡池感知预约策略（修改后需重启 daemon）
SCHEDULER_MODE="pool_aware_reservation"
POOL_AWARE_RESERVATION_MIN_DEVICES=2
```

`POOL_AWARE_RESERVATION_MIN_DEVICES` 指定从几卡任务开始触发预约，必须不小于
2；例如设为 `4` 时，2 卡任务仍按普通回填处理，4 卡及以上任务可建立预约。攒卡不会
终止已经运行的任务，因此实际等待时间仍取决于这些任务何时结束。同一 auto
范围有 5 张空卡时，3 卡任务启动后，后面的 2 卡任务可使用剩余 2 张；若前面是
4 卡任务，后面的 2 卡任务会因只剩 1 张而继续等待。

未知模式会导致 daemon 拒绝启动，不会静默切换策略。
调度模式在 daemon 启动时读取；切换时应先等待 pending 和 running 队列为空，
再重启服务，避免重启过程终止正在执行的任务。

调度实现由公共规划核心 [`src/schedulers/_core.sh`](src/schedulers/_core.sh) 和独立策略模块组成。公共核心统一
计算 pending 顺序（由 [`src/schedulers/_priority.sh`](src/schedulers/_priority.sh) 提供优先授权账本，按
`PRIORITY_AGING_SECONDS` 让老化任务与授权任务进入同一优先批次）、读取任务设备
快照、执行 8 卡与总并发限制，并在真正认领任务前重新校验设备数、有效卡池和当前
占用；策略模块只通过 `start`、`defer`、`stop` 返回决策，不能移动队列文件或启动
进程。当前两个策略都使用模块 API v2。

新增策略只需增加安全命名的 `src/schedulers/<模式名>.sh`，声明
`SCHEDULER_MODULE_API_VERSION=2`、与文件名一致的 `SCHEDULER_MODULE_NAME`，并实现
`scheduler_consider_task`；安装脚本会自动安装仓库中的调度文件，不需要修改 daemon
的模式列表。下划线开头的 `_core.sh` 与 `_priority.sh` 都不是可选调度模式。所有
已安装调度文件继续要求由 root 拥有且不能被组或其他用户写入。

支持原地升级后，执行 `sudo bash deploy.sh` 会暂缓派发新任务，调度器在两轮派发之间
载入新版。升级期间可以继续提交，已有任务保留排队时间和顺序，运行任务沿用原进程和设备锁。
同时执行 `task-submit --devices` 修改白名单时，通知调度器的步骤会等升级完成。
若候选版本预检失败或切换请求超时并已撤销，原调度器继续运行。
首次从旧版迁移时，需等排队和运行任务全部结束后再执行部署命令。
直接执行 `systemctl restart pto-task` 仍会终止运行任务。
旧版 `/etc/taskqueue.conf` 中安全的 `BASE_DIR` 和 `MAX_CONCURRENT` 会自动迁移，
`taskqueue.service` 也保留为 `pto-task.service` 的兼容名称。

**服务器定时检查和主仓自动发布默认都关闭。** 如需开启本机定时检查，执行
`sudo bash deploy.sh --enable-auto-update`。后续手动升级也要带这个参数。
执行 `sudo bash deploy.sh` 或加上 `--disable-auto-update` 会关闭定时器。
自动升级会保留已启用的设置。

开启后，定时器每天北京时间 03:37 检查一次，随机延迟最多 20 分钟。
在 `config/repo-auto-update.env` 中保持 `REPO_AUTO_UPDATE_REPOSITORY` 指向主仓，
`REPO_AUTO_UPDATE_BRANCH=main`。多机统一发布时使用下文的固定主线版本。
每次检查都拉取主线的最新提交，并从同一提交读取
`update/rollout.json`。主仓清单默认将 `enabled` 设为 `false`，已开启定时检查的
服务器也会跳过部署。维护者将 `enabled` 设为 `true` 后，只有已开启定时检查的
服务器会自动更新。默认清单中 `track_branch` 为 `true`，`target` 为空。
验证和安装使用同一个提交。期间新合入的提交留到下次检查。已安装的版本会跳过，
分支只能向前更新，日常合入无需修改清单或递增 `sequence`。如果验证期间手动部署了
更新的版本，自动更新会在安装前重新检查本机版本，避免覆盖手动升级。

将清单的 `enabled` 改回 `false` 可以暂停发布。
如需固定版本，将 `track_branch` 设为 `false`，将 `target` 设为分支上的完整提交 ID，
并递增 `sequence`。回退还需显式设置 `allow_rollback` 为 `true`。
旧版更新器读到空 `target` 会跳过更新。要跟随主线，需手动部署一次新版并显式开启。

候选版本由 `config/repo-auto-update.env` 指定的非 root 用户（默认 `daemon`）运行测试。
验证通过后，兼容的调度器按上述流程原地升级。旧版迁移会暂停提交，每 5 分钟检查一次
队列是否清空，最多等待 2 小时。激活失败可重试，原本已停止的调度器不会自动启动。
本地任务配置、队列、日志和 `<tools-root>/pto-task/update/` 下的发布记录都会保留。
用 `task-submit --version` 查看安装版本，用 `logs/auto-update.log` 排查部署问题。
仓库默认由 root 拉取。如需代理，可在同一配置中设置 `REPO_AUTO_UPDATE_FETCH_USER`
和 `REPO_AUTO_UPDATE_FETCH_ALL_PROXY`。主仓代码以 root 权限安装，请严格控制合入权限。

如果某台共享开发服务器需要限制 8 卡用例并发，可仅在该机的
`/home/pypto-tools/pto-task/config/taskqueue.conf` 中设置：

```bash
MAX_CONCURRENT_8_CARD_TASKS=1
```

默认值为 `0`（关闭），其他服务器自动更新代码后不会自动开启。开启后，
已有一个 8 卡用例运行时，后续 8 卡用例保持 pending；daemon 会跳过它
继续调度后面的小卡任务。

## 提交

### 编译与上板分开

提交前检查脚本有没有隐式编译。先在占卡任务外编译、生成输入，成功后才提交
需要设备的运行阶段，任务结束后再汇总。需要排队的 CPU 步骤用 `--no-device`。
无法分离的 JIT 编译应说明限制，不要虚构 compile-only/run-only 参数。
架构预检、npu-smi、DCMI、ACL 初始化仍须放在占卡作业内。

### 开发容器按需用卡

管理员启用后，普通用户在宿主机运行 `task-submit --dev my-image:v1`。
每个宿主机 UID 可打开一个开发会话。多人可同时使用同一镜像，各有独立的容器和工作区。
开发会话使用 CPU，不占 NPU，也不计入 `MAX_CONCURRENT`。没有空闲或总时长限制。
在容器内编译、编辑、准备输入，只把需要设备的命令交给队列。

```bash
cd /workspace/project
cmake --build build -j 8
task-submit --device auto --run 'python test.py'
task-submit --device auto --device-num 2 --max-time 600 --run '.venv/bin/python multi.py'
```

用卡从显式提交并拿到分配后开始。直接运行 `python test.py` 无法触发分配。
开发容器通过专用 Unix 套接字把请求传给宿主机的原提交用户。队列统一排卡、
加锁，按相同镜像和当前子目录启动临时计算容器。日志与退出码返回开发终端。
即使计算命令处于空闲状态，分配的卡也保持独占。正常结束、取消或超时后，
调度器确认计算容器已删除才允许复用这些卡。Docker 不可用时保留占用并重试。
开发终端继续可用，输入 `exit` 关闭。原地升级调度器或重启接收新连接的服务时，
已建立的开发会话和正在执行的命令可以继续。宿主机客户端退出或整个守护进程停止时
会结束会话。会话监管进程异常退出后，服务会自动检查并清理遗留容器。

需要断开 SSH 后继续使用时，在宿主机上用 `tmux` 保持开发客户端运行。
例如执行 `tmux new -s npu-dev 'task-submit --dev my-image:v1'`，按 Ctrl+B 再按 D 分离。
下次连接同一台宿主机后，运行 `tmux attach -t npu-dev` 返回原来的开发终端。

容器内 `--run` 断连会取消等待中或执行中的任务。异步提交可省略 `--run`，
再用 `task-submit --wait ID` 查收结果。支持 `--list`、`--devices`、`--status`、
`--log`、`--why`、`--cancel`、`--kill`、`--timeout` 和 `--env KEY=VALUE`。
计算容器没有提交套接字，无法再次排队。用卡命令默认 300 秒，取请求、用户、
主机和容器限制中最短的正时限。`--max-time 0` 也受容器硬上限约束。
限时任务从宿主机启动执行进程时计时，锁等待和容器启动也消耗时间。宿主机与容器
使用同一截止时间。即使宿主机的监管进程全部退出，容器仍会按剩余时间终止命令。
如果回收期间 Docker 服务不可用，重新分配卡还需等待服务恢复和清理确认。
普通任务和容器任务的监管进程意外退出后，调度器会取消仍在运行的任务，
并在结果中记录 `supervisor_lost`。仅重启调度器且监管进程仍存活时，任务可以继续。

两个容器使用相同的 `/workspace`，它也是 `HOME`。将虚拟环境、代码和编译产物
放在该目录下。可使用镜像内依赖或离线安装包。进程、临时环境变量和写在其他目录的
内容各自独立。容器命令不会自动追加设备参数，需要物理分配列表时读取 `$TASK_DEVICE`。

管理员在安装目录的 `config/taskqueue.conf` 配置本地镜像及工作区。例如

```bash
DOCKER_IMAGES="my-image:v1"
DOCKER_WORKSPACE_ROOT="/srv/task-workspaces"
DOCKER_MAX_TIME_HARD_CAP=3600
DOCKER_ONLY=false
```

准备 `/srv/task-workspaces/<用户名>` 实体目录，归对应用户所有。工作区根目录及其
所有上级目录归 root 所有，组和其他用户不可写，不经过软链接。镜像需有 `/bin/bash`，
开发容器还需 `/usr/bin/python3`。限时任务的镜像需提供 GNU `/usr/bin/timeout`，
并通过 `/proc/uptime` 读取宿主机启动时钟。建议固定镜像摘要。宿主机需要 Python 3.9+、
`/usr/bin/docker`、本地 Docker 服务、`runc` 和已配置的 `ascend` 运行时。
开发和计算容器都关闭网络，使用原用户 UID 和主组，不挂载 Docker 套接字。
授予设备前，应在目标机验收运行时隔离和容器内的设备编号映射。

配置镜像、工作区或强制策略后，排空队列再重启守护进程。容器硬上限必须为正整数，
可用 SIGHUP 更新后续任务。镜像列表默认留空，禁用容器功能。
`DOCKER_ONLY=true` 使普通任务默认使用首个镜像，拒绝旧客户端的宿主机执行请求。
宿主机上的权限仍需单独管理，见[共享主机权限检查](#共享主机权限检查)。

在宿主机也可直接运行 `task-submit --docker my-image:v1 --device auto --run 'python test.py'`。
启用共享目录时从自己的工作区内提交，未配置目录时只使用镜像内容。
一次性容器任务支持 `--no-device`、`-i --run` 和显式 `--env`、`--env-file`，
保留 `ASCEND_`、`DOCKER_`、`NPU_`、`TASK_`、`TASKQUEUE_` 前缀。
暂不支持 `--prepare`、`--memory`、`--freq` 和 `--ptoas`。

### 先准备权重再排卡

先在实际执行机器上运行 `command -v pto-filepin && pto-filepin list`，核对发布路径中的模型版本、
索引和分片是否匹配。加载器能直接读取时，普通任务复用该路径即可。无需重复 pin，也不要再用
`stage_file()` 复制整份权重。驻留只解决主机侧读取，仍需在拿卡后向 NPU 传输。
若必须打包，可让父任务从驻留路径读取并直接写入 `shared_buffer()`，只发布打包后的缓冲区。
工具不存在、挂载不可用或内容不匹配时，使用已核实的源文件。不要擅自发布或释放共享组。

运行 `task-submit --skill staging` 查看父子任务示例。每个父任务最多有一个子任务，
`--device-num N` 可给该子任务分配多张卡。需要在等卡期间保留内存里的权重时，给同一份脚本提供
`prepare` 和 `run` 两个入口，一次提交即可。请先完成编译和依赖安装。

默认可提交父子任务。整机的 `MEMORY_BUDGET` 是所有父任务共享的
主机内存预约上限，按各任务的 `--memory` 累加，不会提前分配整笔内存。未配置或设置为
`auto` 时取物理内存的 1/8，最多 256 GiB。它不跟踪实时空闲内存，容器或有其他常驻进程的主机
可在 `taskqueue.conf` 显式指定合适的额度。设为 `0` 可关闭，升级保留已有的显式设置。
修改后向调度器主进程发送 SIGHUP 热加载。

`task-submit --list` 按模块横向显示并发限制、运行时长、提交限制、父子任务和日志清理。
例外用户和内存明细在所属模块下方缩进显示。已预约包括准备中、等卡、子任务运行中
及回收中的父任务，不包括尚在等内存的申请。剩余额度按预算扣除已预约量计算。
系统可用内存取自 `MemAvailable`，还会受其他程序和已驻留权重影响。日志清理一栏显示安装配置，
实际定时器可用 `systemctl status pto-task-clean.timer` 查看。

下面的[示例脚本](examples/staged_weights.py)从仓库根目录运行。用已有的权重文件替换
`weights.bin`，内存大小按实际峰值填写。示例会申请卡和检查前八字节，接入模型时
在 `run` 中调用实际的上传和执行接口。

```bash
task-submit --memory 80GiB \
  --prepare 'python examples/staged_weights.py prepare weights.bin' \
  --device auto --run 'python examples/staged_weights.py run --device "$TASK_DEVICE"'
```

1. 父任务等到内存配额后执行 `--prepare`，不申请设备，也不占 `MAX_CONCURRENT`。
   `MAX_STAGING_CONCURRENT` 默认允许两个父任务同时准备，设为 0 时不限制准备数量。
   准备结束后，等卡只保留内存配额。准备代码不能查询或初始化 NPU。
2. 在准备入口里用 `with job.stage_file(path) as entry` 读取并封存只读文件。
   如果模型还需要解析和打包，请在这个入口里完成。用
   `with job.shared_buffer(nbytes, writable=False) as (buf, entry)` 写入打包结果。
   需要子任务写入时指定 `writable=True`。多份缓冲区可使用 `contextlib.ExitStack` 管理。
3. 可调用 `job.snapshot_ready()` 提前获得子任务 ID。此时子任务停在 `WAIT_DATA`。
   所有数据就绪后，在缓冲区上下文内调用
   `job.ready_and_wait({"buffers": {"weights": entry}})`。清单还可附带形状、类型和布局等
   JSON 元数据，大小上限为 1 MiB。调度器检查共享内存的来源、长度和配额，再让子任务排卡。
   模型代码负责校验布局。上下文要保持到 `ready_and_wait` 返回。
4. 子任务用 `job.manifest()["buffers"]` 取清单，用 `with job.attach(entry) as buf` 映射。
   使用完毕且异步上传结束后才关闭映射。设备阶段不要回退到读盘或重新打包。
   子任务退出并释放设备后，调度器等待所有通过 `attach()` 建立的映射关闭，再通知父任务
   回收并归还配额。原始文件始终由用户管理。绕过接口直接打开描述符的外部引用无法跟踪。

设备子任务成功后，父任务从收到回收通知起默认有 30 秒关闭共享缓冲区。此时设备可供其他任务使用，
主机内存配额保留到清理结束。父任务提前退出就提前归还配额。超过宽限时间仍在运行时，
调度器向父任务进程组发送 SIGTERM，经过 `KILL_GRACE`（默认 5 秒）仍未退出则发送 SIGKILL。
管理员可在 `taskqueue.conf` 设置 `PREPARE_CLEANUP_GRACE`（正整数秒），通过 SIGHUP 热加载。
失败或取消的任务沿用原有终止时限。

`--memory` 需覆盖同时存活的快照、临时副本、打包结果和输出。每个共享缓冲区按系统页
向上取整，KiB、MiB、GiB、TiB 按 1024 进制换算。队列控制预约总量，Python 接口检查
本进程分配的共享缓冲区和发布的清单。其他内存分配仍须由应用控制，管理员应给系统和其他进程留出余量。

| 选项 | 默认秒数 | 计时阶段 |
| --- | ---: | --- |
| `--memory-timeout` | 600 | 等预加载顺序、内存配额及准备名额的总时长 |
| `--prepare-timeout` | 300 | 读取、打包和发布 |
| `--timeout` | 600 | 数据就绪后排卡，直到调度器认领 |
| `--max-time` | 300 | 启动设备进程，含等锁、上传和执行 |

各阶段独立计时，0 表示用户不限时。设备执行仍受服务器和用户上限约束。
省略 `--run` 会异步返回父 ID。重连不会重置时限。

- `--list` 最初显示一个内存父任务，创建子任务后显示两行，结束后合并为一条标有
  `[父任务]` 的历史。状态反映整次提交的结果，耗时只统计设备子任务的执行时间。
  `--find` 对每次提交只返回父 ID。用 `--status 父任务ID` 查看完整子 ID，再用子 ID 查询设备统计。
- `--status` 可用任一 ID 查询两个阶段。`--wait` 父 ID 等到回收完成，子 ID 只等设备阶段结束。
  `--log` 父 ID 展示两个阶段的日志，子 ID 只展示设备日志。
- 认领前用 `--cancel`，运行中用 `--kill`，任一 ID 都作用于整次提交。
  `RELEASING` 且 `waiting_for_readers=true` 表示仍有读取者持有映射。

#### 预加载顺序

默认 `STAGING_LOOKAHEAD=3`。所有卡数和卡池共用一个预加载顺序，进入用卡队列前三位的
`--memory` 作业可以申请准备。例如，前面排着一个单卡和一个双卡任务，第三位的四卡
父任务就可以申请内存。第四位的八卡父任务继续等待，不占内存额度。

- 直接用卡的任务占一位。父子作业从父任务提交到子任务被认领只占一位。
  纯 CPU 任务和运行中的任务不计入。实际设备调度仍从子任务发布后开始。
- 队列沿用优先授权和等待晋级规则。每轮按最新顺序检查窗口内的内存额度和准备名额，
  放不下的任务继续等。优先任务插队时，已启动的准备继续，已就绪的子任务照常排卡。
- 内存额度保留到清理完成。准备名额只在准备期间占用，默认最多同时准备两个任务。

管理员可在 `taskqueue.conf` 修改 `STAGING_LOOKAHEAD` 并通过 SIGHUP 热加载。
设为 `1` 时只考虑队首，设为 `0` 时关闭位置限制。关闭位置限制后，等待准备的紧急任务
仍优先申请内存和准备名额，其余任务按原顺序竞争剩余资源。此策略不预测任务剩余秒数。

等待中的父任务可用 `--list` 或 `--status` 查看原因。`preload_turn` 表示等待预加载顺序，
`memory_budget` 表示等待内存额度，`prepare_slots` 表示等待准备名额，
`admission_paused` 表示暂停准入。等待超时仍返回 124，`--wait` 和 `--status` 保留最后的等待原因。

### A5 任务调频

日常任务省略 `--freq`，使用设备原有策略。只有做指定频率的实验时才加这个参数。

```bash
task-submit --list
task-submit --device auto --freq 1500 --run './bench --device "$TASK_DEVICE"'
```

`task-submit --list` 的配置区显示 `A5 降频  │ 1500、1550 MHz（默认不调频）`。
管理员在安装目录的 `config/aic-frequencies.conf` 中填写允许的 MHz 档位。
例如 `1500,1550` 只允许这两档，申请 `1525` 会被拒绝。文件由 root 管理，权限 0644。
保留空文件可关闭调频。修改无需重启，已启动的任务保持原档位，排队中的任务在拿锁后重新校验。

管理员也可以在同一文件中指定允许调频的登录账号。

```ini
1500,1550
users=alice,bob
```

省略 `users` 行时所有用户均可申请列出的档位。保留空的 `users=` 则无人可申请。
调度器根据提交文件的实际所有者复核权限。`--list` 只显示当前账号的可用档位或无权限提示。
这些限制不影响普通任务。

调度器锁住分配的卡后，特权进程在每张卡上建立 ACL 上下文并通过
`halSetDeviceInfoByBuff` 设置 AI Core 频率。所有卡设置成功后才启动程序。
默认执行模式下，程序仍以提交用户身份运行，无需 sudo。准备阶段不调频。
多卡任务最多同时检查四张卡的型号。任务结束时，控制进程先恢复所有卡的驱动策略，
再逐张释放上下文，最后解锁。调频过程不轮询运行频率。

每次设频前，调度器在 `$STATE_DIR/locks/aic-frequency/` 为对应的卡创建 `.aic-restore-卡号` 标记。
恢复失败会重试一次。若进程被强杀或恢复仍然失败，标记会保留到下次该卡被分配。
下一份任务即使没有指定频率，也要在锁卡后先恢复默认策略。如果仍失败，任务不会启动，
请管理员检查任务日志和驱动。重启调度器不会在作业之外访问设备。
容器自动选卡时优先使用无需恢复的卡。若指定了待恢复的卡或其余卡无法满足请求，
宿主机在持锁期间完成恢复，成功后才启动采样和容器。容器仍不支持 `--freq`。
每次提交都要单独指定档位。任务内的 `TASK_FREQ_MHZ` 表示请求值，
空闲或温控降频时实测值可能更低。

当前支持 Ascend 950DT 和 950PR，需要主机在 `/usr/local/Ascend` 下安装兼容的
驱动和 CANN。首次启用前需同时更新客户端与守护进程。

### 占卡任务的粒度

一次占卡任务尽量短，只做真正要用卡的上板步骤；编译、装依赖、生成输入、汇总结果
放在任务外（必须排队时用 `--no-device`）。同配置的相关用例可以在一次上板里连续
跑完；长跑或整套 benchmark 不要一直占卡。

调度器会在设备命令执行期间保留卡。进程内部释放 runtime/device handle 不会
提前归还调度资源。

```bash
# NPU 任务 —— 自动分配空闲卡，并自动在命令末尾追加 "--device <卡号>"
task-submit --device auto --run "python train.py"

# NPU 任务 —— 自己指定卡号（不会自动追加，卡号由你自己传给程序）
task-submit --device 9 --run "python train.py -d 9"

# 多卡
task-submit --device auto --device-num 2 --run 'python train.py --devices "$TASK_DEVICE"'

# 指定 PTOAS 版本；自动设置 PTOAS_ROOT，并依次把版本根目录和 bin 放到 PATH 前面
task-submit --ptoas 0.54 --device auto --run "python train.py"

# 非 NPU 任务 —— 不写 --device 就不分配卡
task-submit --run "make build"
task-submit --run "pytest tests/test_foo.py"

# 长训练（默认 300 秒会被 kill，必须加 --max-time 0）
task-submit --device auto --max-time 0 --run "python train.py"

# 排队和执行都不限时
task-submit --device auto --max-time 0 --timeout 0 --run "python train.py"

# 交互式任务（执行过程中可以从终端输入）
task-submit -i --device auto --run "python interactive_script.py"
```

未指定 `--ptoas` 时保留提交者已有的 `PTOAS_ROOT` 和 `PATH`，不自动切换版本。
指定版本必须在服务器配置项 `PTOAS_BASE` 下包含可执行的 `ptoas` 或 `bin/ptoas`；
版本根目录优先，以便旧版包装脚本自动加载对应的 `lib/`。当前默认
根目录为 `/usr/local/ptoas`。管理员可在 `taskqueue.conf` 中为服务器单独配置；
提交用户显式导出的 `PTOAS_BASE` 优先级更高。
如果已经导出了非空的 `PTOAS_ROOT`，它的优先级也高于冲突的 `--ptoas` 参数，
此时任务会保留原有的 `PTOAS_ROOT` 和 `PATH`。

### 怎么把卡号告诉你的程序

`--device auto` 时 daemon 默认在命令末尾追加 `--device <卡号>`。如果你的程序用
别的参数名，改用 `{}` 占位符或 `TASK_DEVICE` 环境变量：

```bash
# {} 占位符 —— daemon 替换为实际卡号（双引号即可）
task-submit --device auto --run "python train.py -d {}"
task-submit --device auto --run "python train.py --npu-id {}"

# $TASK_DEVICE 环境变量（必须用单引号，否则提交时就被你的 shell 展开了）
task-submit --device auto --run 'python train.py -d $TASK_DEVICE'

# 代码里读取: device = os.environ.get("TASK_DEVICE", "0")
```

拿到的是**物理卡号**，原样用即可。

## 查看

```bash
task-submit --list                  # 运行、排队和最近 3 条完成记录
task-submit --list --all            # 展开全部排队任务，显示最近 20 条完成记录
task-submit --status <task-id>      # 单个任务状态
task-submit --why <task-id>         # 查看排队原因和关联任务
task-submit --log <task-id>         # 任务日志
task-submit --wait <task-id>        # 重新连上并跟到结束
task-submit --devices               # 当前 auto 白名单、来源、项目策略与冲突
task-submit --find "<子串>"          # 按完整命令匹配，只输出 task-id（给脚本用）
```

新任务 ID 共 12 个字符，例如 `1229a7f3c92b`。前四位是本地月日，后八位依次是分配进程 PID 的低 16 位和 16 位随机数，各用四位十六进制表示。
普通任务、预加载父任务和设备子任务各有独立 ID。提交返回、`--list` 和 `--find` 显示的都是完整 ID，可直接用于 `--kill`、`--log`、`--wait` 和 `--status`。旧版 `task_...` ID 继续有效。
任务记录过期后 ID 可能重复使用。需要年份时请查看提交时间，排队顺序以调度器为准。

用 `task-submit --why 1229a7f3c92b` 查询最近一次派发判断。输出区分可用卡不足、
同组卡不足、指定卡忙、优先队首、预留、并发和预加载配额。有关联任务时显示其完整 ID。
可传父任务或设备子任务 ID。每次快照最多保留 128 条等待记录。调度器停止或快照超过
15 秒时会提示原因，尚无判断时显示“等待调度器评估”。不估算启动时间。

运行中的任务单独一行显示命令。剩余时限按启动时生效的上限计算，缺少记录时显示“—”。
排队区按调度顺序列出全部任务，前 5 条带主要原因和单独的命令行，第 6 条起每条一行。
序号只用于阅读。长命令保留首尾，脚本里请用 `--find` 按完整命令匹配。

`task-submit --devices status` 会分别显示运行时 `available_devices`、服务器静态
`AVAILABLE_DEVICES`、自动探测结果、`TASKQUEUE_DEVICE_POOL`，以及从当前目录向上
找到的 `task-submit.conf`。输出还会计算 daemon 最终可分配的 auto 候选集合，并
提示空交集、被全局池排除的卡和固定 `DEVICE_SEQ_N` 超出全局池等兼容行为。

### 项目逻辑分池

只需在项目的 `task-submit.conf` 中把 `DEVICE_WHITELIST` 写成分号分池形式：

```bash
DEVICE_WHITELIST="0,1,2,3;4,5,6,7"
```

`task-submit --device auto --device-num 4` 会选择任一有四张空闲卡的池；两池
各空两张时继续排队，不跨池凑卡。若各池与全局卡池、项目黑名单取交集后都少于四张，
提交时直接报错。显式 `--device` 和 `DEVICE_SEQ_4` 也必须完全落在同一池；
分池格式不能用 `--ignore-whitelist` 绕过。逗号列表（无分号）的旧行为不变。
此规则只约束调度，独立于下面描述硬件通信域的 `DEVICE_GROUPS`；若两者同时启用，
分配结果必须同时满足两种约束。用 `task-submit --devices status` 查看各池有效候选。

### 同 HCCS plane 借卡（卡组）

有些服务器的卡分属不同的 HCCS plane（通信域），跨 plane 的多卡通信在
pypto/simpler 上不会报错返回，而是挂起并把卡楔死到只能靠平台带外 reset。

服务器管理员在 `config/taskqueue.conf` 里声明本机拓扑，分号分组、组内逗号分隔：

```bash
DEVICE_GROUPS="0,1;2,3"     # 0 和 1 同组，2 和 3 同组
```

需要同组借卡的仓库在自己的 `task-submit.conf` 里开启：

```bash
DEVICE_GROUP_AFFINITY=1
```

开启后本仓的多卡任务必须整体落在一个组内：

- `--device auto --device-num N` 只会从某个有 N 张空闲卡的组里整组分配；哪个组
  由 daemon 在调度时决定，所以一个组忙着不会挡住另一个空闲组。凑不齐就继续排队，
  绝不会跨组凑数。
- 显式 `--device 0,2` 或跨组的 `DEVICE_SEQ_N` 在提交时直接报错，并指出每张卡属于
  哪个组。
- 请求卡数超过最大卡组时（如 024 上要 3 张而每组只有 2 张）当场报错，不会排队等
  一个永远不会出现的组合。

未配置 `DEVICE_GROUPS` 时，本机拓扑视为**未知**，而不是"所有卡同 plane"——真的
单 plane 的机器应显式写成一个大组（如 `DEVICE_GROUPS="0,1,2,3"`）。此时开启了
`DEVICE_GROUP_AFFINITY` 的仓库，其多卡任务会在提交时报错，直到管理员补上拓扑；
单卡任务和未开启的仓库都不受影响。

`task-submit --devices status` 会显示本机卡组、本仓的同组候选，以及单次请求的
多卡上限。确实能跨 plane 的负载（如 torch_npu 纯 HCCL collective 加
`HCCL_INTRA_ROCE_ENABLE=1`）用 `--ignore-group-affinity`（或
`TASKQUEUE_IGNORE_GROUP_AFFINITY=1`）放行。

## 管理

```bash
task-submit --cancel <task-id>      # 取消排队中的任务
task-submit --kill <task-id>        # 任何队列用户均可取消排队任务或终止运行任务，包括他人的任务
sudo task-submit --clean            # 归档并清理，默认保留 7 天
sudo task-submit --clean --days 3   # 仅本次保留 3 天
```

### 提交与更新排错

错误提示写入标准错误。异步提交成功时，标准输出仍只有任务 ID。
排查时请保留出错步骤、文件路径和系统错误。发给管理员前去掉命令参数、环境变量值和密钥。

| 提示或现象 | 处理方法 |
| --- | --- |
| 正在等待更新协调锁 | 锁释放后客户端会自动继续。请勿重复提交。长时间没有进展时，管理员检查锁的持有进程和部署记录。 |
| 无法打开更新协调锁 | 本次没有提交任务。先看系统错误。即使能查看队列，提交仍需写入锁和待调度目录。 |
| 只读文件系统 | 仅在受限环境失败时，申请本次写入授权或在普通终端重试。普通终端也报只读时，管理员检查挂载状态。 |
| 权限不足 | 核对当前账号、路径各级目录的访问权限、文件属主和 ACL。管理员可用 `namei -l <报错路径>` 排查。 |
| 路径不存在或类型错误 | 核对 `TASKQUEUE_CONF`、`STATE_DIR` 和 `LOGS_DIR`。更新后文件缺失时，管理员检查安装是否完整。 |
| 空间或配额不足 | 管理员检查队列分区的 `df -h` 和 `df -i` 结果。配额耗尽时检查对应账号或项目的配额。 |
| 提交被限流 | 退出码为 75。按提示等待、减少排队任务或联系管理员核对账号策略。访问限流文件失败另有路径和系统错误。 |
| 取消或终止未确认 | 先用 `task-submit --status <task-id>` 核实状态，避免重复启动同一任务。 |

管理员可用 `task-submit --version` 核对客户端版本。按安装默认值，
`state/locks`、`state/pending`、`state/kill` 和 `state/fifo` 均为 root 所有，权限为 `1777`。
`state/locks/update-reservation.lock` 应为 root 所有、链接数为 1 的普通文件，权限为 `0666`。
不要通过删除锁文件、放开整个状态目录权限或以 root 身份提交普通任务来排错。

调度器将诊断信息通过有界管道交给独立进程写入和轮转。管道满时跳过诊断消息，
恢复后在 `taskqueue.log` 记录跳过的条数。写入失败时可查看服务日志。超过 1 MiB
时保留最近 500 行，最多 512 KiB。任务输出、任务状态和统计账本仍走各自的写入流程，
这些文件所在的存储如果阻塞，任务启动或完成仍可能受影响。

服务启动或重载异常时，检查 `journalctl -u pto-task.service` 和 `$LOGS_DIR/taskqueue.log`。
自动更新的拉取、校验和部署结果可查 `journalctl -u pto-task-auto-update.service`。
安装和激活详情见 `$LOGS_DIR/auto-update.log`。`LOGS_DIR` 以服务器的 `taskqueue.conf` 为准。

### 每日归档和清理

root 安装默认启用 `pto-task-clean.timer`，按服务器本地时间每天 03:17 运行，错过后开机补跑。
在 `config/taskqueue.conf` 中设置 `TASK_RETENTION_DAYS=7` 可调整保留天数，下一次清理生效。
`--days N` 只覆盖本次运行。设为 0 会立即删除已完成任务及其日志。
若主机已有管理员设置的清理 cron，安装时保留该计划，避免重复执行。
使用其他外部计划时可在安装前设 `AUTO_CLEAN_ENABLED=false`。

- 早于本地今天零点完成的记录及日志按 ID 中的日期归档。新 ID 使用 `state/archive/MMDD/`，旧 ID 仍使用 `state/archive/YYYYMMDD/`。
  过期按完成记录发布时间计算，每天按 24 小时计。
  日志和状态目录应位于同一文件系统。跨盘移动失败时保留原件并报错。
- `--list` 默认列出当前目录最近 3 条完成记录，每条一行。`--list --all` 最多列 20 条。归档后仍可按 ID 使用 `--status`、`--log` 和 `--wait`。
- 过期清理覆盖当前及归档记录、对应日志、过期孤立任务日志和空日期目录。
  不清理排队或运行中的任务。父子任务在父任务结束后统一处理。用量入账失败时保留记录供重试。
- 用 `systemctl list-timers pto-task-clean.timer` 查看下次运行时间，
  用 `journalctl -u pto-task-clean.service` 查看结果。

### 提交限流

管理员在安装目录的 `config/submit-limits.toml` 设置限流。首次安装时全局关闭，
升级保留已有配置。所有用户都需要读取该文件，安装时会将权限设为 `0644`。
手动替换文件时请保留该权限。修改后下一次提交和 `task-submit --list` 立即生效，无需重启。
全局的两项额度都按用户分别计算。以下示例只对 alice 开启限流。

```toml
[default]
enabled = false
max_submits_per_minute = 3
max_pending = 6
include_running = true

[users.alice]
enabled = true
max_pending = 4

[users.bob]
enabled = false
```

alice 每 60 秒最多提交 3 个任务，排队和运行中的任务合计最多 4 个。
例如已有 2 个正在运行、2 个排队，即使提交频率还有余额，也不能再提交。
把全局 `enabled` 改成
`true` 后，bob 仍不限流。省略的字段继承全局值，单项填 `0` 可单独取消该项上限。
用户名包含点时写成 `[users."dev.user"]`。
`--list` 在“提交限制”下显示默认额度和各用户合并后的例外配置。

当账号的有效配置为 `enabled = true` 时，任一项填 `-1` 即禁止提交。其他负数无效。
以下示例默认禁止提交，alice 每分钟可提交 2 次，bob 不限流。

```toml
[default]
enabled = true
max_submits_per_minute = 2
max_pending = -1

[users.alice]
max_pending = 0

[users.bob]
enabled = false
```

修改后立即生效。优先排队不能绕过禁令。调度器按任务文件属主复核，普通任务在分派前、
父子任务在等待内存、准备或等待设备时遇到禁令会以 75 结束，已运行的普通任务和
已接管的设备子任务继续执行。解除禁令后可以重新提交。查看、取消和读取日志仍可用。

两个命令入口 `task-submit` 和 `pto-task` 共用额度，含 `--no-device` 和 `--run`。
`max_pending` 保留原配置名。未设置 `include_running` 的已有配置在升级后也默认计入运行任务。
在 `[default]` 或单个用户配置中设 `include_running = false` 可恢复只计排队的方式。
切换后按当前任务状态重新计算，不中断已有任务。父任务和设备子任务合计只占一个名额，
默认到设备任务结束时释放。任务取消生效后释放名额，已计入的提交次数在 60 秒后释放。
频率统计使用单调时钟，系统校时不会改变剩余额度。服务器重启后重新统计提交次数，
任务数量按队列中的实际状态计算。
超限时命令向标准错误输出原因并返回 75，不返回任务 ID，也不自动重试。
配置格式错误时拒绝新提交，仍可查看和取消任务。调低正数额度不会清退已有任务。
正数额度由提交客户端检查，直接写入队列目录的程序不经过正数额度检查。

### 优先队列

#### 紧急队列

紧急队列只用于紧急处置，默认没有授权。只有管理员能为指定账号临时开启。
用户仍用原命令提交，不能自行选择紧急等级。普通授权、等待晋级都不会获得紧急权限。

```bash
sudo task-submit --emergency grant alice               # 默认 5 分钟
task-submit --emergency list                           # 查看有效授权和到期时间
sudo task-submit --emergency revoke alice              # 处置结束即撤销
```

开启时可追加 `--minutes N`，范围为 1 到 720 分钟（最长 12 小时）。生效期间不能续期。
授权记录在 `config/taskqueue-priority-emergency.conf`，每轮调度重新核对文件权限和有效期。
管理员操作写入系统日志，可用 `journalctl -t pto-task` 查看。设为 `PRIORITY_AGING_SECONDS=0`
时关闭全部优先排序，并拒绝新的紧急授权。

已有和新提交的排队任务都会按文件属主自动进入紧急队列。`--list` 用 `[紧急 #1]` 标出队首。
派发顺序为紧急队列、管理员单独置顶的任务、普通优先队列、普通队列。
紧急任务之间按入队时间先后执行，预加载顺序也采用紧急等级。紧急队首等卡时暂停向后回填。
已运行的任务继续执行，维护模式、并发、卡池、时长和提交限制照常生效。
到期或撤销后，仍在排队的任务恢复原有资格和顺序。

#### 应急置顶

若只需调整个别任务，管理员可从 `task-submit --list` 的排队区复制一个或多个任务 ID，
按给定顺序移到紧急队列之后的最前面，无需开通账号权限。

```bash
sudo task-submit --priority boost <task-id-1> <task-id-2>
task-submit --priority list
sudo task-submit --priority unboost <task-id-1>
```

只有 root 可以置顶或撤销置顶。普通用户可用 `--priority list` 查看置顶顺序和到期时间，
也可在 `--list` 中查看带有 `[应急置顶]` 的优先名次。父子任务请使用已进入 Pending 的设备子任务 ID。
一批中出现重复、无效或已离开 Pending 的 ID 时，整批不修改。撤销时，所有指定任务都须处于置顶状态。

每次置顶从操作时刻起生效 30 分钟。新批次排在已有置顶任务之前，重复置顶会刷新所选任务的期限，
其余任务的顺序和期限保持不变。置顶任务等卡时，调度器暂停派发后面的任务，已运行的任务继续执行。
置顶仍受卡池、并发和运行时长等限制。任务启动或取消后置顶自动失效。

撤销或到期仅取消置顶，原提交时间、用户授权和等待晋级资格保留。因此已经等满 30 分钟的任务仍可能
排在优先队首。设置 `PRIORITY_AGING_SECONDS=0` 会关闭所有优先排序并拒绝新的置顶请求。
成功操作按任务写入系统日志，可用 `journalctl -t pto-task` 核对。

#### 用户授权与等待晋级

管理员可以给某个用户临时优先排队；普通任务等待超过
`PRIORITY_AGING_SECONDS`（默认 1800 秒）后按原排队顺序进入同一优先队列。

```bash
sudo task-submit --priority grant alice              # 授权 14 天
sudo task-submit --priority grant alice --days 3     # 授权 3 天（上限 14 天）
task-submit --priority list                          # 所有用户可查
sudo task-submit --priority revoke alice             # 立即撤销
```

授权记录在 `config/taskqueue-priority.conf`，每个用户一行，调度每个 tick
重新读取：授权即时生效、到期自动失效，不需要重启 daemon。授权有效期内不能
延长，必须等它过期后重新授权（或先 revoke 再重新授权）。

`task-submit --list` 的排队区在紧急任务之后列出优先任务，以 `[优先 #1]` 标出优先队首，普通任务列在其后。

置顶任务之后的优先队列按取得优先资格的时间排序。普通任务等满阈值时进入队尾。已获授权的用户在提交时进入，
排队期间获得授权的任务从授权时进入。两种资格都适用时取较早时间；同时取得资格时按提交时间、任务 ID 排序。
若仍在排队的任务缺少排序信息，调度器下一轮重试。调度器先按顺序启动能运行的优先队首。
若本轮已启动一个队首，而新的优先队首未置顶且因设备不足需要等待，就用余卡回填一轮。只考虑本轮开始时已在队列中、申请至少一张卡且卡数少于等待队首的任务，先优先后普通，仍遵守卡池预约和并发限制。
例如 4 卡任务启动后，8 卡队首需要等待，同一轮可以用余卡启动已排队的 2 卡任务。此后仍会检查 8 卡队首；新任务到达、回填任务结束或卡释放都不会单独开启第二轮。若 2 卡任务运行更久，8 卡任务会等它结束。
队首仅因并发上限或 8 卡限额等待时，后续任务继续等待。优先队列清空后，同一轮恢复普通调度。运行时白名单临时缩小时，任务继续排队。
固定卡池或同组约束确定无法满足的请求会退出队列，任务日志记录原因。设为 `PRIORITY_AGING_SECONDS=0`
可关闭授权优先和等待晋级。

`task-submit --list` 的完成任务耗时从实际启动算到完成。没有记录启动时间的任务显示 `—`。

## 时间参数

| 参数 | 作用 | 默认 | `0` 的含义 |
|---|---|---|---|
| `--max-time N` | 服务端的任务最大运行时间，超时被 kill | `300` 秒 | 不限时 |
| `--timeout N` | 客户端排队等待上限；任务开始运行后停止计时 | `600` 秒 | 排队不限时 |

两个时限都以非负整数秒指定。若任务收到超时终止信号后自行返回 0，队列仍以
143 报告终止。任务返回的其他非零退出码保持原值。

排队超过 `--timeout` 时，客户端取消仍在排队的任务并返回失败。任务已经进入
running 后，客户端一直等待结果，实际执行时长由 daemon 的 `--max-time` 限制。
`--max-time 0` 表示提交者不设时限，服务端仍执行管理员设置的上限。
例如在 `taskqueue.conf` 设置 `MAX_TIME_HARD_CAP=180` 和
`MAX_TIME_HARD_CAP_BY_USER="alice=3600,bob=0"`，alice 最多运行 1 小时，
bob 可申请不限时，其他用户最多 3 分钟。省略 `--max-time` 时仍默认申请 300 秒。
`task-submit --list` 向所有人展示默认上限和完整例外名单。
修改后向调度器发送 SIGHUP，对之后启动的任务生效，已启动任务保留原截止时间。
热加载时，默认上限或用户例外名单无效会保留该项上次的有效值，其他有效配置照常更新。

## 注意事项

提交时请用引号把整条单行命令作为一个参数传入。多行命令请放进脚本后提交。
纯 CPU 任务会清除提交环境中已有的 `TASK_DEVICE`。

1. **用系统给你的卡号。** 它是物理卡号，通过自动追加的 `--device`、`{}` 占位符
   或 `$TASK_DEVICE` 传给你。系统不会把卡重映射成逻辑 0，所以写死卡号意味着
   锁着一张卡、算在另一张卡上。
2. **长训练记得加 `--max-time 0`**，默认 300 秒会被 kill。
3. **不要自己包 `npu-lock`**，daemon 会锁卡；命令里手写 `npu-lock` 会被拒绝。
4. **不要在任务内部再调 `task-submit`**，嵌套提交会被拒绝（防队列死锁）。
5. **不要绕过队列**直接跑 NPU 任务，会和队列里的任务抢卡。
6. **危险命令在提交时被拦截**（`rm -rf /`、`mkfs`、`reboot` 等）。匹配是子串
   匹配，所以正常命令里带上这些词也会被拒，改个写法即可。
7. **交互式任务用 `-i`**，必须搭配 `--run` 且需要真实终端。只支持按行输入，
   断开后无法重连 stdin（日志仍可用 `--wait` 继续看）。

## 疑似占卡空闲记录

管理员配置 `USAGE_SAMPLING_ENABLED=true` 并按正常部署流程激活后，新占卡
任务取得设备锁才开始采样；CPU 任务不采样。默认每 15 秒按卡采样一次。查询失败、
超时、缺失指标、无法解析或过期数据记“未知”，不能当成空闲。

`--stats`、`--device-usage`、`--usage-ranking` 使用同一套指标：

- **实际用卡时间**：卡真正有计算活动的累计时长（有效卡秒 / 3600），单位为
  小时；只统计持卡期间被采到有计算的时段，编译、初始化和空闲都不计入。
- **占卡有效时间**：有计算活动的卡秒 / 占卡卡秒，上限 100%；采样空洞不计，
  无有效样本时为未知，不当作 0。
- **疑似空闲**：拿到全部卡后连续 60 秒有效零计算才标记，不杀任务、不释放卡。
- **采样完整度**：连续有效采样卡秒 / 占卡卡秒。它反映的是采样数据是否可信，
  不是卡有多忙：任务头尾和采样空洞都不计入分子，却仍计入分母，所以通常低于
  100%；占卡有效时间不会超过它。
- **有效样本**：成功采到的单卡次数，随卡数和占卡时长增加，短任务可能为 0；
  失败查询只算尝试。

`--stats` 非 root 只统计自己的记录；`--usage-ranking` 汇总所有用户，但不统计
整体时长不超过 30 秒的任务（短于两个采样间隔，样本太少，无法公平排名）。

`--list` 的任务标签保留历史：某张卡一旦记录过空闲时间，标签就固定带上
`曾疑似占卡空闲 卡=累计秒数；当前：<状态>`，状态为“疑似占卡空闲”“采样未知”或
“未标记空闲”之一。即计算活动关闭事件后，历史累计秒数仍然可见，不会因为任务
重新跑满而消失；`--list` 的“当前”只反映最近一次采样。

```bash
task-submit --device-usage TASK_ID
task-submit --device-usage TASK_ID --json
task-submit --list
task-submit --stats --days 7
```

单次查询默认 2 秒，终止宽限 1 秒；每作业最多并行 2 个查询，整轮默认限 6 秒。
故障后退避重试，最长 300 秒。采样不阻塞运行命令，也不继承设备锁；无法杀掉的
驱动阻塞进程不会触发无限等待。A3 与 A5 分别解析实际映射并使用对应查询参数，
不按固定双芯片关系推算。未支持的格式显示未知，新增驱动输出需单独验证。

记录仅用于观察，提交者可修改自己的采样文件；不会自动杀任务、释放卡或更改
权威卡时统计。`--status` 原有状态不变。`--stats` 新增采样表按任务开始时间筛选，
依次展示实际用卡时间、占卡有效时间、疑似空闲卡时、采样完整度及有效样本。
记录在 `state/usage/tasks/`，保留每卡最近 16 条事件和累计计数、时长；管理员清理
时移除 35 天前的采样记录。旧独立采样 timer 已退役，历史 CSV 仍可读取。用卡操作规范用
`task-submit --skill` 读取，任何能执行命令的 AI 助手都可用，不需要按工具单独
配置；skill 目录的软链方式见 README 末尾说明。
采样器单次支持最多 64 张卡；超过范围时仅关闭采样，原任务和退出码不受影响。

## 用户采样排名

```bash
task-submit --usage-ranking
task-submit --usage-ranking --days 7 --sort coverage --limit 20
task-submit --usage-ranking --days 7 --sort utilization --json
```

普通用户可直接查询，不需要 root 或申请卡。默认近 2 天、占卡有效时间升序（低者
在前），也支持按采样完整度排序（`--sort coverage`）；两种排序都依次展示占卡总
时间、占卡有效时间、疑似空闲卡时、采样完整度及有效样本数。整体时长不超过 30 秒
的任务不参与排名，输出会提示排除数量；`--days 0` 查看全部保留记录，`--limit`
为 1–100。指标
含义与上面一致；无有效样本的用户为未知，不参与排名，也不当作零。仅汇总有可读
采样记录的用户，不可用记录会提示跳过；按任务开始时间筛选，不代表整机所有任务的
实际利用率。
JSON 接口返回 `schema_version`、`status`、`short_tasks_excluded` 和 `ranking`，
只公开用户级汇总，不包含
任务命令、环境或单条事件。排名仅供参考；原有 `--stats` 的个人查看范围不变。
每次有效采样取 AI Core、AI Vector、AI CPU、AI Cube 和 NPU 利用率中已识别指标
的最大值，不包含 HBM 占用和控制 CPU 使用率。坏记录会跳过，不中断整个排名。

### 调度状态与存储故障

`--list` 和 `--why` 区分手动维护、资源守护暂停、升级暂停、单轮失败和进程停止。
“调度快照已过期”表示无法使用旧快照。“调度循环超过 15 秒未推进”还要求同一
守护进程的独立心跳也停止更新。不会根据空卡和排队数量推断卡死或自动重启。
监控发布不会等待上轮写盘。任务完成记录写入失败时保留运行记录并重试，避免
重复执行和丢失真实退出码。详见[监控接口](docs/task-submit-monitor-api.md#识别调度循环停滞)。
