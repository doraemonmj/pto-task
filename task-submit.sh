#!/bin/bash
# task-submit: 普通用户提交任务到 root 队列
# 用法:
#   task-submit "command to run"                    提交任务，返回 task-id
#   task-submit --run "command"                     提交并等待完成（一步到位）
#   task-submit --device 0 "command"                提交并自动锁 NPU 设备
#   task-submit --wait <task-id>                    等待任务完成并输出结果
#   task-submit --timeout 600 --wait <task-id>      自定义排队超时
#   task-submit --status <task-id>                  查看任务状态
#   task-submit --log <task-id>                     查看任务日志
#   task-submit --cancel <task-id>                  取消 pending 任务
#   task-submit --list                              列出所有任务
#   task-submit --clean [--days N]                  清理已完成任务（默认 7 天前）
#   task-submit --maintenance [on|off|status]       维护模式管理

SCRIPT_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
# Keep monitoring entirely outside configuration, admission and submission.
# In particular TASKQUEUE_CONF and the caller's project/environment are ignored.
if [[ "${1:-}" == --monitor || ( "${1:-}" == --json && "${2:-}" == --monitor ) ]]; then
    exec python3 -I "$SCRIPT_DIR/monitor.py" read "$@"
fi
if [[ "${1:-}" == --usage-monitor ]]; then
    exec python3 -I "$SCRIPT_DIR/usage_monitor.py" read "$@"
fi
if [[ -n "${TASKQUEUE_CONF:-}" ]]; then
    CONF_FILE="$TASKQUEUE_CONF"
elif [[ -f "$SCRIPT_DIR/../config/taskqueue.conf" ]]; then
    # Installed layout: <tool>/app/task-submit, <tool>/config/taskqueue.conf.
    CONF_FILE="$SCRIPT_DIR/../config/taskqueue.conf"
else
    # Source layout keeps all mutable files below the ignored runtime/ tree.
    CONF_FILE="$SCRIPT_DIR/runtime/config/taskqueue.conf"
fi
STATE_DIR=""
LOGS_DIR=""
# The installed config provides the server default, while an explicitly
# exported submitter value takes precedence for hosts with another PTOAS tree.
SUBMITTER_PTOAS_BASE="${PTOAS_BASE:-}"
unset PTOAS_BASE
PTOAS_BASE="/usr/local/ptoas"
# HCCS plane topology is host truth owned by the root-installed config. Drop any
# inherited value so a submitter cannot present a fake partition to the checks.
unset DEVICE_GROUPS PRIORITY_AGING_SECONDS MAX_TIME_HARD_CAP_BY_USER MEMORY_BUDGET TASK_RETENTION_DAYS USAGE_MONITOR_ENABLED
unset MAX_STAGING_CONCURRENT MAX_CONCURRENT MAX_CONCURRENT_8_CARD_TASKS AUTO_CLEAN_ENABLED MAX_TIME_HARD_CAP
MEMORY_BUDGET=auto
if [ -f "$CONF_FILE" ]; then
    source "$CONF_FILE"
fi
# The ledger location follows the configuration path, not configuration
# contents, so a submitter-supplied variable cannot redirect administrator
# commands to another file.
PRIORITY_FILE="${CONF_FILE%.conf}-priority.conf"
if [[ -n "$SUBMITTER_PTOAS_BASE" ]]; then
    export PTOAS_BASE="$SUBMITTER_PTOAS_BASE"
fi
unset SUBMITTER_PTOAS_BASE
if [[ -z "$STATE_DIR" ]]; then
    if [[ -f "$SCRIPT_DIR/../config/taskqueue.conf" ]]; then
        STATE_DIR="$SCRIPT_DIR/../state"
    else
        STATE_DIR="$SCRIPT_DIR/runtime/state"
    fi
fi
LOGS_DIR="${LOGS_DIR:-${STATE_DIR%/state}/logs}"
PENDING_DIR="$STATE_DIR/pending"
# An installed client's host policy cannot be redirected by TASKQUEUE_CONF.
SUBMIT_LIMITS_FILE="$(dirname "$CONF_FILE")/submit-limits.toml"
if [[ -f "$SCRIPT_DIR/../config/taskqueue.conf" ]]; then
    SUBMIT_LIMITS_FILE="$SCRIPT_DIR/../config/submit-limits.toml"
fi
FREQ_POLICY="${SUBMIT_LIMITS_FILE%/*}/aic-frequencies.conf"
RUNNING_DIR="$STATE_DIR/running"
DONE_DIR="$STATE_DIR/done"
KILL_DIR="$STATE_DIR/kill"
FIFO_DIR="$STATE_DIR/fifo"
MAINT_FILE="$STATE_DIR/maintenance"
UPDATE_LOCK="$STATE_DIR/locks/update-reservation.lock"
TIMEOUT=600
WAIT_OVERRIDE=0
STAGE_PREPARE=""
STAGE_MEMORY=""
MEMORY_TIMEOUT=600
PREPARE_TIMEOUT=300
STAGE_REQUEST=false
NO_DEVICE_REQUEST=false
STAGE_DIR="$STATE_DIR/staging"

install_error() {
    echo "错误: $1" >&2
    echo "请管理员核对 task-submit --version 和安装文件。若近期更新过，请检查 $LOGS_DIR/auto-update.log。" >&2
    return 1
}

if [[ ! -r "$SCRIPT_DIR/schedulers/_task_ids.sh" ]]; then
    install_error "无法读取 $SCRIPT_DIR/schedulers/_task_ids.sh"
    exit 1
fi
# shellcheck source=schedulers/_priority.sh
if [[ -f "$SCRIPT_DIR/schedulers/_priority.sh" ]]; then
    source "$SCRIPT_DIR/schedulers/_priority.sh" || exit 1
else
    source "$SCRIPT_DIR/schedulers/_task_ids.sh" || exit 1
fi

client_python() {
    local file
    for file in "$SCRIPT_DIR/$1" "$SCRIPT_DIR/staging_store.py" "$SCRIPT_DIR/task_ids.py"; do
        [[ -r "$file" && -f "$file" ]] || { install_error "无法读取 $file"; return 1; }
    done
    command -p -v python3 || install_error "找不到系统 python3"
}

stage_cli() {
    local python
    python=$(client_python staging.py) || return 1
    if [[ "$1" == wait ]]; then
        exec "$python" -I -B "$SCRIPT_DIR/staging.py" "$STATE_DIR" "$LOGS_DIR" "$@"
    fi
    "$python" -I -B "$SCRIPT_DIR/staging.py" "$STATE_DIR" "$LOGS_DIR" "$@"
}

is_staged() {
    local id=$1
    local day=${id:0:4}
    [[ "$id" == task_* ]] && day=${id:5:8}
    [[ -f "$PENDING_DIR/stage_$id" || -f "$STAGE_DIR/active/$id" ||
       -f "$STAGE_DIR/history/$id" || -f "$STAGE_DIR/children/$id" ||
       -f "$STATE_DIR/archive/$day/$id.parent" || -f "$STATE_DIR/archive/$day/$id.child" ]]
}
LOCK_DEVICE=""
FREQ_MHZ=""
DEVICE_NUM=""
RUN_MODE=false
CLEAN_DAYS=${TASK_RETENTION_DAYS-7}
MAX_TIME=300    # 任务最大执行时间（秒），0=不限
MAX_CONCURRENT_8_CARD_TASKS=${MAX_CONCURRENT_8_CARD_TASKS:-0}
INTERACTIVE=false # --interactive 交互式模式
EXTRA_ENVS=()    # --env 收集的额外环境变量
ENV_FILES=()     # --env-file 收集的环境变量文件
PTOAS_VERSION=""
# 卡组：限定 --device auto 的自动分配范围，来源为环境变量 TASKQUEUE_DEVICE_POOL
# （与全局白名单 available_devices 取交集，白名单为硬上限）
DEVICE_POOL="${TASKQUEUE_DEVICE_POOL:-}"
DEVICE_POOL="${DEVICE_POOL//[[:space:]]/}"
ENV_DEVICE_POOL="$DEVICE_POOL"
GLOBAL_AUTO_POOL=""
GLOBAL_AUTO_POOL_SOURCE=""
RUNTIME_AUTO_POOL=""
CONFIG_AUTO_POOL="${AVAILABLE_DEVICES:-}"
CONFIG_AUTO_POOL="${CONFIG_AUTO_POOL//[[:space:]]/}"
DETECTED_AUTO_POOL=""
DEVICE_REQUEST_RAW=""
DEVICE_REQUEST_ORIGIN="none"
DEVICE_SEQUENCE_SOURCE=""

# 每仓设备策略配置文件（独立文件，仅影响 --device auto 自动选卡）
# 发现方式：从当前目录逐级向上查找，命中第一个即用；可用 TASKQUEUE_DEVICE_CONF 显式指定路径
DEVICE_CONF_NAME="${TASKQUEUE_DEVICE_CONF_NAME:-task-submit.conf}"
DEVICE_CONF_PATH=""
CONF_WHITELIST=""
CONF_BLACKLIST=""
CONF_WHITELIST_RAW=""
CONF_BLACKLIST_RAW=""

# 同 HCCS plane（卡组）约束
# DEVICE_GROUPS 来自本机 taskqueue.conf，形如 "0,1;2,3"，描述哪些卡在同一个
# 通信域；每仓 task-submit.conf 用 DEVICE_GROUP_AFFINITY=1 声明"本仓多卡必须同组"。
# 跨 plane 的多卡通信在 pypto/simpler 上不是报错而是挂起，并把卡楔死到只能靠
# 平台带外 reset，所以这里在提交侧就拦下，不让任务进队列。
DEVICE_GROUPS="${DEVICE_GROUPS:-}"
DEVICE_GROUPS="${DEVICE_GROUPS//[[:space:]]/}"
CONF_GROUP_AFFINITY_RAW=""
CONF_GROUP_AFFINITY=0
GROUP_AFFINITY_EFFECTIVE=0
declare -A DEVICE_GROUP_OF=()
DEVICE_GROUP_MAP_LOADED=0
CONF_ALLOCATION_POOLS=""
DEVICE_STATUS_MODE=0
# 关闭同组约束：供确实需要跨 plane 的负载（如 torch_npu 纯 HCCL collective 加
# RoCE）放行。触发：--ignore-group-affinity 或 TASKQUEUE_IGNORE_GROUP_AFFINITY=1。
IGNORE_GROUP_AFFINITY=0
case "${TASKQUEUE_IGNORE_GROUP_AFFINITY:-}" in
    1|true|TRUE|yes|YES|on|ON) IGNORE_GROUP_AFFINITY=1 ;;
esac

# 白名单超限开关：置位后 --device auto 忽略每仓 DEVICE_WHITELIST 上限，
# 回退到全局 available_devices（黑名单 DEVICE_BLACKLIST 仍然排除）。
# 供某些仓库 daily CI 跑 8 卡用例时临时突破每仓白名单。
# 触发：环境变量 TASKQUEUE_IGNORE_WHITELIST=1，或命令行 --ignore-whitelist。
IGNORE_WHITELIST=0
case "${TASKQUEUE_IGNORE_WHITELIST:-}" in
    1|true|TRUE|yes|YES|on|ON) IGNORE_WHITELIST=1 ;;
esac

# 颜色（仅终端）
if [[ -t 1 ]]; then
    C_RED=$'\033[31m'
    C_GREEN=$'\033[32m'
    C_YELLOW=$'\033[33m'
    C_CYAN=$'\033[36m'
    C_DIM=$'\033[2m'
    C_BOLD=$'\033[1m'
    C_RESET=$'\033[0m'
else
    C_RED="" C_GREEN="" C_YELLOW="" C_CYAN="" C_DIM="" C_BOLD="" C_RESET=""
fi

usage() {
    cat <<'EOF'
task-submit — 昇腾共享机的任务队列：统一排队、按需占卡

  禁止裸跑占卡：所有要用 NPU 的命令都必须经 task-submit 提交，由队列分配卡并在
  任务结束后释放。不用 NPU 的命令（编译、CPU 测试等）同样可以提交，
  但不要占卡——占着卡不用会让别人白排队。

  任务以什么身份执行，由部署时的 TASK_EXECUTION_MODE 决定（见 config/taskqueue.conf）:
    HwHiAiUser (默认)  仍以提交者自己的 UID 运行，只临时补上 HwHiAiUser 组以获得 NPU
                       设备访问权限——不是 root，文件属主、家目录权限都还是你自己的
    root               任务直接以 root 执行；仅在所有提交者都可信时才这么配
  用 task-submit --no-device --run 'id' 可以看到当前这台机器实际是哪种模式。

  占不占卡，看命令本身要不要真的跑在卡上:
    --no-device        不占卡（也是默认行为）。编译、CPU 任务用这个
    --device auto      需要在卡上跑时才分配；作业内用 $TASK_DEVICE 拿到卡号

  task-submit 的任务粒度:
    一次占卡任务尽量短，只做真正要用卡的上板步骤。编译、装依赖、生成输入、
    汇总结果放在任务外（必须排队时用 --no-device）；同配置的相关用例可以在
    一次上板里连续跑完；长跑或整套 benchmark 不要一直占卡。

  AI 助手可运行 task-submit --skill 查看用卡规范，或用 task-submit --skill staging
  查看本机内存预算、父子任务脚本写法和提交示例。

父子任务（按需使用）
  权重需要常驻主机内存等卡时，一次提交两个入口。父任务读权重时不占卡，
  调用 task_staging.ready_and_wait() 发布数据后才排卡。每个父任务最多有一个
  设备子任务。加 --device-num N 可让这个子任务使用多张卡。
  task-submit --memory 80GiB --prepare 'python replay.py prepare' \
    --device auto --run 'python replay.py run --device "$TASK_DEVICE"'

提交:
  task-submit --no-device --run "command"      不占卡执行（编译 / CPU 测试）
  task-submit "command"                        提交任务，返回 task-id（默认不分配 NPU 卡）
  task-submit --run "command"                  提交并等待完成（一步到位，默认不分配 NPU 卡）
  task-submit --device auto --run "..."        自动分配空闲 NPU 卡
  task-submit --device auto --device-num 2 --run "..."  自动分配 2 张空闲 NPU 卡
  task-submit --device N --run "..."           指定 NPU 卡号
  task-submit -i --run "command"               交互式执行（可向任务输入 stdin）

查询:
  task-submit --version                        显示已安装源码 revision
  task-submit --skill                          输出用卡操作规范（供 AI 助手读取）
  task-submit --skill staging                  只看权重准备和父子任务用法
  task-submit --monitor --json                  整机只读资源快照（所有提交用户）
  task-submit --wait <task-id>                 等待任务完成并实时输出日志
  task-submit --timeout N --wait <task-id>     自定义排队超时(秒，默认 600)
  task-submit --status <task-id>               查看任务状态
  task-submit --why <task-id>                  查看最近一次调度的排队原因
  task-submit --device-usage <task-id> [--json] 查看设备采样和疑似空闲记录
  task-submit --usage-ranking                  查看用户占卡有效时间排名（近 2 天，低者在前；不含 30 秒以内的任务）
  task-submit --log <task-id>                  查看任务日志（已完成或运行中）
  task-submit --usage-monitor --json             只读卡时快照（今日、7天、30天）
  task-submit --stats [--days N]               查看 NPU 使用统计（默认近 7 天）
  task-submit --usage status                    查看归档功能状态
  sudo task-submit --usage day --date YYYY-MM-DD 查看管理员日统计

用卡采样指标（--stats / --device-usage / --usage-ranking 共用）:
  占卡后按卡每 15 秒采样一次；查询失败、超时记为未知，不算空闲。
   实际用卡时间  卡真正有计算活动的累计时长（有效卡秒 / 3600），单位小时；
                 编译、初始化、空闲都不计入。
   占卡有效时间  有计算活动的卡秒 / 占卡卡秒，上限 100%；
                 采样空洞不计；无有效样本时为未知，不当作 0。
   疑似空闲      拿到全部卡后连续 60 秒有效零计算才标记，不杀任务、不释放卡。
   采样完整度    连续有效采样卡秒 / 占卡卡秒；反映采样数据可信度，不是利用率；
                 任务头尾与采样空洞都不计入分子，所以通常低于 100%。
   有效样本      成功采到的单卡次数，随卡数和占卡时长增加，短任务可能为 0。
  --stats 非 root 只看自己的记录；--usage-ranking 汇总所有用户，且不统计整体
  时长不超过 30 秒的任务。采样仅供参考，不参与调度和权威卡时统计。

管理:
  task-submit --list                           查看调度、父子任务内存预算、提交限制、日志清理及队列
  账号被禁止提交或超过提交频率、任务数量上限时返回 75，不入队。默认合计排队和运行中的任务。
  task-submit --emergency [list]               查看紧急队列授权（默认无人，仅限紧急情况）
  sudo task-submit --emergency grant <user> [--minutes N]  最高优先级，默认 5 分钟，最多 720 分钟（12 小时）
  sudo task-submit --emergency revoke <user>   立即撤销紧急权限
  task-submit --priority [list]                查看紧急授权、任务置顶及优先排队授权
  sudo task-submit --priority boost <task-id>...   按给定顺序置顶 Pending 任务，最长 30 分钟
  sudo task-submit --priority unboost <task-id>... 撤销指定任务的置顶
  sudo task-submit --priority grant <user> [--days N]  授权优先排队（默认/最多 14 天）
  sudo task-submit --priority revoke <user>    立即撤销授权
  task-submit --cancel <task-id>               取消尚未执行的任务
  task-submit --kill <task-id>                 取消排队任务或终止运行任务（含其他用户）
  task-submit --clean [--days N]               按天归档完成记录和日志，超过 N 天删除（默认 7，不清排队任务）
  task-submit --maintenance [on|off|status]    维护模式管理
  task-submit --find <子串>                     按完整命令匹配，只输出 task-id（供脚本/CI 用）
                                               --list 的命令列会被截断，不可用于脚本匹配
  task-submit --devices [list|reset|status]    查询/设置可用设备白名单
                                               status/list 同时显示 auto 策略来源、交集与冲突
                                               设备列表形如 "2,3,4,5"，reset 清除运行时覆盖

选项:
  --no-device     不分配 NPU 卡（默认行为，写出来更明确）。与 --device-num 同用会报错；
                  也别和 --device 混写（后写的生效）
  --prepare CMD   先在主机准备数据，通知就绪后再排设备；需要 --memory 和设备请求
  --memory SIZE   本次主机内存峰值预约，例如 80GiB；父子任务默认启用，MEMORY_BUDGET=0 可关闭
  --memory-timeout N  等预加载顺序、内存配额及准备名额的总上限，默认 600 秒；0 不限
  --prepare-timeout N 主机准备上限，默认 300 秒；0 不限。进入等卡后停止计时
  --timeout N     设置排队等待超时(秒)，任务运行后不再计时；0=一直等
  --device auto   自动分配空闲 NPU 卡（需要 NPU 时必须指定）
  --freq MHz      可选，指定本次任务的 A5 AI Core 频率档位（见 --list），省略时不调频
  --device-num N  自动分配 N 张空闲 NPU 卡（需配合 --device auto，或单独使用）
                  若每仓 task-submit.conf 配了 DEVICE_SEQ_<N>，则改为固定使用该卡号
                  序列（精确锁，等价于 --device <序列>；卡忙则排队等这几张）。
                  该序列须落在 DEVICE_WHITELIST 内，越界需加 --ignore-whitelist
  --device N      指定 NPU 卡号（N 为整数或逗号分隔多卡）
                  若每仓配了 DEVICE_GROUP_AFFINITY=1，多卡卡号须同属一个
                  DEVICE_GROUPS 卡组，跨组会被拒绝（见 --devices status）
  --ignore-whitelist  忽略每仓 task-submit.conf 的 DEVICE_WHITELIST 上限，
                  --device auto 回退到全局可用设备（黑名单仍排除）；
                  等价于环境变量 TASKQUEUE_IGNORE_WHITELIST=1，供 daily CI 跑多卡用例超限
                  分号分池的 DEVICE_WHITELIST 不支持此选项
  --ignore-group-affinity  关闭同组（HCCS plane）约束，允许多卡跨组分配。
                  仅当负载确实能跨 plane 通信时使用（如 torch_npu 纯 HCCL
                  collective 加 RoCE）；pypto/simpler 跨组会挂起并楔死卡。
                  等价于环境变量 TASKQUEUE_IGNORE_GROUP_AFFINITY=1
  --interactive/-i 交互模式：转发终端 stdin 到任务进程（需搭配 --run）
  --env VAR       捕获当前 shell 的环境变量（可重复使用）
  --env VAR=VAL   传递指定值的环境变量
  --env-file FILE 从文件读取环境变量（支持 KEY=VAL / export KEY=VAL）
  --ptoas VERSION 从 PTOAS_BASE 选择版本；已有 PTOAS_ROOT 时以环境为准
  --max-time N    任务运行时限(秒，默认 300，0=由服务端决定)，本机硬上限见 --list

示例:
  # 不占卡：编译、CPU 测试
  task-submit --no-device --run "make build"

  # NPU 任务（自动分配卡）
  task-submit --device auto --run "python train.py"

  # 自动分配 2 张卡
  task-submit --device auto --device-num 2 --run "python train.py --devices 0,1"

  # daily CI 超限：跑 8 卡用例，突破每仓白名单（黑名单仍排除）
  task-submit --ignore-whitelist --device auto --device-num 8 --run "bash run_daily_ci.sh"
  # 或在 workflow 的 env 段统一开：TASKQUEUE_IGNORE_WHITELIST=1

  # 指定卡号
  task-submit --device 0 --run "python train.py"

  # 传递自定义环境变量
  task-submit --device auto --env WANDB_PROJECT --env SEED=42 --run "python train.py"

  # 指定 PTOAS 版本
  task-submit --ptoas 0.54 --device auto --run "python train.py"

  # 交互式任务（可在执行过程中输入 prompt）
  task-submit -i --device auto --run "python interactive_train.py"

  # 分步操作
  id=$(task-submit --device auto "python test.py")
  task-submit --wait "$id"

  # 维护模式
  sudo task-submit --maintenance on "升级 CANN 驱动"
  sudo task-submit --maintenance off
EOF
    exit "${1:-1}"
}

# 防止嵌套提交（在 task-daemon 内部禁止再次提交）
if [[ -n "${TASKQUEUE_INSIDE:-}" ]]; then
    echo "${C_RED}错误: 禁止在 task-daemon 内部嵌套提交任务${C_RESET}" >&2
    echo "${C_DIM}提示: 当前命令已在 task-daemon 中执行，直接运行即可${C_RESET}" >&2
    exit 1
fi

# 解析前置选项
while [[ "${1:-}" == --* || "${1:-}" == "-i" ]]; do
    case "$1" in
        --prepare|--memory|--memory-timeout|--prepare-timeout)
            [[ -n "${2:-}" && "$2" != --* ]] || { echo "缺少 $1 参数" >&2; exit 1; }
            STAGE_REQUEST=true
            case "$1" in
                --prepare) STAGE_PREPARE=$2 ;;
                --memory) STAGE_MEMORY=$2 ;;
                --memory-timeout) MEMORY_TIMEOUT=$2 ;;
                --prepare-timeout) PREPARE_TIMEOUT=$2 ;;
            esac
            shift 2 ;;
        --timeout|--max-time)
            [[ -n "${2:-}" && "$2" != --* ]] || { echo "缺少 $1 参数" >&2; exit 1; }
            if [[ "$1" == --timeout ]]; then
                TIMEOUT="$2"; WAIT_OVERRIDE=$2
            else
                MAX_TIME="$2"
            fi
            shift 2 ;;
        --freq)
            if [[ -n "$FREQ_MHZ" || ! "${2:-}" =~ ^[1-9][0-9]{0,4}$ ]]; then
                echo "错误: --freq 只能指定一次，参数为正整数 MHz" >&2
                exit 1
            fi
            FREQ_MHZ="$2"; shift 2 ;;
        --device)
            if [[ -z "${2:-}" || "$2" == --* ]]; then
                echo "${C_RED}错误: --device 需要参数（auto / 卡号 / 卡号列表）${C_RESET}" >&2
                echo "${C_DIM}示例: task-submit --device auto --run \"...\"${C_RESET}" >&2
                echo "${C_DIM}      task-submit --device 2,3 --run \"...\"${C_RESET}" >&2
                exit 1
            fi
            LOCK_DEVICE="$2"; shift 2 ;;
        --device-num|--env|--env-file|--days)
            [[ -n "${2:-}" && "$2" != --* ]] || { echo "缺少 $1 参数" >&2; exit 1; }
            case "$1" in
                --device-num) DEVICE_NUM="$2" ;;
                --env) EXTRA_ENVS+=("$2") ;;
                --env-file) ENV_FILES+=("$2") ;;
                --days) CLEAN_DAYS="$2" ;;
            esac
            shift 2 ;;
        --no-device) NO_DEVICE_REQUEST=true; LOCK_DEVICE=none; shift ;;
        --ignore-whitelist) IGNORE_WHITELIST=1; shift ;;
        --ignore-group-affinity) IGNORE_GROUP_AFFINITY=1; shift ;;
        --run)       RUN_MODE=true; shift ;;
        --interactive|-i) INTERACTIVE=true; shift ;;
        --ptoas)
            if [[ -z "${2:-}" || "$2" == --* ]]; then
                echo "${C_RED}错误: --ptoas 需要版本号（例如 0.54）${C_RESET}" >&2
                exit 1
            fi
            PTOAS_VERSION="$2"; shift 2 ;;
        # 子命令：不在此处消费，留给下面的主 case 分派
        --version|--skill|--device-usage|--usage-ranking|--wait|--why|--status|--log|--cancel|--kill|--list|--clean|--maintenance|--devices|--find|--stats|--usage|--priority|--emergency|--help|-h)
            break ;;
        # 未知选项必须硬失败。此处曾是 `*) break`，会把未识别的 flag 连同其后的
        # --run/--timeout 一起当作任务命令提交，且 RUN_MODE 未置位时静默 exit 0
        # —— CI 因此看不出测试根本没跑。
        --*)
            echo "${C_RED}错误: 未知选项 '$1'${C_RESET}" >&2
            echo "${C_DIM}如果这是新版本的选项，说明本机 task-submit 过旧，请重新部署${C_RESET}" >&2
            echo "${C_DIM}可用选项见 task-submit --help${C_RESET}" >&2
            exit 1 ;;
        *) break ;;
    esac
done

is_positive_int() {
    # Bound decimal input before Bash's signed 64-bit pool comparisons.
    [[ "$1" =~ ^[1-9][0-9]{0,17}$ ]]
}

normalize_device_request() {
    # Normalize the legacy auto:N spelling before checking pool capacity.
    if [[ -z "$DEVICE_NUM" && "$LOCK_DEVICE" =~ ^auto:([1-9][0-9]*)$ ]]; then
        DEVICE_NUM=${BASH_REMATCH[1]}
        LOCK_DEVICE=auto
    fi
    case "$LOCK_DEVICE" in
        ""|none|auto) ;;
        *)
            if ! device_list_is_valid "$LOCK_DEVICE"; then
                echo "错误: --device 格式无效，请使用 auto、单个卡号或逗号分隔的卡号列表（如 0,1）" >&2
                exit 1
            fi
            if [[ "$LOCK_DEVICE" == *,* && -n "$(device_list_duplicates "$LOCK_DEVICE")" ]]; then
                echo "错误: --device 不能包含重复卡号" >&2
                exit 1
            fi
            ;;
    esac
    if [[ -n "$DEVICE_NUM" ]] && ! is_positive_int "$DEVICE_NUM"; then
        echo "${C_RED}错误: --device-num 必须为正整数，最多 18 位${C_RESET}" >&2
        exit 1
    fi

    if [[ -z "$LOCK_DEVICE" && -n "$DEVICE_NUM" ]]; then
        LOCK_DEVICE="auto"
    fi

    if [[ "$LOCK_DEVICE" == "none" && -n "$DEVICE_NUM" ]]; then
        echo "${C_RED}错误: --no-device 不能与 --device-num 同时使用${C_RESET}" >&2
        exit 1
    fi

    if [[ -n "$DEVICE_NUM" && -n "$LOCK_DEVICE" && "$LOCK_DEVICE" != "auto" && "$LOCK_DEVICE" != "none" ]]; then
        echo "${C_RED}错误: --device-num 仅支持与 --device auto 搭配使用${C_RESET}" >&2
        exit 1
    fi
}

build_device_request() {
    if [[ "$LOCK_DEVICE" != "auto" ]]; then
        echo "$LOCK_DEVICE"
        return
    fi

    local count="${DEVICE_NUM:-1}"
    if [[ "$count" == "1" ]]; then
        echo "auto"
    else
        echo "auto:$count"
    fi
}

is_auto_device_request() {
    local request
    request="$(build_device_request)"
    [[ "$request" == "auto" || "$request" == auto:* ]]
}

# Count distinct physical devices represented by DEVICE/auto:N. This mirrors
# the daemon's scheduler-side check and is used only for user-facing notices;
# the daemon remains authoritative under concurrent submissions.
device_request_count() {
    local request="$1" id
    local -a ids
    local -A seen=()
    case "$request" in
        ""|none) printf '0' ;;
        auto) printf '1' ;;
        auto:*)
            if [[ "$request" =~ ^auto:([1-9][0-9]*)$ ]]; then
                printf '%s' "${BASH_REMATCH[1]}"
            else
                printf '0'
            fi
            ;;
        *)
            if [[ ! "$request" =~ ^[0-9]+(,[0-9]+)*$ ]]; then
                printf '0'
                return
            fi
            IFS=',' read -ra ids <<< "$request"
            for id in "${ids[@]}"; do seen["$id"]=1; done
            printf '%s' "${#seen[@]}"
            ;;
    esac
}

eight_card_policy_enabled() {
    [[ "$MAX_CONCURRENT_8_CARD_TASKS" =~ ^[1-9][0-9]*$ ]]
}

show_eight_card_policy_notice() {
    local request="$1"
    eight_card_policy_enabled || return 0
    [[ "$(device_request_count "$request")" -eq 8 ]] || return 0
    if [[ "$MAX_CONCURRENT_8_CARD_TASKS" -eq 1 ]]; then
        echo "${C_YELLOW}提示: 当前服务器同时只运行一个 8 卡用例；如已有 8 卡用例运行，本任务会继续排队，不阻塞后续小卡任务。${C_RESET}" >&2
    else
        echo "${C_YELLOW}提示: 当前服务器同时最多运行 ${MAX_CONCURRENT_8_CARD_TASKS} 个 8 卡用例；超出时任务会继续排队。${C_RESET}" >&2
    fi
}

detect_auto_device_pool() {
    local n
    n=$(ls -1 /dev/davinci[0-9]* 2>/dev/null | wc -l)
    [[ "$n" =~ ^[0-9]+$ ]] || n=0
    [[ $n -lt 1 ]] && n=2
    seq -s, 0 $((n - 1))
}

# Resolve the same global auto-allocation pool as task-daemon:
# runtime override > installed AVAILABLE_DEVICES > device detection.
load_global_auto_pool() {
    local include_detection_detail="${1:-0}"
    local runtime_file="$STATE_DIR/available_devices"
    RUNTIME_AUTO_POOL=""
    [[ -f "$runtime_file" ]] && RUNTIME_AUTO_POOL="$(tr -d '[:space:]' < "$runtime_file" 2>/dev/null)"
    DETECTED_AUTO_POOL=""
    if [[ "$include_detection_detail" == "1" ||
          ( -z "$RUNTIME_AUTO_POOL" && -z "$CONFIG_AUTO_POOL" ) ]]; then
        DETECTED_AUTO_POOL="$(detect_auto_device_pool)"
    fi

    if [[ -n "$RUNTIME_AUTO_POOL" ]]; then
        GLOBAL_AUTO_POOL="$RUNTIME_AUTO_POOL"
        GLOBAL_AUTO_POOL_SOURCE="runtime:$runtime_file"
    elif [[ -n "$CONFIG_AUTO_POOL" ]]; then
        GLOBAL_AUTO_POOL="$CONFIG_AUTO_POOL"
        GLOBAL_AUTO_POOL_SOURCE="config:$CONF_FILE"
    else
        GLOBAL_AUTO_POOL="$DETECTED_AUTO_POOL"
        GLOBAL_AUTO_POOL_SOURCE="detected:/dev/davinci*"
    fi
}

device_list_intersection() {
    local left="$1" right="$2" item
    local -a left_arr result=()
    IFS=',' read -ra left_arr <<< "$left"
    for item in "${left_arr[@]}"; do
        [[ -n "$item" && ",$right," == *",$item,"* ]] && result+=("$item")
    done
    (IFS=,; echo "${result[*]}")
}

device_list_subtract() {
    local base="$1" removed="$2" item
    local -a base_arr result=()
    IFS=',' read -ra base_arr <<< "$base"
    for item in "${base_arr[@]}"; do
        [[ -z "$item" ]] && continue
        [[ -n "$removed" && ",$removed," == *",$item,"* ]] && continue
        result+=("$item")
    done
    (IFS=,; echo "${result[*]}")
}

device_list_difference() {
    local left="$1" right="$2"
    device_list_subtract "$left" "$right"
}

device_list_count() {
    local list="$1" item count=0
    local -a items
    local -A seen=()
    IFS=',' read -ra items <<< "$list"
    for item in "${items[@]}"; do
        [[ -n "$item" && -z "${seen[$item]:-}" ]] || continue
        seen["$item"]=1
        count=$((count + 1))
    done
    echo "$count"
}

device_list_is_valid() {
    local list="$1"
    [[ -z "$list" || "$list" =~ ^(0|[1-9][0-9]*)(,(0|[1-9][0-9]*))*$ ]]
}

device_list_duplicates() {
    local list="$1" item
    local -a items duplicates=()
    local -A seen=() reported=()
    IFS=',' read -ra items <<< "$list"
    for item in "${items[@]}"; do
        [[ -n "$item" ]] || continue
        if [[ -n "${seen[$item]:-}" && -z "${reported[$item]:-}" ]]; then
            duplicates+=("$item")
            reported["$item"]=1
        fi
        seen["$item"]=1
    done
    (IFS=,; echo "${duplicates[*]}")
}

show_device_list_health() {
    local indent="$1" label="$2" list="$3" duplicates
    [[ -n "$list" ]] || return 0
    if ! device_list_is_valid "$list"; then
        echo "${indent}${C_RED}INVALID${C_RESET}: $label 格式无效，应为逗号分隔的非负整数"
        return 1
    fi
    duplicates="$(device_list_duplicates "$list")"
    if [[ -n "$duplicates" ]]; then
        echo "${indent}${C_YELLOW}警告${C_RESET}: $label 包含重复卡号 [$duplicates]"
    fi
    return 0
}

format_device_pool() {
    local list="$1"
    printf '[%s] (%s 张)' "$list" "$(device_list_count "$list")"
}

# 校验卡组（TASKQUEUE_DEVICE_POOL）：格式 + 与全局白名单是否有交集
# 仅 --device auto 时才真正约束分配；提前拦截"卡组与白名单无交集 → 任务永远排队"
validate_device_pool() {
    is_auto_device_request || return 0
    [[ -z "$DEVICE_POOL" ]] && return 0
    if [[ ! "$DEVICE_POOL" =~ ^[0-9]+(,[0-9]+)*$ ]]; then
        echo "${C_RED}错误: TASKQUEUE_DEVICE_POOL 格式无效: '$DEVICE_POOL'${C_RESET}" >&2
        echo "${C_DIM}应为逗号分隔的非负整数，如 TASKQUEUE_DEVICE_POOL=2,3,4,5${C_RESET}" >&2
        exit 1
    fi
    local allow="$GLOBAL_AUTO_POOL"
    [[ -z "$allow" ]] && return 0
    local p
    local -a _pool
    IFS=',' read -ra _pool <<< "$DEVICE_POOL"
    for p in "${_pool[@]}"; do
        [[ ",$allow," == *",$p,"* ]] && return 0
    done
    echo "${C_RED}错误: 卡组 [$DEVICE_POOL] 与系统可用设备白名单 [$allow] 无交集，任务无法分配${C_RESET}" >&2
    echo "${C_DIM}全局池来源: $GLOBAL_AUTO_POOL_SOURCE；请调整卡组，或用 task-submit --devices status 查看详情${C_RESET}" >&2
    exit 1
}

# 从当前目录逐级向上查找每仓配置文件（命中第一个即用）
find_device_conf() {
    if [[ -n "${TASKQUEUE_DEVICE_CONF:-}" ]]; then
        [[ -f "$TASKQUEUE_DEVICE_CONF" ]] && { echo "$TASKQUEUE_DEVICE_CONF"; return 0; }
        return 1
    fi
    local dir
    dir="$(pwd)"
    while [[ -n "$dir" ]]; do
        if [[ -f "$dir/$DEVICE_CONF_NAME" ]]; then
            echo "$dir/$DEVICE_CONF_NAME"
            return 0
        fi
        [[ "$dir" == "/" ]] && break
        dir="$(dirname "$dir")"
    done
    return 1
}

# 只取指定键的值，不 source（避免任意代码执行）；剥注释/空白/引号
read_conf_field() {
    local key="$1" file="$2" line
    line=$(grep -m1 "^[[:space:]]*${key}=" "$file" 2>/dev/null) || return 0
    line="${line#*=}"
    line="${line%%#*}"
    line="${line//[[:space:]]/}"
    line="${line#\"}" ; line="${line%\"}"
    line="${line#\'}" ; line="${line%\'}"
    echo "$line"
}

# 加载每仓设备策略（白名单/黑名单）
load_device_conf() {
    local conf
    conf="$(find_device_conf)" || return 0
    DEVICE_CONF_PATH="$conf"
    CONF_WHITELIST_RAW="$(read_conf_field DEVICE_WHITELIST "$conf")"
    CONF_BLACKLIST_RAW="$(read_conf_field DEVICE_BLACKLIST "$conf")"
    CONF_WHITELIST="$CONF_WHITELIST_RAW"
    if [[ "$CONF_WHITELIST_RAW" == *';'* ]]; then
        if ! allocation_pools_valid "$CONF_WHITELIST_RAW"; then
            if [[ "$DEVICE_STATUS_MODE" != 1 ]]; then
                echo "${C_RED}错误: $conf 中 DEVICE_WHITELIST 分池格式无效: '$CONF_WHITELIST_RAW'${C_RESET}" >&2
                echo "${C_DIM}应为不重叠的分号分池、池内逗号分卡，如 DEVICE_WHITELIST=\"0,1,2,3;4,5,6,7\"；卡号不能带前导零${C_RESET}" >&2
                exit 1
            fi
        else
            CONF_ALLOCATION_POOLS="$CONF_WHITELIST_RAW"
            CONF_WHITELIST="${CONF_WHITELIST_RAW//;/,}"
        fi
    fi
    CONF_BLACKLIST="$CONF_BLACKLIST_RAW"
    CONF_GROUP_AFFINITY_RAW="$(read_conf_field DEVICE_GROUP_AFFINITY "$conf")"
    case "$CONF_GROUP_AFFINITY_RAW" in
        1|true|TRUE|yes|YES|on|ON) CONF_GROUP_AFFINITY=1 ;;
        ""|0|false|FALSE|no|NO|off|OFF) CONF_GROUP_AFFINITY=0 ;;
        *)
            echo "${C_RED}错误: $conf 中 DEVICE_GROUP_AFFINITY 取值无效: '$CONF_GROUP_AFFINITY_RAW'${C_RESET}" >&2
            echo "${C_DIM}应为 1/0（或 true/false、yes/no、on/off）${C_RESET}" >&2
            exit 1
            ;;
    esac
}

# --- 卡组工具（与 schedulers/_core.sh 的判定口径保持一致） ---

device_groups_valid() {
    local spec="${1//[[:space:]]/}" group id
    local -a groups ids
    local -A seen=()
    [[ -n "$spec" ]] || return 0
    IFS=';' read -ra groups <<< "$spec"
    for group in "${groups[@]}"; do
        [[ "$group" =~ ^[0-9]+(,[0-9]+)*$ ]] || return 1
        IFS=',' read -ra ids <<< "$group"
        for id in "${ids[@]}"; do
            [[ -z "${seen[$id]:-}" ]] || return 1
            seen["$id"]=1
        done
    done
    return 0
}

allocation_pools_valid() {
    local spec="$1" group
    local -a groups
    [[ "$spec" == *';'* && "$spec" != *';' ]] || return 1
    device_groups_valid "$spec" || return 1
    IFS=';' read -ra groups <<< "$spec"
    for group in "${groups[@]}"; do
        [[ "$group" =~ ^(0|[1-9][0-9]*)(,(0|[1-9][0-9]*))*$ ]] || return 1
    done
}

load_device_group_map() {
    (( DEVICE_GROUP_MAP_LOADED )) && return 0
    DEVICE_GROUP_MAP_LOADED=1
    local group id index=0
    local -a groups ids
    [[ -n "$DEVICE_GROUPS" ]] || return 0
    IFS=';' read -ra groups <<< "$DEVICE_GROUPS"
    for group in "${groups[@]}"; do
        [[ -n "$group" ]] || continue
        IFS=',' read -ra ids <<< "$group"
        for id in "${ids[@]}"; do
            [[ -n "$id" ]] && DEVICE_GROUP_OF["$id"]="$index"
        done
        index=$((index + 1))
    done
}

# 未被任何卡组覆盖的卡不与其它卡共享 plane，只能满足单卡请求。
device_group_of() {
    local id="$1"
    load_device_group_map
    if [[ -n "${DEVICE_GROUP_OF[$id]:-}" ]]; then
        printf 'g%s' "${DEVICE_GROUP_OF[$id]}"
    else
        printf 'solo%s' "$id"
    fi
}

# 卡 $1 所在组的成员列表，用于错误信息里指出"它跟谁同组"。
device_group_members() {
    local id="$1" group members
    group="$(device_group_of "$id")"
    case "$group" in
        solo*) printf '%s' "$id"; return ;;
    esac
    members="$(cut -d';' -f"$(( ${group#g} + 1 ))" <<< "$DEVICE_GROUPS")"
    printf '%s' "$members"
}

device_list_same_group() {
    local devices="$1" id group first=""
    local -a ids
    IFS=',' read -ra ids <<< "$devices"
    for id in "${ids[@]}"; do
        [[ -n "$id" ]] || continue
        group="$(device_group_of "$id")"
        if [[ -z "$first" ]]; then
            first="$group"
        elif [[ "$group" != "$first" ]]; then
            return 1
        fi
    done
    return 0
}

# 候选卡按组切分后每组各有几张，形如 "[0,1] (2 张)  [2,3] (2 张)"。
format_group_breakdown() {
    local list="$1" id group out=""
    local -a ids order=()
    local -A members=()
    IFS=',' read -ra ids <<< "$list"
    for id in "${ids[@]}"; do
        [[ -n "$id" ]] || continue
        group="$(device_group_of "$id")"
        if [[ -z "${members[$group]:-}" ]]; then
            order+=("$group")
            members["$group"]="$id"
        else
            members["$group"]="${members[$group]},$id"
        fi
    done
    for group in "${order[@]}"; do
        out+="  $(format_device_pool "${members[$group]}")"
    done
    printf '%s' "${out#  }"
}

# 单个卡组最多能贡献几张候选卡：同组约束下这才是多卡请求的真实上限。
device_group_max_size() {
    local list="$1" id group max=0
    local -a ids
    local -A tally=()
    IFS=',' read -ra ids <<< "$list"
    for id in "${ids[@]}"; do
        [[ -n "$id" ]] || continue
        group="$(device_group_of "$id")"
        tally["$group"]=$(( ${tally[$group]:-0} + 1 ))
        (( tally[$group] > max )) && max=${tally[$group]}
    done
    printf '%s' "$max"
}

show_device_policy_sources() {
    local runtime_file="$STATE_DIR/available_devices"
    local base effective outside git_root seq_key seq outside_seq seq_n duplicates
    local base_valid=1
    local runtime_valid=1 config_valid=1 detected_valid=1 global_valid=1
    local env_valid=1 whitelist_valid=1 blacklist_valid=1 groups_valid=0

    echo ""
    echo "${C_BOLD}=== Auto 设备策略来源 ===${C_RESET}"
    if [[ -n "$RUNTIME_AUTO_POOL" ]]; then
        echo "  ${C_GREEN}运行时覆盖${C_RESET} $(format_device_pool "$RUNTIME_AUTO_POOL")  $runtime_file"
        show_device_list_health "    " "运行时覆盖" "$RUNTIME_AUTO_POOL" || runtime_valid=0
    else
        echo "  ${C_DIM}运行时覆盖${C_RESET} 未设置  $runtime_file"
    fi
    if [[ -n "$CONFIG_AUTO_POOL" ]]; then
        if [[ -n "$RUNTIME_AUTO_POOL" ]]; then
            echo "  ${C_DIM}静态配置${C_RESET}   $(format_device_pool "$CONFIG_AUTO_POOL")  $CONF_FILE（被运行时覆盖）"
        else
            echo "  ${C_GREEN}静态配置${C_RESET}   $(format_device_pool "$CONFIG_AUTO_POOL")  $CONF_FILE"
        fi
        show_device_list_health "    " "AVAILABLE_DEVICES" "$CONFIG_AUTO_POOL" || config_valid=0
    else
        echo "  ${C_DIM}静态配置${C_RESET}   未设置  $CONF_FILE"
    fi
    if [[ "$GLOBAL_AUTO_POOL_SOURCE" == detected:* ]]; then
        echo "  ${C_GREEN}自动探测${C_RESET}   $(format_device_pool "$DETECTED_AUTO_POOL")  /dev/davinci*"
    else
        echo "  ${C_DIM}自动探测${C_RESET}   $(format_device_pool "$DETECTED_AUTO_POOL")  /dev/davinci*（当前未采用）"
    fi
    show_device_list_health "    " "自动探测设备列表" "$DETECTED_AUTO_POOL" || detected_valid=0
    case "$GLOBAL_AUTO_POOL_SOURCE" in
        runtime:*) global_valid="$runtime_valid" ;;
        config:*) global_valid="$config_valid" ;;
        detected:*) global_valid="$detected_valid" ;;
    esac
    echo "  ${C_BOLD}全局生效池${C_RESET} $(format_device_pool "$GLOBAL_AUTO_POOL")  来源=$GLOBAL_AUTO_POOL_SOURCE"

    if [[ -n "$DEVICE_GROUPS" ]]; then
        if device_groups_valid "$DEVICE_GROUPS"; then
            echo "  ${C_CYAN}卡组拓扑${C_RESET}   $(format_group_breakdown "$GLOBAL_AUTO_POOL")  DEVICE_GROUPS@$CONF_FILE"
            groups_valid=1
        else
            echo "  ${C_CYAN}卡组拓扑${C_RESET}   $DEVICE_GROUPS  DEVICE_GROUPS@$CONF_FILE"
            echo "    ${C_RED}INVALID${C_RESET}: 应为分号分隔的卡组、组内逗号分隔、同一张卡不得出现在两个组，如 \"0,1;2,3\""
        fi
    else
        echo "  ${C_DIM}卡组拓扑${C_RESET}   未设置  DEVICE_GROUPS@$CONF_FILE（同组约束无从生效）"
    fi

    if [[ -n "$ENV_DEVICE_POOL" ]]; then
        echo "  ${C_CYAN}环境卡组${C_RESET}   $(format_device_pool "$ENV_DEVICE_POOL")  TASKQUEUE_DEVICE_POOL"
        show_device_list_health "    " "TASKQUEUE_DEVICE_POOL" "$ENV_DEVICE_POOL" || env_valid=0
    else
        echo "  ${C_DIM}环境卡组${C_RESET}   未设置"
    fi

    if [[ -n "$DEVICE_CONF_PATH" ]]; then
        echo "  ${C_CYAN}仓库配置${C_RESET}   $DEVICE_CONF_PATH"
        if [[ -n "$CONF_ALLOCATION_POOLS" ]]; then
            echo "    DEVICE_WHITELIST=$CONF_ALLOCATION_POOLS（分号分池；跨池不分配）"
            if [[ "$IGNORE_WHITELIST" == "1" ]]; then
                echo "      ${C_RED}INVALID${C_RESET}: 分池白名单不可使用 --ignore-whitelist"
                whitelist_valid=0
            fi
        else
            echo "    DEVICE_WHITELIST=$(format_device_pool "$CONF_WHITELIST_RAW")"
            if [[ "$CONF_WHITELIST_RAW" == *';'* ]]; then
                echo "      ${C_RED}INVALID${C_RESET}: DEVICE_WHITELIST 分池格式无效（分号分池、卡号不得重复或带前导零）"
                whitelist_valid=0
            else
                show_device_list_health "      " "DEVICE_WHITELIST" "$CONF_WHITELIST_RAW" || whitelist_valid=0
            fi
        fi
        echo "    DEVICE_BLACKLIST=$(format_device_pool "$CONF_BLACKLIST_RAW")"
        show_device_list_health "      " "DEVICE_BLACKLIST" "$CONF_BLACKLIST_RAW" || blacklist_valid=0
        echo "    DEVICE_GROUP_AFFINITY=${CONF_GROUP_AFFINITY_RAW:-未设置}"
        if [[ "$CONF_GROUP_AFFINITY" == "1" ]]; then
            if [[ -z "$DEVICE_GROUPS" ]]; then
                echo "      ${C_RED}多卡被拒${C_RESET}: 本机未配置 DEVICE_GROUPS，无从判断同组；多卡任务提交即报错（单卡不受影响）"
            elif [[ "$IGNORE_GROUP_AFFINITY" == "1" ]]; then
                echo "      ${C_YELLOW}已放行${C_RESET}: --ignore-group-affinity/TASKQUEUE_IGNORE_GROUP_AFFINITY 关闭了同组约束"
            else
                echo "      ${C_GREEN}生效${C_RESET}: 多卡任务的卡必须同组，否则提交即报错"
            fi
        fi
        if git_root=$(git -C "$(pwd)" rev-parse --show-toplevel 2>/dev/null); then
            case "$DEVICE_CONF_PATH" in
                "$git_root"|"$git_root"/*) ;;
                *) echo "  ${C_YELLOW}警告${C_RESET}: 配置位于当前 Git 仓库根目录之外，由向上搜索继承" ;;
            esac
        fi
    elif [[ -n "${TASKQUEUE_DEVICE_CONF:-}" ]]; then
        echo "  ${C_YELLOW}仓库配置${C_RESET}   显式路径不存在: $TASKQUEUE_DEVICE_CONF"
    else
        echo "  ${C_DIM}仓库配置${C_RESET}   从 $(pwd) 向上搜索，未找到 $DEVICE_CONF_NAME"
    fi

    # Preserve the existing policy precedence for compatibility. Only require
    # the selected base source to be valid: an invalid but overridden env pool,
    # or a whitelist explicitly ignored by the user, does not affect allocation.
    if [[ "$IGNORE_WHITELIST" == "1" && -z "$CONF_ALLOCATION_POOLS" || -z "$CONF_WHITELIST_RAW" ]]; then
        base="${ENV_DEVICE_POOL:-$GLOBAL_AUTO_POOL}"
        [[ -z "$ENV_DEVICE_POOL" || "$env_valid" == "1" ]] || base_valid=0
    else
        base="$CONF_WHITELIST"
        [[ "$whitelist_valid" == "1" ]] || base_valid=0
        if [[ -n "$ENV_DEVICE_POOL" ]]; then
            echo "  ${C_YELLOW}兼容提示${C_RESET}: 仓库白名单优先于 TASKQUEUE_DEVICE_POOL；当前未改动该历史行为"
        fi
    fi

    if [[ "$global_valid" == "1" && "$base_valid" == "1" && "$blacklist_valid" == "1" ]]; then
        base="$(device_list_subtract "$base" "$CONF_BLACKLIST_RAW")"
        effective="$(device_list_intersection "$GLOBAL_AUTO_POOL" "$base")"
        outside="$(device_list_difference "$base" "$GLOBAL_AUTO_POOL")"
        echo "  ${C_BOLD}最终 auto 候选${C_RESET} $(format_device_pool "$effective")"
        if [[ -n "$CONF_ALLOCATION_POOLS" ]]; then
            local group candidate max_pool=0 count
            local -a allocation_groups
            IFS=';' read -ra allocation_groups <<< "$CONF_ALLOCATION_POOLS"
            echo "  ${C_BOLD}逻辑分池候选${C_RESET}"
            for group in "${allocation_groups[@]}"; do
                candidate="$(device_list_intersection "$effective" "$group")"
                count="$(device_list_count "$candidate")"
                (( count > max_pool )) && max_pool=$count
                echo "    $(format_device_pool "$candidate")  原池=[$group]"
            done
            echo "  ${C_BOLD}分池单次上限${C_RESET} ${max_pool} 张（不跨池凑卡）"
        fi
        [[ -z "$outside" ]] || echo "  ${C_YELLOW}冲突${C_RESET}: 项目/环境策略中的 $(format_device_pool "$outside") 不在全局生效池，daemon 不会分配"
        [[ -n "$effective" ]] || echo "  ${C_RED}冲突${C_RESET}: 各层策略交集为空，auto 任务无法获得设备"
        if [[ "$CONF_GROUP_AFFINITY" == "1" && "$IGNORE_GROUP_AFFINITY" != "1" &&
              "$groups_valid" == "1" && -n "$effective" ]]; then
            echo "  ${C_BOLD}同组候选${C_RESET}   $(format_group_breakdown "$effective")"
            echo "  ${C_BOLD}多卡上限${C_RESET}   $(device_group_max_size "$effective") 张（单次 --device-num 的最大值；跨组不分配）"
        fi
    else
        echo "  ${C_RED}最终 auto 候选无法计算${C_RESET}: 请先修复上面的 INVALID 设备列表"
    fi

    if [[ -n "$DEVICE_CONF_PATH" ]]; then
        while IFS= read -r seq_key; do
            [[ -n "$seq_key" ]] || continue
            seq="$(read_conf_field "$seq_key" "$DEVICE_CONF_PATH")"
            echo "    $seq_key=$(format_device_pool "$seq")"
            if ! device_list_is_valid "$seq"; then
                echo "      ${C_RED}INVALID${C_RESET}: $seq_key 格式无效，应为逗号分隔的非负整数"
                continue
            fi
            seq_n="${seq_key#DEVICE_SEQ_}"
            if [[ "$(device_list_count "$seq")" -ne "$seq_n" ]]; then
                echo "      ${C_RED}INVALID${C_RESET}: 配置了 $(device_list_count "$seq") 张不同的卡，但键名要求 $seq_n 张"
            fi
            duplicates="$(device_list_duplicates "$seq")"
            if [[ -n "$duplicates" ]]; then
                echo "      ${C_RED}INVALID${C_RESET}: 包含重复卡号 [$duplicates]"
            fi
            if [[ "$blacklist_valid" == "1" ]]; then
                outside_seq="$(device_list_intersection "$seq" "$CONF_BLACKLIST_RAW")"
                [[ -z "$outside_seq" ]] || echo "      ${C_RED}INVALID${C_RESET}: 包含黑名单卡 $(format_device_pool "$outside_seq")"
            fi
            if [[ "$whitelist_valid" == "1" && -n "$CONF_WHITELIST_RAW" ]]; then
                outside_seq="$(device_list_difference "$seq" "$CONF_WHITELIST_RAW")"
                if [[ -n "$outside_seq" ]]; then
                    if [[ "$IGNORE_WHITELIST" == "1" ]]; then
                        echo "      ${C_YELLOW}兼容提示${C_RESET}: 其中 $(format_device_pool "$outside_seq") 超出仓库白名单，当前由 --ignore-whitelist 放行"
                    else
                        echo "      ${C_RED}冲突${C_RESET}: 其中 $(format_device_pool "$outside_seq") 超出仓库白名单；提交此固定序列会失败"
                    fi
                fi
            fi
            if [[ "$global_valid" == "1" ]]; then
                outside_seq="$(device_list_difference "$seq" "$GLOBAL_AUTO_POOL")"
            else
                outside_seq=""
            fi
            if [[ -n "$outside_seq" ]]; then
                echo "      ${C_YELLOW}兼容提示${C_RESET}: 其中 $(format_device_pool "$outside_seq") 超出全局 auto 池；固定序列当前仍按显式卡号语义提交"
            fi
        done < <(awk -F= '
            /^[[:space:]]*DEVICE_SEQ_[0-9]+[[:space:]]*=/ {
                key=$1; gsub(/[[:space:]]/, "", key)
                if (!seen[key]++) print key
            }
        ' "$DEVICE_CONF_PATH")
    fi
}

# 每仓“按卡数固定卡号序列”：--device auto --device-num N（含 --device-num N 单用）
# 命中 conf 里的 DEVICE_SEQ_<N> 时，把请求转成显式卡号（精确锁 = 等价于 --device <序列>），
# 不再走 auto 选空闲卡。
# 约束（白名单仍是本仓硬边界，固定序列不得默默越界）：
#   - SEQ 必须落在 DEVICE_WHITELIST 内（白名单非空时）；越界需显式 --ignore-whitelist 放行。
#   - SEQ 不得包含 DEVICE_BLACKLIST 的卡；黑名单是绝对禁用，--ignore-whitelist 也不放行。
# 与显式 --device 不冲突（后者本就不是 auto，走不到这里）。
apply_device_sequence() {
    is_auto_device_request || return 0
    [[ -n "$DEVICE_CONF_PATH" ]] || return 0

    local n="${DEVICE_NUM:-1}"
    is_positive_int "$n" || return 0

    local seq
    seq="$(read_conf_field "DEVICE_SEQ_${n}" "$DEVICE_CONF_PATH")"
    [[ -z "$seq" ]] && return 0

    # 格式校验：逗号分隔的非负整数
    if ! device_list_is_valid "$seq"; then
        echo "${C_RED}错误: 配置文件 $DEVICE_CONF_PATH 中 DEVICE_SEQ_${n} 格式无效: '$seq'${C_RESET}" >&2
        echo "${C_DIM}卡号不允许前导零，应为逗号分隔的非负整数、个数等于 ${n}，如 DEVICE_SEQ_${n}=0,1,2,3${C_RESET}" >&2
        exit 1
    fi

    # 张数必须与请求卡数一致，否则是配置错误（比如 4 卡只列了 3 张）
    local -a seq_arr
    IFS=',' read -ra seq_arr <<< "$seq"
    if [[ "${#seq_arr[@]}" -ne "$n" ]]; then
        echo "${C_RED}错误: DEVICE_SEQ_${n} 配了 ${#seq_arr[@]} 张卡 [$seq]，与请求的 ${n} 张不一致${C_RESET}" >&2
        echo "${C_DIM}见 $DEVICE_CONF_PATH${C_RESET}" >&2
        exit 1
    fi

    # 卡号不能重复（精确锁重复卡号必然在 daemon 侧锁卡失败）
    local uniq_count
    uniq_count=$(printf '%s\n' "${seq_arr[@]}" | sort -u | wc -l)
    if [[ "$uniq_count" -ne "${#seq_arr[@]}" ]]; then
        echo "${C_RED}错误: DEVICE_SEQ_${n} 存在重复卡号 [$seq]${C_RESET}" >&2
        echo "${C_DIM}见 $DEVICE_CONF_PATH${C_RESET}" >&2
        exit 1
    fi

    # 格式无误的前提下，先按每仓白/黑名单核对再放行。
    local c
    # 黑名单：绝对禁用，即便 --ignore-whitelist 也不放行（与 auto 语义一致：黑名单始终排除）
    if [[ -n "$CONF_BLACKLIST" ]]; then
        local bl=",${CONF_BLACKLIST}," hit=()
        for c in "${seq_arr[@]}"; do
            [[ "$bl" == *",$c,"* ]] && hit+=("$c")
        done
        if [[ ${#hit[@]} -gt 0 ]]; then
            echo "${C_RED}错误: DEVICE_SEQ_${n}=[$seq] 含黑名单卡 [$(IFS=,; echo "${hit[*]}")]，黑名单卡绝不可用${C_RESET}" >&2
            echo "${C_DIM}见 $DEVICE_CONF_PATH（DEVICE_BLACKLIST=$CONF_BLACKLIST）${C_RESET}" >&2
            exit 1
        fi
    fi
    # 白名单：SEQ 必须是白名单子集；越界需 --ignore-whitelist 显式放行
    if [[ -n "$CONF_WHITELIST" ]]; then
        local wl=",${CONF_WHITELIST}," out=()
        for c in "${seq_arr[@]}"; do
            [[ "$wl" == *",$c,"* ]] || out+=("$c")
        done
        if [[ ${#out[@]} -gt 0 ]]; then
            if [[ "$IGNORE_WHITELIST" == "1" ]]; then
                echo "${C_DIM}提示: DEVICE_SEQ_${n} 的卡 [$(IFS=,; echo "${out[*]}")] 超出白名单 [$CONF_WHITELIST]，因 --ignore-whitelist 放行${C_RESET}" >&2
            else
                echo "${C_RED}错误: DEVICE_SEQ_${n}=[$seq] 含超出本仓白名单 [$CONF_WHITELIST] 的卡 [$(IFS=,; echo "${out[*]}")]${C_RESET}" >&2
                echo "${C_DIM}固定序列不得越过本仓白名单；确需越界请加 --ignore-whitelist（或 TASKQUEUE_IGNORE_WHITELIST=1）${C_RESET}" >&2
                echo "${C_DIM}见 $DEVICE_CONF_PATH${C_RESET}" >&2
                exit 1
            fi
        fi
    fi

    # 命中且通过核对：转成显式卡号（精确锁）。清空 DEVICE_NUM 使其不再是 auto 请求，
    # 后续 apply_device_policy / validate_device_* 都会因非 auto 而自然跳过。
    echo "${C_DIM}提示: 命中每仓 DEVICE_SEQ_${n}，固定使用卡 [$seq]（精确锁，忽略 auto 选空闲；卡忙则排队等这几张）${C_RESET}" >&2
    DEVICE_REQUEST_ORIGIN="sequence"
    DEVICE_SEQUENCE_SOURCE="DEVICE_SEQ_${n}@$DEVICE_CONF_PATH"
    LOCK_DEVICE="$seq"
    DEVICE_NUM=""
}

# 把每仓白/黑名单折算进 DEVICE_POOL —— 仅在 --device auto 时生效；显式卡号不受影响
apply_device_policy() {
    is_auto_device_request || return 0

    if [[ "$IGNORE_WHITELIST" == "1" && -n "$CONF_ALLOCATION_POOLS" ]]; then
        echo "${C_RED}错误: 分池 DEVICE_WHITELIST 不支持 --ignore-whitelist；该选项会破坏同池分配约束${C_RESET}" >&2
        exit 1
    fi

    # 超限开关：忽略每仓白名单上限（黑名单仍生效）。
    # 把 CONF_WHITELIST 清空，后续候选基集自然回退到卡组/全局白名单，
    # 但下面的黑名单扣除逻辑不受影响。
    if [[ "$IGNORE_WHITELIST" == "1" && -n "$CONF_WHITELIST" ]]; then
        echo "${C_DIM}提示: 已开启白名单超限(--ignore-whitelist/TASKQUEUE_IGNORE_WHITELIST)，忽略每仓白名单 [${CONF_WHITELIST}]，回退到全局可用设备${CONF_BLACKLIST:+（黑名单 [${CONF_BLACKLIST}] 仍排除）}${C_RESET}" >&2
        CONF_WHITELIST=""
    fi

    [[ -z "$CONF_WHITELIST" && -z "$CONF_BLACKLIST" ]] && return 0

    local v
    for v in "$CONF_WHITELIST" "$CONF_BLACKLIST"; do
        if [[ -n "$v" && ! "$v" =~ ^[0-9]+(,[0-9]+)*$ ]]; then
            echo "${C_RED}错误: 配置文件 $DEVICE_CONF_PATH 中设备列表格式无效: '$v'${C_RESET}" >&2
            echo "${C_DIM}应为逗号分隔的非负整数，如 DEVICE_WHITELIST=0,1,2,3${C_RESET}" >&2
            exit 1
        fi
    done

    # 候选基集：白名单 > 现有环境卡组 > daemon 同口径的全局 auto 池。
    local base=""
    if [[ -n "$CONF_WHITELIST" ]]; then
        base="$CONF_WHITELIST"
    elif [[ -n "$DEVICE_POOL" ]]; then
        base="$DEVICE_POOL"
    else
        base="$GLOBAL_AUTO_POOL"
    fi

    # 扣除黑名单
    local -a base_arr result=()
    local c bl=",${CONF_BLACKLIST},"
    IFS=',' read -ra base_arr <<< "$base"
    for c in "${base_arr[@]}"; do
        [[ -z "$c" ]] && continue
        [[ -n "$CONF_BLACKLIST" && "$bl" == *",$c,"* ]] && continue
        result+=("$c")
    done

    if [[ ${#result[@]} -eq 0 ]]; then
        echo "${C_RED}错误: 配置文件 $DEVICE_CONF_PATH 的白/黑名单排除了所有卡，auto 无卡可分配${C_RESET}" >&2
        echo "${C_DIM}白名单=[${CONF_WHITELIST:-未设}] 黑名单=[${CONF_BLACKLIST:-未设}]${C_RESET}" >&2
        exit 1
    fi
    DEVICE_POOL="$(IFS=,; echo "${result[*]}")"
}

# 校验请求卡数：auto:N 时若"可分配候选卡数 < N"必然永远排队，提交侧当场拦截。
# 候选口径与 daemon find_free_devices 一致：全局白名单(或自动探测) ∩ 卡组 DEVICE_POOL。
validate_device_count() {
    is_auto_device_request || return 0
    local need="${DEVICE_NUM:-1}"
    is_positive_int "$need" || return 0

    # 全局候选与 daemon 完全一致。
    local -a global_arr=()
    IFS=',' read -ra global_arr <<< "$GLOBAL_AUTO_POOL"

    # 与卡组取交集（卡组为空则候选=全局）
    local -a cand=()
    if [[ -n "$DEVICE_POOL" ]]; then
        local -a pool_arr
        local c p
        IFS=',' read -ra pool_arr <<< "$DEVICE_POOL"
        for c in "${global_arr[@]}"; do
            for p in "${pool_arr[@]}"; do
                [[ "$c" == "$p" ]] && { cand+=("$c"); break; }
            done
        done
    else
        cand=("${global_arr[@]}")
    fi

    local avail="${#cand[@]}"
    if [[ "$avail" -lt "$need" ]]; then
        local joined
        joined=$(IFS=,; echo "${cand[*]}")
        echo "${C_RED}错误: 请求 ${need} 张卡，但可分配范围内只有 ${avail} 张 [${joined}]，任务无法满足${C_RESET}" >&2
        if [[ -n "$DEVICE_CONF_PATH" && ( -n "$CONF_WHITELIST" || -n "$CONF_BLACKLIST" ) ]]; then
            echo "${C_DIM}白名单=[${CONF_WHITELIST:-未设}] 黑名单=[${CONF_BLACKLIST:-未设}]（见 $DEVICE_CONF_PATH）${C_RESET}" >&2
        fi
        echo "${C_DIM}请减小 --device-num，或扩大白名单/全局可用设备(task-submit --devices)${C_RESET}" >&2
        exit 1
    fi
}

# A grouped whitelist is a scheduling boundary independent of HCCS topology.
# Reject impossible auto requests and explicit/sequence requests spanning pools.
validate_allocation_pools() {
    [[ -n "$CONF_ALLOCATION_POOLS" ]] || return 0
    [[ "$DEVICE_STATUS_MODE" == 1 ]] && return 0
    local request need candidates group id count max=0 matched=0 physical key index=0
    local -a groups members requested
    local -A joint_counts=()
    request="$(build_device_request)"
    need="$(device_request_count "$request")"
    (( need > 0 )) || return 0
    if [[ "$IGNORE_WHITELIST" == "1" ]]; then
        echo "${C_RED}错误: 分池 DEVICE_WHITELIST 不支持 --ignore-whitelist${C_RESET}" >&2
        exit 1
    fi
    IFS=';' read -ra groups <<< "$CONF_ALLOCATION_POOLS"
    if is_auto_device_request; then
        candidates="$(device_list_intersection "$GLOBAL_AUTO_POOL" "${DEVICE_POOL:-$GLOBAL_AUTO_POOL}")"
        for group in "${groups[@]}"; do
            count=0
            IFS=',' read -ra members <<< "$group"
            for id in "${members[@]}"; do
                if [[ ",$candidates," == *",$id,"* ]]; then
                    count=$((count + 1))
                    if [[ "$CONF_GROUP_AFFINITY" == 1 && "$IGNORE_GROUP_AFFINITY" != 1 && -n "$DEVICE_GROUPS" ]]; then
                        physical="$(device_group_of "$id")"
                        key="${index}_${physical}"
                        joint_counts["$key"]=$(( ${joint_counts[$key]:-0} + 1 ))
                    fi
                fi
            done
            (( count > max )) && max=$count
            index=$((index + 1))
        done
        if (( ${#joint_counts[@]} > 0 )); then
            max=0
            for key in "${!joint_counts[@]}"; do
                (( joint_counts[$key] > max )) && max=${joint_counts[$key]}
            done
        fi
        if (( max < need )); then
            echo "${C_RED}错误: 请求 ${need} 张卡，但分池白名单中最大的有效池只有 ${max} 张，任务无法满足${C_RESET}" >&2
            echo "${C_DIM}分池: $CONF_ALLOCATION_POOLS（见 $DEVICE_CONF_PATH）${C_RESET}" >&2
            exit 1
        fi
        return 0
    fi
    IFS=',' read -ra requested <<< "$request"
    for group in "${groups[@]}"; do
        matched=0
        for id in "${requested[@]}"; do
            [[ ",$group," == *",$id,"* ]] && matched=$((matched + 1))
        done
        (( matched == need )) && return 0
    done
    echo "${C_RED}错误: --device/DEVICE_SEQ 请求 [$request] 不在同一个 DEVICE_WHITELIST 分池内${C_RESET}" >&2
    echo "${C_DIM}分池: $CONF_ALLOCATION_POOLS（见 $DEVICE_CONF_PATH）${C_RESET}" >&2
    exit 1
}

# 同组校验：本仓 DEVICE_GROUP_AFFINITY=1 时，多卡任务的卡必须落在同一个 HCCS
# plane 卡组内。auto 只要求"存在"一个容得下的组（选哪组交给 daemon，避免提交时
# 就钉死一组、另一组空着也排队）；显式卡号与 DEVICE_SEQ 命中的固定序列则必须整体同组。
# 满足不了就在提交侧报错：跨 plane 通信不会失败返回，而是挂起并把卡楔死。
validate_device_group_affinity() {
    GROUP_AFFINITY_EFFECTIVE=0
    [[ "$CONF_GROUP_AFFINITY" == "1" ]] || return 0

    if [[ -n "$DEVICE_GROUPS" ]] && ! device_groups_valid "$DEVICE_GROUPS"; then
        echo "${C_RED}错误: $CONF_FILE 中 DEVICE_GROUPS 格式无效: '$DEVICE_GROUPS'${C_RESET}" >&2
        echo "${C_DIM}应为分号分隔的卡组、组内逗号分隔、同一张卡不得出现在两个组，如 DEVICE_GROUPS=\"0,1;2,3\"${C_RESET}" >&2
        exit 1
    fi

    # 本次请求要几张卡。单卡（及不占卡）无所谓同不同组，全程不受本约束影响。
    local need=0
    if is_auto_device_request; then
        need="${DEVICE_NUM:-1}"
        is_positive_int "$need" || need=1
    elif [[ -n "$LOCK_DEVICE" && "$LOCK_DEVICE" != "none" &&
            "$LOCK_DEVICE" =~ ^[0-9]+(,[0-9]+)*$ ]]; then
        need="$(device_request_count "$LOCK_DEVICE")"
    fi

    if [[ "$IGNORE_GROUP_AFFINITY" == "1" ]]; then
        (( need > 1 )) &&
            echo "${C_YELLOW}警告: --ignore-group-affinity 已关闭同组约束；跨 HCCS plane 的多卡通信会挂起并楔死卡${C_RESET}" >&2
        return 0
    fi

    # 本机没声明拓扑时对多卡 fail-closed。空值表示"拓扑未知"，不等于"所有卡同
    # plane"——后者要管理员显式写成一个大组。猜"全连接"猜错的代价是卡被楔死到
    # 只能等平台带外 reset，报错的代价只是一次带修复指令的提交失败；本仓既然
    # 声明了 DEVICE_GROUP_AFFINITY=1，就是在说它的负载担不起前者。
    if [[ -z "$DEVICE_GROUPS" ]]; then
        (( need > 1 )) || return 0
        echo "${C_RED}错误: 本仓要求同组借卡，但本机未声明卡组拓扑，无法保证 ${need} 张卡落在同一个 HCCS plane${C_RESET}" >&2
        echo "${C_DIM}请在 $CONF_FILE 配置 DEVICE_GROUPS：单 plane 机器写成一个大组（如 \"0,1,2,3\"），${C_RESET}" >&2
        echo "${C_DIM}多 plane 机器按 plane 分组（如 \"0,1;2,3\"）；空值表示拓扑未知，不等于所有卡同 plane${C_RESET}" >&2
        echo "${C_DIM}本仓的要求来自 $DEVICE_CONF_PATH 的 DEVICE_GROUP_AFFINITY=1${C_RESET}" >&2
        echo "${C_DIM}确认本机可跨 plane 时用 --ignore-group-affinity（或 TASKQUEUE_IGNORE_GROUP_AFFINITY=1）临时放行${C_RESET}" >&2
        exit 1
    fi
    GROUP_AFFINITY_EFFECTIVE=1
    (( need > 1 )) || return 0

    local candidates largest
    if is_auto_device_request; then
        candidates="$(device_list_intersection "$GLOBAL_AUTO_POOL" "${DEVICE_POOL:-$GLOBAL_AUTO_POOL}")"
        largest="$(device_group_max_size "$candidates")"
        if (( largest < need )); then
            echo "${C_RED}错误: 请求 ${need} 张同组卡，但候选范围内最大的卡组只有 ${largest} 张，任务无法满足${C_RESET}" >&2
            echo "${C_DIM}本机卡组: $(format_group_breakdown "$GLOBAL_AUTO_POOL")（DEVICE_GROUPS，见 $CONF_FILE）${C_RESET}" >&2
            echo "${C_DIM}本仓候选: $(format_group_breakdown "$candidates")${C_RESET}" >&2
            echo "${C_DIM}$DEVICE_CONF_PATH 设了 DEVICE_GROUP_AFFINITY=1：跨 plane 通信会挂起并楔死卡，故不跨组分配${C_RESET}" >&2
            echo "${C_DIM}请减小 --device-num，或确需跨组时加 --ignore-group-affinity（风险自负）${C_RESET}" >&2
            exit 1
        fi
        return 0
    fi

    if ! device_list_same_group "$LOCK_DEVICE"; then
        local id
        if [[ -n "$DEVICE_SEQUENCE_SOURCE" ]]; then
            echo "${C_RED}错误: 固定序列 [$LOCK_DEVICE] 跨越了 HCCS plane 卡组，多卡通信会挂起并楔死卡${C_RESET}" >&2
            echo "${C_DIM}来源: $DEVICE_SEQUENCE_SOURCE${C_RESET}" >&2
        else
            echo "${C_RED}错误: --device $LOCK_DEVICE 跨越了 HCCS plane 卡组，多卡通信会挂起并楔死卡${C_RESET}" >&2
        fi
        for id in ${LOCK_DEVICE//,/ }; do
            echo "${C_DIM}  卡 $id 属于卡组 [$(device_group_members "$id")]${C_RESET}" >&2
        done
        echo "${C_DIM}本机卡组: $(format_group_breakdown "$GLOBAL_AUTO_POOL")（DEVICE_GROUPS，见 $CONF_FILE）${C_RESET}" >&2
        echo "${C_DIM}请改用同组卡号，或用 --device auto --device-num ${need} 让调度器在组内选${C_RESET}" >&2
        echo "${C_DIM}确需跨组（如 torch_npu 纯 HCCL collective 加 RoCE）请加 --ignore-group-affinity${C_RESET}" >&2
        exit 1
    fi
}

normalize_device_request
if [[ "$STAGE_REQUEST" == true ]]; then
    if [[ "$NO_DEVICE_REQUEST" == true || -z "$STAGE_PREPARE" || -z "$STAGE_MEMORY" || -z "$LOCK_DEVICE" ||
          "$LOCK_DEVICE" == none || -z "${1:-}" || "$1" == --* || $# != 1 ||
          "$STAGE_PREPARE$1$PWD" == *$'\n'* ]]; then
        echo "两阶段提交需要 --prepare、--memory、设备请求和一条单行设备命令" >&2
        exit 1
    fi
    for seconds in "$MEMORY_TIMEOUT" "$PREPARE_TIMEOUT" "$TIMEOUT" "$MAX_TIME"; do
        [[ "$seconds" =~ ^(0|[1-9][0-9]{0,8})$ ]] || { echo "超时必须为非负整数秒" >&2; exit 1; }
    done
    [[ "${MEMORY_BUDGET:-0}" != 0 ]] || { echo "此主机未启用 MEMORY_BUDGET" >&2; exit 1; }
    stage_cli size "$STAGE_MEMORY" --budget "$MEMORY_BUDGET" || exit 1
fi
DEVICE_REQUEST_RAW="$(build_device_request)"
if is_auto_device_request; then
    DEVICE_REQUEST_ORIGIN="auto"
elif [[ -n "$LOCK_DEVICE" && "$LOCK_DEVICE" != "none" ]]; then
    DEVICE_REQUEST_ORIGIN="explicit"
fi
[[ "${1:-}" == "--devices" ]] && DEVICE_STATUS_MODE=1
if [[ "${1:-}" == "--devices" ]]; then
    load_global_auto_pool 1
else
    load_global_auto_pool 0
fi
load_device_conf
apply_device_sequence
apply_device_policy
validate_device_pool
validate_device_count
validate_allocation_pools
validate_device_group_affinity

# --interactive 必须搭配 --run（需要实时终端）
if [[ "$INTERACTIVE" == "true" && "$RUN_MODE" != "true" ]]; then
    echo "${C_RED}错误: --interactive 必须搭配 --run 使用${C_RESET}" >&2
    echo "${C_DIM}示例: task-submit -i --run \"python train.py\"${C_RESET}" >&2
    exit 1
fi
if [[ "$INTERACTIVE" == "true" ]] && ! [[ -t 0 ]]; then
    echo "${C_RED}错误: --interactive 需要终端 stdin（当前 stdin 不是终端）${C_RESET}" >&2
    exit 1
fi

# 校验 task-id 格式，防止路径穿越
validate_task_id() {
    local id="$1"
    if [[ ! "$id" =~ ^${QUEUE_TASK_ID_PATTERN}$ ]]; then
        echo "${C_RED}错误: 无效的 task-id 格式${C_RESET}" >&2
        exit 1
    fi
}

# 危险命令过滤（提交时即拦截）
BLOCKED_COMMANDS=(
    "^rm -rf /"
    "mkfs"
    "dd if=.* of=/dev/"
    "> /dev/sd"
    "passwd"
    "userdel"
    "groupdel"
    "visudo"
    "shutdown"
    "reboot"
    "init [0-6]"
)

check_command() {
    local cmd="$1"
    for pattern in "${BLOCKED_COMMANDS[@]}"; do
        if [[ "$cmd" =~ $pattern ]]; then
            return 1
        fi
    done
    return 0
}

canonical_ptoas_dir() {
    local candidate="$1" base_real candidate_real
    base_real="$(readlink -e -- "$PTOAS_BASE" 2>/dev/null)" || return 1
    candidate_real="$(readlink -e -- "$candidate" 2>/dev/null)" || return 1
    case "$candidate_real" in
        "$base_real"/*) ;;
        *) return 1 ;;
    esac
    [[ -x "$candidate_real/ptoas" || -x "$candidate_real/bin/ptoas" ]] || return 1
    printf '%s\n' "$candidate_real"
}

list_ptoas_versions() {
    [[ -d "$PTOAS_BASE" ]] || return 0
    local d version
    for d in "$PTOAS_BASE"/*/; do
        version="${d%/}"
        version="${version##*/}"
        [[ "$version" =~ ^[0-9]+([.][0-9]+)*$ ]] || continue
        canonical_ptoas_dir "$d" >/dev/null || continue
        echo "$version"
    done | sort -V
}

resolve_ptoas() {
    [[ -z "$PTOAS_VERSION" ]] && return 0
    if [[ -n "${PTOAS_ROOT:-}" ]]; then
        echo "${C_YELLOW}提示: 已设置 PTOAS_ROOT=$PTOAS_ROOT，忽略 --ptoas $PTOAS_VERSION${C_RESET}" >&2
        return 0
    fi
    if [[ ! "$PTOAS_VERSION" =~ ^[0-9]+([.][0-9]+)*$ ]]; then
        echo "${C_RED}错误: PTOAS 版本必须是数字版本号（例如 0.54）${C_RESET}" >&2
        exit 1
    fi

    local requested_dir="$PTOAS_BASE/$PTOAS_VERSION"
    local ptoas_dir
    if ! ptoas_dir="$(canonical_ptoas_dir "$requested_dir")"; then
        echo "${C_RED}错误: 未找到可用的 PTOAS 版本 '$PTOAS_VERSION'（需要 $requested_dir/ptoas 或 bin/ptoas）${C_RESET}" >&2
        local available
        available="$(list_ptoas_versions | paste -sd, -)"
        echo "${C_DIM}可用版本: ${available:-（无）}${C_RESET}" >&2
        exit 1
    fi

    EXTRA_ENVS+=("PTOAS_ROOT=$ptoas_dir")
    # 旧版在版本根目录提供包装脚本，由它注入对应 lib/；新版把入口放在
    # bin/。根目录优先、bin/ 兜底可同时兼容两种安装布局。
    EXTRA_ENVS+=("PATH=$ptoas_dir:$ptoas_dir/bin:$PATH")
}

# Use the host interpreter even inside a project virtualenv or a reduced PATH.
# Keep the same policy and interpreter for submission and --list.
run_submit_limits() {
    local action=$1 python
    shift
    python=$(client_python submit_limits.py) || return 1
    "$python" -I -B "$SCRIPT_DIR/submit_limits.py" "$action" "$SUBMIT_LIMITS_FILE" "$@"
}

# Capture the waiting client, not submit_task's command-substitution subshell.
# Publish this identity with the task so even a kill before wait_task installs
# its signal handlers leaves enough information for daemon-side cancellation.
init_ci_client() {
    CI_CLIENT_PID=""
    CI_CLIENT_START_TICKS=""
    CI_CLIENT_BOOT_ID=""
    [[ "${GITHUB_ACTIONS:-}" == true && "$RUN_MODE" == true ]] || return 0
    local proc_stat
    local -a proc_fields
    CI_CLIENT_PID=$BASHPID
    if ! { IFS= read -r proc_stat < "/proc/$CI_CLIENT_PID/stat" &&
           IFS= read -r CI_CLIENT_BOOT_ID < /proc/sys/kernel/random/boot_id; } 2>/dev/null; then
        echo "错误: 无法读取 CI 客户端身份，未提交任务" >&2
        return 1
    fi
    read -ra proc_fields <<< "${proc_stat##*) }"
    CI_CLIENT_START_TICKS=${proc_fields[19]}
    [[ "$CI_CLIENT_START_TICKS" =~ ^[0-9]+$ && -n "$CI_CLIENT_BOOT_ID" ]]
}

# Keep the native error on stderr. No extra probes or processes on success.
queue_write_error() {
    printf '%s错误: %s（%s）%s\n' "$C_RED" "$1" "$2" "$C_RESET" >&2
    if [[ ! -r "$CONF_FILE" && -n "${TASKQUEUE_CONF:-}" ]]; then
        install_error "无法读取队列配置 $CONF_FILE，请核对 TASKQUEUE_CONF"
    elif [[ -z "${TASKQUEUE_CONF:-}" && -f "$SCRIPT_DIR/.pto-task-release" && ! -r "$SCRIPT_DIR/../config/taskqueue.conf" ]]; then
        install_error "无法读取队列配置 $SCRIPT_DIR/../config/taskqueue.conf"
    elif [[ -r "$SCRIPT_DIR/queue_errors.py" ]] && command -p -v python3 >/dev/null; then
        command -p python3 -I -B -S "$SCRIPT_DIR/queue_errors.py" "$2"
    else
        install_error "诊断组件不可用，请检查系统 python3 和 $SCRIPT_DIR/queue_errors.py"
    fi
    return 1
}

# Only an actual lock conflict merits a wait notice. Continue waiting with the
# original shared lock semantics, without polling or a background process.
wait_update_lock() {
    local busy=42
    flock -s -w 1 -E "$busy" 8 && return 0
    if [[ $? == "$busy" ]]; then
        echo "正在等待更新协调锁，任务尚未提交，请勿重复提交。释放后将自动继续。" >&2
        echo "若长时间无响应，请管理员检查 $UPDATE_LOCK 的持有进程及 $LOGS_DIR/auto-update.log。" >&2
        flock -s 8 && return 0
    fi
    echo "错误: 无法获取更新协调锁，任务未提交（$UPDATE_LOCK）。请管理员检查 flock 和文件系统锁支持。" >&2
    return 1
}

# First request wins: retries must not refresh the SIGKILL grace deadline.
request_task_cancel() {
    local task_id="$1" reason="$2" marker="$KILL_DIR/$1" detail
    if [[ -n "$reason" ]]; then
        detail=$(printf 'CANCEL_REASON=%s\n' "$reason" | dd of="$marker" conv=excl status=none 2>&1) && return 0
    else
        detail=$(dd of="$marker" count=0 conv=excl status=none </dev/null 2>&1) && return 0
    fi
    [[ -f "$marker" ]] && return 0
    printf '%s\n' "$detail" >&2
    queue_write_error "无法发送终止请求: $task_id，任务可能仍在执行" "$marker"
}

# Called only inside submit_task's subshell, before the task is visible.
submit_write_failed() {
    queue_write_error "$1，任务未提交" "$2"
    exit 1
}

# 提交任务
submit_task() {
    local cmd="$1"

    # Submissions share this lock; the updater takes it exclusively from its
    # final idle check through installation.
    exec 8>"$UPDATE_LOCK" || {
        queue_write_error "无法打开更新协调锁，任务未提交" "$UPDATE_LOCK"
        exit 1
    }
    wait_update_lock || exit 1
    check_maintenance >&2

    # 危险命令在提交侧拦截
    if ! check_command "$cmd" || ! check_command "$STAGE_PREPARE"; then
        echo "${C_RED}错误: 命令被拒绝（包含危险操作）${C_RESET}" >&2
        exit 1
    fi

    local device_request
    device_request="$(build_device_request)"
    if [[ -n "$FREQ_MHZ" ]]; then
        if [[ -z "$device_request" || "$device_request" == none ]]; then
            echo "错误: --freq 需要申请 NPU 设备" >&2
            exit 1
        fi
        command -p python3 -I -B -S "$SCRIPT_DIR/aic_frequency.py" check "$FREQ_POLICY" "$FREQ_MHZ" || exit 1
    fi

    # auto 模式下检测命令中是否已包含 npu-lock → 报错
    if is_auto_device_request || [[ -z "$LOCK_DEVICE" ]]; then
        if [[ "$cmd" =~ (^|[;&|[:space:]])npu-lock[[:space:]] ]]; then
            echo "${C_RED}错误: 请勿在命令中手动使用 npu-lock，改用 --device N 或 --device auto${C_RESET}" >&2
            exit 1
        fi
    fi

    # 占卡命令里出现编译/安装步骤时提示，不阻止提交
    local build_hint='(^|[;&|[:space:]])(cmake|make|ninja|gcc|g\+\+|pip[[:space:]]+install|cargo[[:space:]]+build|npm[[:space:]]+(install|ci)|go[[:space:]]+build)[[:space:]]'
    if [[ -n "$device_request" && "$device_request" != "none" && "$cmd" =~ $build_hint ]]; then
        echo "${C_YELLOW}提示: 命令里检测到编译/安装步骤。编译、依赖安装、生成输入应在占卡外先完成，占卡任务只跑上板用例。详见 task-submit --skill${C_RESET}" >&2
    fi

    local task_id
    task_id=$(queue_reserve_id "$STATE_DIR" "$LOGS_DIR") || exit 1
    local queue_id="$task_id"
    [[ "$STAGE_REQUEST" == true ]] && queue_id="stage_$task_id"
    local task_file="$PENDING_DIR/$queue_id"
    local task_file_tmp="$PENDING_DIR/.${task_id}.task.tmp"
    local env_snapshot="$PENDING_DIR/.${task_id}.env.tmp"
    # The EXIT trap runs after function locals unwind in the submit subshell.
    # Add the private snapshot only after we have successfully created it.
    unpublished=("$task_file_tmp")
    trap 'rm -f -- "${unpublished[@]}"' EXIT
    cat > "$task_file_tmp" <<EOF
SUBMIT_USER=$(whoami)
SUBMIT_TIME=$(date -Iseconds)
WORK_DIR=$(pwd)
COMMAND=$cmd
DEVICE=$device_request
FREQ_MHZ=$FREQ_MHZ
DEVICE_AUTO=$(is_auto_device_request && echo 1 || echo 0)
DEVICE_POOL=$DEVICE_POOL
DEVICE_ALLOCATION_POOLS=$CONF_ALLOCATION_POOLS
DEVICE_REQUEST_RAW=$DEVICE_REQUEST_RAW
DEVICE_REQUEST_ORIGIN=$DEVICE_REQUEST_ORIGIN
DEVICE_SEQUENCE_SOURCE=$DEVICE_SEQUENCE_SOURCE
DEVICE_POLICY_CONF=$DEVICE_CONF_PATH
DEVICE_POLICY_WHITELIST=$CONF_WHITELIST_RAW
DEVICE_POLICY_BLACKLIST=$CONF_BLACKLIST_RAW
DEVICE_POLICY_IGNORE_WHITELIST=$IGNORE_WHITELIST
DEVICE_POLICY_ENV_POOL=$ENV_DEVICE_POOL
DEVICE_GLOBAL_POOL=$GLOBAL_AUTO_POOL
DEVICE_GLOBAL_POOL_SOURCE=$GLOBAL_AUTO_POOL_SOURCE
DEVICE_GROUP_AFFINITY=$GROUP_AFFINITY_EFFECTIVE
MAX_TIME=$MAX_TIME
INTERACTIVE=$([[ "$INTERACTIVE" == "true" ]] && echo 1 || echo 0)
EOF
    if [[ $? -ne 0 ]]; then
        submit_write_failed "无法写入任务文件" "$task_file_tmp"
    fi
    if [[ "$STAGE_REQUEST" == true ]]; then
        local submitted boot
        read -r submitted _ < /proc/uptime
        read -r boot < /proc/sys/kernel/random/boot_id
        printf 'PREPARE=%s\nMEMORY=%s\nMEMORY_TIMEOUT=%s\nPREPARE_TIMEOUT=%s\nQUEUE_TIMEOUT=%s\nSTAGE_SUBMITTED=%s\nSTAGE_BOOT=%s\n' \
            "$STAGE_PREPARE" "$STAGE_MEMORY" "$MEMORY_TIMEOUT" "$PREPARE_TIMEOUT" "$TIMEOUT" "$submitted" "$boot" >> "$task_file_tmp" ||
            submit_write_failed "无法写入分阶段任务信息" "$task_file_tmp"
    fi
    if [[ -n "$CI_CLIENT_PID" ]]; then
        printf 'CI_CLIENT_BOUND=1\nCI_CLIENT_PID=%s\nCI_CLIENT_START_TICKS=%s\nCI_CLIENT_BOOT_ID=%s\n' \
            "$CI_CLIENT_PID" "$CI_CLIENT_START_TICKS" "$CI_CLIENT_BOOT_ID" >> "$task_file_tmp" ||
            submit_write_failed "无法写入 CI 客户端信息" "$task_file_tmp"
    fi
    # 任务元数据需要被所有队列用户读取（例如 task-submit --list），不能继承
    # 提交用户可能设置的严格 umask。
    chmod 644 "$task_file_tmp" || submit_write_failed "无法设置任务文件权限" "$task_file_tmp"

    # 自动快照用户完整环境（黑名单过滤危险/无意义变量）
    # 环境快照可能含敏感信息，始终以 600 创建，不能依赖提交用户的 umask。
    (
        set -o pipefail
        umask 077
        set -o noclobber
        # Only clean up a snapshot this submission actually created.
        exec > "$env_snapshot" || exit 1
        env -0 | while IFS= read -r -d '' line; do
            local key="${line%%=*}"
            case "$key" in
                BASH_*|BASHOPTS|SHELLOPTS|SHELL|SHLVL|_|OLDPWD|PWD) continue ;;
                SSH_*|DISPLAY|TERM|TERMINAL|XDG_*|DBUS_*|WINDOWID|COLORTERM) continue ;;
                LD_PRELOAD|TASKQUEUE_INSIDE) continue ;;
                ASCEND_RT_VISIBLE_DEVICES) continue ;;  # 由 auto 分配管理，不透传用户侧设置
            esac
            printf '%s\0' "$line" || exit 1
        done || { rm -f -- "$env_snapshot"; exit 1; }
    ) || submit_write_failed "无法保存环境快照" "$env_snapshot"
    unpublished+=("$env_snapshot")

    # 来源1: TASKQUEUE_ENV_VARS_FILE（每行一个变量名）。不默认读取用户
    # home 下的文件，避免运行依赖于某个账户的 HOME 布局。
    local env_vars_file="${TASKQUEUE_ENV_VARS_FILE:-}"
    if [[ -f "$env_vars_file" ]]; then
        while IFS= read -r varname; do
            [[ -z "$varname" || "$varname" == \#* ]] && continue
            varname="${varname%%[[:space:]]*}"
            if [[ -n "${!varname+x}" ]]; then
                printf '%s=%s\0' "$varname" "${!varname}" >> "$env_snapshot" ||
                    submit_write_failed "无法追加环境快照" "$env_snapshot"
            fi
        done < "$env_vars_file"
    fi

    # 来源2: --env 参数（支持 VAR 和 VAR=VAL）
    for entry in "${EXTRA_ENVS[@]}"; do
        if [[ "$entry" == *=* ]]; then
            printf '%s\0' "$entry" >> "$env_snapshot" ||
                submit_write_failed "无法追加环境快照" "$env_snapshot"
        else
            if [[ -n "${!entry+x}" ]]; then
                printf '%s=%s\0' "$entry" "${!entry}" >> "$env_snapshot" ||
                    submit_write_failed "无法追加环境快照" "$env_snapshot"
            else
                echo "${C_YELLOW}警告: 环境变量 $entry 未定义，已跳过${C_RESET}" >&2
            fi
        fi
    done

    # 来源3: --env-file 文件（支持 KEY=VAL / export KEY=VAL / # 注释）
    for envfile in "${ENV_FILES[@]}"; do
        if [[ ! -f "$envfile" ]]; then
            echo "${C_YELLOW}警告: 环境变量文件 $envfile 不存在，已跳过${C_RESET}" >&2
            continue
        fi
        while IFS= read -r line; do
            [[ -z "$line" || "$line" == \#* ]] && continue
            line="${line#export }"
            if [[ "$line" == *=* ]]; then
                local key="${line%%=*}"
                local val="${line#*=}"
                val="${val#\"}" ; val="${val%\"}"
                val="${val#\'}" ; val="${val%\'}"
                printf '%s=%s\0' "$key" "$val" >> "$env_snapshot" ||
                    submit_write_failed "无法追加环境快照" "$env_snapshot"
            fi
        done < "$envfile"
    done

    # 先发布私有环境快照，最后原子发布任务文件，daemon 只会看到完整任务，
    # 不会在环境快照尚未写完时提前接管。
    if [[ -e "$SUBMIT_LIMITS_FILE" || -L "$SUBMIT_LIMITS_FILE" ]]; then
        run_submit_limits submit "$STATE_DIR" "$task_id" "$queue_id" || exit "$?"
    elif ! mv "$env_snapshot" "$PENDING_DIR/${queue_id}.env"; then
        submit_write_failed "无法发布环境快照" "$PENDING_DIR/${queue_id}.env"
    elif ! mv "$task_file_tmp" "$task_file"; then
        rm -f -- "$PENDING_DIR/${queue_id}.env"
        submit_write_failed "无法发布任务文件" "$task_file"
    fi

    trap - EXIT
    echo "$task_id"
}

# Resolve live paths first. The ID date also handles jobs spanning midnight.
result_path() {
    local id=$1
    local day=${id:0:4}
    [[ "$id" == task_* ]] && day=${id:5:8}
    [[ -f "$DONE_DIR/$id" || -f "$STATE_DIR/archive/$day/$id" ]]
}

# Open the file before streaming anything. A rename can invalidate a path
# selected by an earlier existence check, but an open descriptor stays valid.
open_history() {
    local id=$1 primary=$2 suffix=$3 path
    local day=${id:0:4}
    [[ "$id" == task_* ]] && day=${id:5:8}
    for path in "$primary/$id$suffix" "$STATE_DIR/archive/$day/$id$suffix"; do
        [[ -f "$path" && ! -L "$path" ]] || continue
        if { exec {history_fd}<"$path"; } 2>/dev/null; then return 0; fi
        # A concurrent archive move can remove the first path. Try the
        # archive before reporting an absent file.
        if [[ -f "$path" && ! -r "$path" ]]; then
            echo "错误: 无法读取 $path，请检查当前账号和文件权限。" >&2
            return 2
        fi
    done
    return 1
}

result_code() {
    local history_fd field value
    open_history "$1" "$DONE_DIR" "" || {
        if [[ $? != 2 ]]; then
            echo "错误: 无法读取任务 $1 的结果，请检查 $DONE_DIR 和归档目录。" >&2
        fi
        return 1
    }
    while IFS='=' read -r field value; do
        if [[ "$field" == EXIT_CODE ]]; then
            [[ "$value" =~ ^[0-9]+$ ]] || break
            exec {history_fd}<&-
            printf '%s' "$value"
            return 0
        fi
    done <&"$history_fd"
    exec {history_fd}<&-
    echo "错误: 任务 $1 的结果缺少有效的 EXIT_CODE。请管理员检查 $LOGS_DIR/taskqueue.log。" >&2
    return 1
}

print_log() {
    local history_fd rc
    open_history "$1" "$LOGS_DIR" .log || return $?
    cat <&"$history_fd"
    rc=$?
    exec {history_fd}<&-
    [[ $rc -eq 0 ]] || return 2
}

# 查看任务状态
get_status() {
    local task_id="$1"
    validate_task_id "$task_id"
    if result_path "$task_id"; then
        local exit_code
        exit_code=$(result_code "$task_id") || exit 1
        if [[ "$exit_code" == "0" ]]; then
            echo "${C_GREEN}completed (exit=0)${C_RESET}"
        else
            echo "${C_RED}completed (exit=${exit_code})${C_RESET}"
        fi
    elif [[ -f "$RUNNING_DIR/$task_id" ]]; then
        echo "${C_YELLOW}running${C_RESET}"
    elif [[ -f "$PENDING_DIR/$task_id" ]]; then
        echo "${C_CYAN}pending${C_RESET}"
    else
        echo "${C_DIM}not_found${C_RESET}"
    fi
}

# 查看日志
show_log() {
    local task_id="$1"
    validate_task_id "$task_id"
    print_log "$task_id" || {
        [[ $? == 2 ]] && exit 1
        if [[ ! -x "$LOGS_DIR" ]]; then
            echo "错误: 无法访问日志目录 $LOGS_DIR。请核对 LOGS_DIR 和目录权限。" >&2
        elif [[ -f "$PENDING_DIR/$task_id" ]]; then
            echo "任务仍在排队，尚未生成日志: $task_id" >&2
        else
            echo "日志不存在: $LOGS_DIR/$task_id.log。请用 task-submit --status $task_id 确认任务状态，历史日志可能已清理。" >&2
        fi
        exit 1
    }
}

# Return 2 if this task is no longer pending, 1 for a removal error.
remove_pending_task() (
    local task_id=$1
    [[ -f "$PENDING_DIR/$task_id" ]] || return 2
    { exec 9<"$PENDING_DIR/$task_id"; } 2>/dev/null || {
        [[ -f "$PENDING_DIR/$task_id" ]] || return 2
        echo "错误: 无法读取排队任务（$PENDING_DIR/$task_id）。请检查文件读取权限。" >&2
        return 1
    }
    flock -x 9 || {
        echo "错误: 无法锁定排队任务（$PENDING_DIR/$task_id）。请管理员检查文件锁支持。" >&2
        return 1
    }
    [[ -f "$PENDING_DIR/$task_id" ]] || return 2
    rm -f "$PENDING_DIR/$task_id" || {
        queue_write_error "无法取消排队任务: $task_id" "$PENDING_DIR/$task_id"
        return 1
    }
    # Older daemons do not take this lock. Preserve their claimed snapshot.
    [[ ! -f "$RUNNING_DIR/$task_id" && ! -f "$DONE_DIR/$task_id" ]] || return 2
    rm -f "$PENDING_DIR/${task_id}.env" ||
        queue_write_error "已移除排队任务，但无法清理环境快照" "$PENDING_DIR/${task_id}.env"
)

# 等待任务完成，输出日志
wait_task() {
    local task_id="$1"
    validate_task_id "$task_id"
    local elapsed_ms=0
    local timeout_ms=$((TIMEOUT * 1000))
    local log_file="$LOGS_DIR/${task_id}.log"
    local tail_pid=""
    local wait_client_pid=$BASHPID

    local fifo_path="$FIFO_DIR/$task_id"
    local stdin_fwd_pid=""
    local _sig_exit=130   # 由 trap 覆写：INT→130，TERM/HUP→143

    # Ctrl+C: 终止远端任务
    _wait_cleanup() {
        # Persist before stopping log/stdin helpers: a second signal may kill
        # the client while those helpers are being reaped.
        if ! result_path "$task_id"; then
            request_task_cancel "$task_id" signal || exit "$_sig_exit"
        fi
        [[ -n "$stdin_fwd_pid" ]] && kill "$stdin_fwd_pid" 2>/dev/null && wait "$stdin_fwd_pid" 2>/dev/null
        [[ -n "$tail_pid" ]] && kill "$tail_pid" 2>/dev/null && wait "$tail_pid" 2>/dev/null
        if remove_pending_task "$task_id"; then
            echo ""
            echo "${C_GREEN}已取消排队中的任务: $task_id${C_RESET}" >&2
        elif [[ -f "$RUNNING_DIR/$task_id" ]]; then
            echo ""
            echo "${C_YELLOW}已发送终止请求: $task_id，等待确认...${C_RESET}" >&2
            local w=0
            while [[ $w -lt 5 ]]; do
                if result_path "$task_id"; then
                    echo "${C_GREEN}任务已终止${C_RESET}" >&2
                    exit "$_sig_exit"
                fi
                sleep 1
                w=$((w + 1))
            done
            echo "${C_DIM}任务可能仍在终止中，稍后用 --status 查看${C_RESET}" >&2
        fi
        exit "$_sig_exit"
    }
    # 必须同时捕获 TERM/HUP，不能只捕 INT：CI 取消或重跑 job 时，runner 对整个进程组
    # 发的是 SIGTERM 而非 SIGINT。只捕 INT 的话，客户端被直接打死，_wait_cleanup 不执行，
    # pending 里的任务就成了无主僵尸，日后突然被调度、独占整机的卡跑一个没人要的结果。
    # （2026-07-14：CI 重试 4 次，队列里堆了多个 auto:8 的僵尸任务。）
    trap '_sig_exit=130; _wait_cleanup' INT
    trap '_sig_exit=143; _wait_cleanup' TERM HUP

    # 排队超时：客户端就此退出，任务必须一并了结，否则会变成无主僵尸继续排队 ——
    # 它可能在几十分钟后突然被调度，独占整机的卡去跑一个早已无人认领的结果。
    # （2026-07-14：两个 auto:8 的 CI 任务超时后又排了 47 分钟，随后自行启动并抢走全部 8 张卡。）
    # daemon 可能在检查截止时间与删除 pending 文件之间完成认领；这种情况下
    # 继续等待执行结果，不把运行中的任务误报为排队超时。
    _wait_queue_timeout() {
        remove_pending_task "$task_id" || {
            local rc=$?
            if [[ -f "$RUNNING_DIR/$task_id" ]] || result_path "$task_id"; then return 0; fi
            if [[ -f "$PENDING_DIR/$task_id" ]]; then
                echo "${C_RED}错误: 排队超时，但无法取消任务: $task_id${C_RESET}" >&2
            elif [[ $rc == 2 ]]; then
                echo "排队超时，任务已离开队列，请用 task-submit --status $task_id 核实状态。" >&2
            fi
            trap - INT TERM HUP
            exit 1
        }
        echo "${C_RED}错误: 排队等待超时 (${TIMEOUT}s)${C_RESET}" >&2
        echo "${C_YELLOW}已取消仍在排队的任务: $task_id（超时前未分配到设备）${C_RESET}" >&2
        if [[ -f "$SCRIPT_DIR/.pto-task-activation-retry" ]]; then
            echo "检测到更新后服务重启待重试。请管理员检查 pto-task.service 和 $LOGS_DIR/auto-update.log。" >&2
        elif [[ -f "$MAINT_FILE" ]]; then
            echo "队列处于维护模式，可用 task-submit --maintenance status 查看原因。" >&2
        elif [[ ! -s "$STATE_DIR/task-daemon.pid" ]]; then
            echo "未找到调度进程记录。请管理员检查 pto-task.service 和 $LOGS_DIR/taskqueue.log。" >&2
        else
            echo "可用 task-submit --list 查看队列，或用 --timeout 调整排队时限。" >&2
        fi
        trap - INT TERM HUP
        exit 1
    }

    # 快速检查：任务是否已经完成
    if result_path "$task_id"; then
        local exit_code
        exit_code=$(result_code "$task_id") || exit 1
        print_log "$task_id" || :
        echo "=== 任务已完成 (exit=$exit_code) ==="
        trap - INT TERM HUP
        exit "${exit_code:-1}"
    fi

    local submit_user
    submit_user=$(stat -c %U -- "$PENDING_DIR/$task_id" 2>/dev/null) || submit_user=""
    echo "${C_DIM}等待任务执行: $task_id${submit_user:+ [user=$submit_user]} (Ctrl+C 终止任务)${C_RESET}" >&2
    while [[ ! -f "$log_file" ]] && ! result_path "$task_id"; do
        if [[ ! -f "$PENDING_DIR/$task_id" && ! -f "$RUNNING_DIR/$task_id" ]] &&
              ! result_path "$task_id"; then
            echo "${C_RED}错误: 任务不存在或已取消: $task_id${C_RESET}" >&2
            trap - INT TERM HUP
            exit 1
        fi
        if [[ -f "$PENDING_DIR/$task_id" && "$TIMEOUT" -ne 0 &&
              "$elapsed_ms" -ge "$timeout_ms" ]]; then
            _wait_queue_timeout
        fi
        sleep 0.2
        if [[ -f "$PENDING_DIR/$task_id" ]]; then
            elapsed_ms=$((elapsed_ms + 200))
        fi
    done

    # 实时跟踪日志。必须 -n +1：tail 默认只从最后 10 行开始跟随，而 tail 挂上来之前
    # 任务往往已经输出了几十行（8 卡任务光 npu-lock 就有 16 行），开头会被静默吞掉 ——
    # 表现为“显示获取的卡和实际获取的对不上”，实际锁全拿到了，只是前几行没显示。
    # SIGKILL skips our traps. GNU tail must also watch the client lifetime so
    # daemon-side workload cleanup does not leave an orphaned log follower.
    tail --pid="$wait_client_pid" -n +1 -f "$log_file" 2>/dev/null &
    tail_pid=$!

    # 等待任务完成
    if [[ "$INTERACTIVE" == "true" ]]; then
        # 交互模式：前台转发 stdin，用 read -t 超时轮询任务状态
        # 等待 FIFO 出现
        while [[ ! -p "$fifo_path" ]] && ! result_path "$task_id"; do
            sleep 0.2
        done
        if [[ -p "$fifo_path" ]] && [[ -t 0 ]]; then
            # 前台：每秒超时检查任务是否完成，有输入则立刻转发
            while true; do
                result_path "$task_id" && break
                if read -t 1 -r line; then
                    printf '%s\n' "$line" > "$fifo_path" || {
                        queue_write_error "交互输入转发失败，任务可能仍在执行" "$fifo_path"
                        break
                    }
                fi
            done
        fi
    else
        while ! result_path "$task_id"; do
            sleep 0.2
        done
    fi

    # 等一小段让 tail 输出完毕
    sleep 0.2
    kill "$tail_pid" 2>/dev/null
    wait "$tail_pid" 2>/dev/null
    tail_pid=""

    if result_path "$task_id"; then
        local exit_code
        exit_code=$(result_code "$task_id") || exit 1
        if [[ "$exit_code" == "0" ]]; then
            echo "=== ${C_GREEN}任务完成 (exit=0)${C_RESET} ==="
        elif [[ "$exit_code" == "143" ]]; then
            echo "=== ${C_YELLOW}任务已终止 (killed)${C_RESET} ==="
        else
            echo "=== ${C_RED}任务失败 (exit=$exit_code)${C_RESET} ==="
        fi
        trap - INT TERM HUP
        exit "${exit_code:-1}"
    else
        echo "${C_RED}错误: 等待任务结果中断: $task_id${C_RESET}" >&2
        exit 1
    fi
}

# 取消任务
cancel_task() {
    local task_id="$1"
    validate_task_id "$task_id"
    if remove_pending_task "$task_id"; then
        echo "${C_GREEN}已取消: $task_id${C_RESET}"
    elif [[ $? != 2 ]]; then
        return 1
    elif [[ -f "$RUNNING_DIR/$task_id" ]]; then
        echo "${C_YELLOW}任务正在执行中，使用 --kill 终止${C_RESET}" >&2
        exit 1
    elif result_path "$task_id"; then
        echo "${C_DIM}任务已完成，无需取消${C_RESET}" >&2
    else
        echo "${C_RED}任务不存在: $task_id${C_RESET}" >&2
        exit 1
    fi
}

# 按命令子串查找任务，只输出 task-id，一行一个（供脚本/CI 使用）
#
# 存在的理由：--list 是给人看的，过长的命令会被截短（见 list_tasks），
# 拿它当机器接口解析必然出错 —— CI 的 kill-orphaned-tasks 就 grep 了完整的
# workspace 路径，而该路径的尾段恰好在截断点之后，导致 guard 长期静默失效。
# 这里匹配的是任务文件里的完整 COMMAND，不截断。
find_tasks() {
    local pattern="$1"
    if [[ -z "$pattern" ]]; then
        echo "${C_RED}错误: --find 需要一个匹配子串${C_RESET}" >&2
        echo "${C_DIM}示例: task-submit --find \"\$GITHUB_WORKSPACE/dist-checkout\"${C_RESET}" >&2
        exit 1
    fi
    local d f cmd tid
    if [[ -d "$STAGE_DIR" ]] || compgen -G "$PENDING_DIR/stage_*" >/dev/null; then
        stage_cli find -- "$pattern"
    fi
    for d in "$PENDING_DIR" "$RUNNING_DIR"; do
        for f in "$d"/{task_*,$QUEUE_SHORT_GLOB}; do
            [[ -f "$f" ]] || continue
            [[ "$f" == *.env ]] && continue
            cmd=$(grep -m1 "^COMMAND=" "$f" 2>/dev/null | cut -d= -f2-)
            [[ "$cmd" == *"$pattern"* ]] || continue
            tid=$(basename "$f")
            [[ -f "$STAGE_DIR/children/$tid" ]] && continue
            echo "$tid"
        done
    done
}

# 终止任务
kill_task() {
    local task_id="$1"
    validate_task_id "$task_id"

    local pending="$PENDING_DIR/$task_id" marker="$KILL_DIR/$task_id"
    # Owners can still cancel immediately, even while the daemon is offline.
    if [[ -O "$pending" ]]; then
        if remove_pending_task "$task_id"; then
            echo "${C_GREEN}已取消 (pending): $task_id${C_RESET}"
            return 0
        elif [[ $? != 2 ]]; then
            return 1
        fi
    fi

    if [[ ! -f "$pending" && ! -f "$RUNNING_DIR/$task_id" ]] && ! result_path "$task_id"; then
        echo "${C_RED}任务不存在: $task_id${C_RESET}" >&2
        return 1
    fi
    if result_path "$task_id"; then
        echo "${C_DIM}任务已完成，无需终止${C_RESET}" >&2
        return 0
    fi

    # A concurrent caller may already own the marker in this sticky directory.
    # O_EXCL creates an empty marker without following or refreshing an existing one.
    [[ -f "$marker" ]] || request_task_cancel "$task_id" "" || return 1
    echo "${C_YELLOW}已发送终止请求: $task_id，等待确认...${C_RESET}"
    local w=0
    while [[ $w -lt 5 ]]; do
        if result_path "$task_id"; then
            echo "${C_GREEN}任务已终止${C_RESET}"
            return 0
        fi
        if [[ ! -e "$marker" ]]; then
            if [[ -f "$pending" ]]; then
                echo "${C_RED}终止请求未生效，任务仍在排队: $task_id${C_RESET}" >&2
                return 1
            elif [[ ! -f "$RUNNING_DIR/$task_id" ]] && ! result_path "$task_id"; then
                echo "${C_GREEN}已取消 (pending): $task_id${C_RESET}"
                return 0
            fi
        fi
        sleep 1
        w=$((w + 1))
    done
    echo "${C_DIM}尚未确认终止，请用 task-submit --status $task_id 查看。若状态一直未变，请管理员检查 pto-task.service 和 $LOGS_DIR/taskqueue.log。${C_RESET}"
}

# Only finalized records and their output are eligible. Pending tasks have
# their own timeout/cancellation protocol and must never be aged out here.
clean_tasks() {
    local flags=()
    case "${USAGE_MONITOR_ENABLED:-true}" in
        false|FALSE|no|NO|off|OFF|0) flags+=(--no-accounting) ;;
    esac
    stage_cli clean "$CLEAN_DAYS" "${flags[@]}" || return 1
    # Telemetry outlives the short-lived done/ records, but is bounded to 35 days.
    if [[ "$(id -u)" -eq 0 && -d "$STATE_DIR/usage/tasks" ]]; then
        find "$STATE_DIR/usage/tasks" -maxdepth 1 -type f \( -name 'task_*.json' -o -name "$QUEUE_SHORT_GLOB.json" \) -mmin +50400 -delete
    fi
}

# ====== 维护模式 ======

# 检查是否处于维护模式（给提交流程用）
check_maintenance() {
    if [[ -f "$MAINT_FILE" ]]; then
        local reason
        reason=$(head -1 "$MAINT_FILE" 2>/dev/null)
        local since
        since=$(stat -c '%y' "$MAINT_FILE" 2>/dev/null | cut -d. -f1)
        echo ""
        echo "${C_RED}系统维护中，暂停任务提交${C_RESET}"
        [[ -n "$reason" ]] && echo "${C_DIM}原因: $reason${C_RESET}"
        [[ -n "$since" ]]  && echo "${C_DIM}开始: $since${C_RESET}"
        echo "${C_DIM}任务未提交。可用 task-submit --maintenance status 确认维护结束后再提交。${C_RESET}"
        echo ""
        exit 1
    fi
}

# 可用设备白名单管理（写入 $BASE_DIR/available_devices）
# 用法:
#   task-submit --devices                  显示当前白名单
#   task-submit --devices status           同上
#   task-submit --devices list             同上（兼容别名）
#   task-submit --devices "2,3,4,5"        设置白名单
#   task-submit --devices reset            清除运行时覆盖（回退静态配置或自动探测）
#
# 写入/清除后通过 SIGHUP 通知 daemon 重新加载到内存，
# 运行时零开销（daemon 不会每次分配设备都读文件）。
notify_daemon_reload() (
    # The installer owns this lock exclusively across exec and initialization.
    # Acquire it before reading the PID and sending HUP, whose disposition
    # resets across exec. Legacy installations have no dispatch lock.
    local lock="$RUNNING_DIR/.dispatch-lock.env" notify_fd
    if [[ -e "$lock" ]]; then
        exec {notify_fd}<"$lock" && flock -s "$notify_fd" || return 1
        if [[ -e "$RUNNING_DIR/.activation-lock.env" ]]; then
            local startup_fd
            exec {startup_fd}<"$RUNNING_DIR/.activation-lock.env" && flock -s "$startup_fd" || return 1
        fi
    fi
    local pid_file="$STATE_DIR/task-daemon.pid"
    if [[ -f "$pid_file" ]]; then
        local pid
        pid=$(cat "$pid_file" 2>/dev/null)
        if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
            kill -HUP "$pid" 2>/dev/null && return 0
        fi
    fi
    return 1
)

devices_cmd() {
    local devices_file="$STATE_DIR/available_devices"
    local action="${1:-status}"

    case "$action" in
        ""|status|list)
            if [[ -f "$devices_file" ]]; then
                local cur
                cur=$(tr -d '[:space:]' < "$devices_file" 2>/dev/null)
                if [[ -n "$cur" ]]; then
                    echo "${C_GREEN}当前可用设备白名单: ${cur}${C_RESET}"
                elif [[ -n "$CONFIG_AUTO_POOL" ]]; then
                    echo "${C_GREEN}当前可用设备白名单: ${CONFIG_AUTO_POOL}${C_RESET} ${C_DIM}(运行时文件为空，回退静态配置 $CONF_FILE)${C_RESET}"
                else
                    echo "${C_DIM}白名单文件存在但为空，按自动探测处理${C_RESET}"
                fi
            elif [[ -n "$CONFIG_AUTO_POOL" ]]; then
                echo "${C_GREEN}当前可用设备白名单: ${CONFIG_AUTO_POOL}${C_RESET} ${C_DIM}(静态配置 $CONF_FILE)${C_RESET}"
            else
                echo "${C_DIM}未设置白名单（自动探测 /dev/davinci*）${C_RESET}"
            fi
            show_device_policy_sources
            ;;
        reset|clear|none)
            if [[ ! -f "$devices_file" ]]; then
                echo "${C_DIM}运行时白名单未设置，无需清除；当前使用 $GLOBAL_AUTO_POOL_SOURCE${C_RESET}"
                return 0
            fi
            if ! rm -f "$devices_file"; then
                queue_write_error "无法清除运行时设备白名单" "$devices_file"
                exit 1
            fi
            if notify_daemon_reload; then
                echo "${C_GREEN}运行时白名单已清除，已通知 daemon 回退到 ${CONFIG_AUTO_POOL:+静态配置 }${CONFIG_AUTO_POOL:-自动探测}${C_RESET}"
            else
                echo "${C_GREEN}运行时白名单已清除，将回退到 ${CONFIG_AUTO_POOL:+静态配置 }${CONFIG_AUTO_POOL:-自动探测}${C_RESET}"
                echo "${C_YELLOW}警告: 未能通知 daemon（可能未运行），重启 daemon 后生效${C_RESET}"
            fi
            ;;
        *)
            # 校验格式：逗号分隔的非负整数
            local cleaned
            cleaned=$(echo "$action" | tr -d '[:space:]')
            if [[ ! "$cleaned" =~ ^[0-9]+(,[0-9]+)*$ ]]; then
                echo "${C_RED}错误: 设备列表格式无效: $action${C_RESET}" >&2
                echo "${C_DIM}示例: task-submit --devices \"2,3,4,5\"${C_RESET}" >&2
                exit 1
            fi
            if ! echo "$cleaned" > "$devices_file"; then
                queue_write_error "无法写入运行时设备白名单" "$devices_file"
                exit 1
            fi
            # The file has already changed. Preserve the reload notification
            # even if its mode could not be updated.
            local mode_rc=0
            if ! chmod 644 "$devices_file"; then
                queue_write_error "设备白名单已写入，但无法设置读取权限" "$devices_file"
                mode_rc=1
            fi
            if notify_daemon_reload; then
                echo "${C_GREEN}可用设备白名单已更新: ${cleaned}（已通知调度服务重新加载）${C_RESET}"
            else
                echo "${C_GREEN}可用设备白名单已更新: ${cleaned}${C_RESET}"
                echo "${C_YELLOW}警告: 未能通知 daemon（可能未运行），重启 daemon 后生效${C_RESET}"
            fi
            return "$mode_rc"
            ;;
    esac
}

# 维护模式管理
maintenance_cmd() {
    local action="${1:-}"
    shift 2>/dev/null || true
    local reason="$*"

    case "$action" in
        on)
            if [[ -f "$MAINT_FILE" ]]; then
                echo "${C_YELLOW}维护模式已处于开启状态${C_RESET}"
                local cur_reason
                cur_reason=$(head -1 "$MAINT_FILE" 2>/dev/null)
                [[ -n "$cur_reason" ]] && echo "${C_DIM}原因: $cur_reason${C_RESET}"
                return 0
            fi
            if ! echo "${reason:-系统维护}" > "$MAINT_FILE"; then
                queue_write_error "无法创建维护标记文件" "$MAINT_FILE"
                exit 1
            fi
            if ! chmod 644 "$MAINT_FILE"; then
                queue_write_error "维护标记已创建，但无法设置读取权限" "$MAINT_FILE"
                exit 1
            fi
            echo "${C_GREEN}维护模式已开启${C_RESET}"
            [[ -n "$reason" ]] && echo "${C_DIM}原因: $reason${C_RESET}"
            echo ""
            echo "${C_DIM}已提交的 pending 任务将暂停调度，running 任务继续执行${C_RESET}"
            echo "${C_DIM}完成维护后执行: task-submit --maintenance off${C_RESET}"
            ;;
        off)
            if [[ ! -f "$MAINT_FILE" ]]; then
                echo "${C_DIM}维护模式未开启${C_RESET}"
                return 0
            fi
            if ! rm -f "$MAINT_FILE"; then
                queue_write_error "无法删除维护标记文件" "$MAINT_FILE"
                exit 1
            fi
            echo "${C_GREEN}维护模式已关闭，任务调度恢复${C_RESET}"
            ;;
        ""|status)
            if [[ -f "$MAINT_FILE" ]]; then
                local cur_reason
                cur_reason=$(head -1 "$MAINT_FILE" 2>/dev/null)
                local since
                since=$(stat -c '%y' "$MAINT_FILE" 2>/dev/null | cut -d. -f1)
                echo "${C_YELLOW}维护模式: 开启${C_RESET}"
                [[ -n "$cur_reason" ]] && echo "${C_DIM}原因: $cur_reason${C_RESET}"
                [[ -n "$since" ]]  && echo "${C_DIM}开始: $since${C_RESET}"
            else
                echo "${C_GREEN}维护模式: 关闭${C_RESET}"
            fi
            ;;
        *)
            echo "${C_RED}用法: task-submit --maintenance [on [原因] | off | status]${C_RESET}" >&2
            exit 1
            ;;
    esac
}

# Read each public task record once for --list. The pending owner always
# comes from stat, never from fields supplied by the submitting client.
read_list_record() {
    local file=$1 line
    local -n result=$2
    result=()
    while IFS= read -r line || [[ -n "$line" ]]; do
        case "$line" in
            SUBMIT_USER=*|COMMAND=*|DEVICE=*|START_TIME=*|FINISH_TIME=*|EXIT_CODE=*)
                result["${line%%=*}"]=${line#*=} ;;
        esac
    done 2>/dev/null < "$file"
}

# 格式化时间差
format_age() {
    local -n formatted=$1
    local file="$2" mtime="${3:-}" now
    formatted=""
    printf -v now '%(%s)T' -1
    [[ -n "$mtime" ]] || mtime=$(stat -c %Y "$file" 2>/dev/null) || return
    local diff=$((now - mtime))
    if [[ $diff -lt 60 ]]; then
        formatted="${diff}s"
    elif [[ $diff -lt 3600 ]]; then
        formatted="$((diff / 60))m"
    elif [[ $diff -lt 86400 ]]; then
        formatted="$((diff / 3600))h"
    else
        formatted="$((diff / 86400))d"
    fi
}

# 从 COMMAND 中去掉 npu-lock 包装，还原用户原始命令
strip_npu_lock() {
    local -n command_text=$1
    [[ "$command_text" == npu-lock\ * ]] || return 0
    # 去掉 npu-lock N -c "..." 包装
    if [[ "$command_text" =~ ^npu-lock\ [0-9,]+\ -c\ \"(.*)\"$ ]]; then
        command_text=${BASH_REMATCH[1]}
    # 去掉 npu-lock N -- bash -c "..." 包装（旧格式）
    elif [[ "$command_text" =~ ^npu-lock\ [0-9,]+\ --\ bash\ -c\ \"(.*)\"$ ]]; then
        command_text=${BASH_REMATCH[1]}
    # 去掉 npu-lock N -- ... 包装（旧格式，无 bash -c）
    elif [[ "$command_text" =~ ^npu-lock\ [0-9,]+\ --\ (.+)$ ]]; then
        command_text=${BASH_REMATCH[1]}
    fi
}

# 设备占用总览：锁文件由 npu-lock 以 666 权限维护，普通用户无需读取
# 他人的私有任务元数据，也能准确看到队列当前锁定的卡及其提交用户。
show_device_occupancy() {
    local total d p u lf
    total=$(ls -1 /dev/davinci[0-9]* 2>/dev/null | wc -l)
    [[ "$total" =~ ^[0-9]+$ ]] || total=0

    local -A held by_user
    local occupied=0
    for ((d = 0; d < total; d++)); do
        lf="$STATE_DIR/locks/npu_device_${d}.lock"
        [[ -f "$lf" ]] || continue
        p=$(grep -oP 'pid=\K[0-9]+' "$lf" 2>/dev/null)
        # /proc is traversable to all users; unlike kill -0 it does not report
        # EPERM for a live task owned by another submitter.
        [[ -n "$p" && -d "/proc/$p" ]] || continue
        u=$(grep -oP 'user=\K[^ ]+' "$lf" 2>/dev/null)
        held[$d]="${u:-?}"
        occupied=$((occupied + 1))
    done

    echo "${C_BOLD}=== 设备占用 (${occupied}/${total}) ===${C_RESET}"
    if [[ $occupied -eq 0 ]]; then
        echo "  ${C_GREEN}全部空闲${C_RESET}"
    else
        for d in "${!held[@]}"; do
            by_user[${held[$d]}]+="$d "
        done
        local user cards free=""
        for user in "${!by_user[@]}"; do
            cards=$(printf '%s\n' ${by_user[$user]} | sort -n | paste -sd, -)
            echo "  ${C_RED}占用${C_RESET} [$cards] → $user"
        done
        for ((d = 0; d < total; d++)); do
            [[ -z "${held[$d]:-}" ]] && free+="$d,"
        done
        echo "  ${C_GREEN}空闲${C_RESET} [${free%,}]"
    fi
    echo ""
}

# --- 优先队列 ---------------------------------------------------------------

format_remaining() {
    local seconds="$1"
    if (( seconds >= 86400 )); then
        printf '%d 天' $((seconds / 86400))
    elif (( seconds >= 3600 )); then
        printf '%d 小时' $((seconds / 3600))
    else
        printf '%d 分钟' $(((seconds + 59) / 60))
    fi
}

emergency_list() {
    local now user
    local -a users
    printf -v now '%(%s)T' -1
    priority_load_emergency "$now" || return 1
    if (( ! ${#EMERGENCY_UNTIL[@]} )); then
        if [[ "${1:-}" != active ]]; then echo "紧急队列: 无有效授权"; fi
        return 0
    fi
    echo "紧急队列（最高优先级）"
    mapfile -t users < <(printf '%s\n' "${!EMERGENCY_UNTIL[@]}" | sort)
    for user in "${users[@]}"; do
        printf '  %-20s 到期 %s\n' "$user" "$(date -d "@${EMERGENCY_UNTIL[$user]}" '+%Y-%m-%d %H:%M:%S')"
    done
}

emergency_cmd() {
    local action=${1:-list}
    shift || true
    if ! declare -F priority_load_emergency >/dev/null; then
        echo "错误: 紧急队列组件未安装完整，请核对 task-submit 版本" >&2
        return 1
    fi
    case "$action" in
        list)
            (( $# == 0 )) || { echo "错误: --emergency list 不接受额外参数" >&2; return 1; }
            emergency_list ;;
        grant|revoke)
            if (( EUID != 0 )); then
                echo "错误: 只有 root 可以调整紧急队列授权" >&2
                return 1
            fi
            command -p python3 -I -B "$SCRIPT_DIR/priority_boost.py" "emergency-$action" \
                "${PRIORITY_FILE%.conf}-emergency.conf" "$STATE_DIR" "${PRIORITY_AGING_SECONDS:-1800}" "$@" ;;
        *) echo "错误: --emergency 只支持 list / grant / revoke" >&2; return 1 ;;
    esac
}

show_priority_banner() {
    local user expiry remaining now out=""
    local -a users
    declare -F priority_load_grants >/dev/null || return 0
    if declare -F priority_load_emergency >/dev/null; then emergency_list active; fi
    priority_load_grants
    (( ${#PRIORITY_GRANT_UNTIL[@]} )) || return 0
    printf -v now '%(%s)T' -1
    mapfile -t users < <(printf '%s\n' "${!PRIORITY_GRANT_UNTIL[@]}" | sort)
    for user in "${users[@]}"; do
        expiry="${PRIORITY_GRANT_UNTIL[$user]}"
        remaining=$((expiry - now))
        out+="${out:+, }${user}($(format_remaining "$remaining"))"
    done
    echo "${C_DIM}优先队列: ${out}${C_RESET}"
    echo ""
}

priority_list() {
    local user expiry remaining now
    local -a users
    if ! declare -F priority_load_grants >/dev/null; then
        echo "${C_RED}错误: 优先队列组件未安装完整，请重新运行 setup.sh${C_RESET}" >&2
        return 1
    fi
    if declare -F priority_load_emergency >/dev/null; then emergency_list active; fi
    if [[ -s "${PRIORITY_FILE%.conf}-boost.conf" && "${PRIORITY_AGING_SECONDS:-1800}" != 0 ]]; then
        priority_boost_cmd list || echo "应急置顶信息暂不可用" >&2
    fi
    priority_load_grants
    if (( ${#PRIORITY_GRANT_UNTIL[@]} == 0 )); then
        echo "优先队列: 无有效授权"
        return 0
    fi
    printf -v now '%(%s)T' -1
    mapfile -t users < <(printf '%s\n' "${!PRIORITY_GRANT_UNTIL[@]}" | sort)
    echo "优先队列（到期后需重新授权）:"
    for user in "${users[@]}"; do
        expiry="${PRIORITY_GRANT_UNTIL[$user]}"
        remaining=$((expiry - now))
        printf '  %-20s 剩余 %-8s 到期 %s\n' "$user" \
            "$(format_remaining "$remaining")" "$(date -d "@$expiry" '+%Y-%m-%d %H:%M')"
    done
}

priority_grant() {
    local user="" days="$PRIORITY_GRANT_MAX_DAYS" now expiry existing
    while (( $# )); do
        case "$1" in
            --days)
                [[ $# -ge 2 ]] || {
                    echo "${C_RED}错误: --days 需要天数${C_RESET}" >&2
                    return 1
                }
                days="$2"
                shift 2
                ;;
            -*) echo "${C_RED}错误: 未知选项 '$1'${C_RESET}" >&2; return 1 ;;
            *)
                [[ -z "$user" ]] || {
                    echo "${C_RED}错误: 一次只能授权一个用户${C_RESET}" >&2
                    return 1
                }
                user="$1"
                shift
                ;;
        esac
    done

    if [[ "$(id -u)" -ne 0 ]]; then
        echo "${C_RED}错误: 只有 root 可以授权优先队列${C_RESET}" >&2
        echo "${C_DIM}用法: sudo task-submit --priority grant <user> [--days N]${C_RESET}" >&2
        return 1
    fi
    [[ -n "$user" ]] || {
        echo "${C_RED}错误: 需要用户名${C_RESET}" >&2
        return 1
    }
    if [[ ! "$days" =~ ^[1-9][0-9]*$ ]] || (( days > PRIORITY_GRANT_MAX_DAYS )); then
        echo "${C_RED}错误: 授权天数必须在 1 到 $PRIORITY_GRANT_MAX_DAYS 之间${C_RESET}" >&2
        return 1
    fi
    getent passwd "$user" >/dev/null 2>&1 || {
        echo "${C_RED}错误: 用户 '$user' 不存在${C_RESET}" >&2
        return 1
    }
    existing=$(priority_expiry_of "$user" || true)
    if [[ -n "$existing" ]]; then
        echo "${C_RED}错误: $user 已有授权，到期时间 $(date -d "@$existing" '+%Y-%m-%d %H:%M')${C_RESET}" >&2
        echo "${C_DIM}授权到期后才能重新设定；如需立即调整，先执行 --priority revoke $user${C_RESET}" >&2
        return 1
    fi
    printf -v now '%(%s)T' -1
    expiry=$((now + days * 86400))
    priority_write_grant "$user" "$expiry" "$now" || {
        echo "${C_RED}错误: 写入优先队列授权失败: $PRIORITY_FILE${C_RESET}" >&2
        return 1
    }
    echo "已授权 $user 优先排队 $days 天，到期 $(date -d "@$expiry" '+%Y-%m-%d %H:%M')"
    echo "${C_DIM}授权即时生效；到期后需要重新设定${C_RESET}"
}

priority_revoke() {
    local user="${1:-}"
    if [[ "$(id -u)" -ne 0 ]]; then
        echo "${C_RED}错误: 只有 root 可以撤销优先队列授权${C_RESET}" >&2
        return 1
    fi
    [[ -n "$user" ]] || {
        echo "${C_RED}错误: 需要用户名${C_RESET}" >&2
        return 1
    }
    if priority_remove_grant "$user"; then
        echo "已撤销 $user 的优先排队授权"
    else
        echo "$user 当前没有授权" >&2
        return 1
    fi
}

priority_boost_cmd() {
    if [[ "$1" != list && $EUID -ne 0 ]]; then
        echo "错误: 只有 root 可以置顶或撤销置顶" >&2
        return 1
    fi
    command -p python3 -I -B "$SCRIPT_DIR/priority_boost.py" "$1" \
        "${PRIORITY_FILE%.conf}-boost.conf" "$STATE_DIR" "${PRIORITY_AGING_SECONDS:-1800}" "${@:2}"
}

priority_cmd() {
    local action="${1:-list}"
    shift || true
    if ! declare -F priority_load_grants >/dev/null; then
        echo "${C_RED}错误: 优先队列组件未安装完整，请重新运行 setup.sh${C_RESET}" >&2
        return 1
    fi
    case "$action" in
        list) priority_list ;;
        boost|unboost) priority_boost_cmd "$action" "$@" ;;
        grant) priority_grant "$@" ;;
        revoke) priority_revoke "$@" ;;
        *)
            echo "${C_RED}错误: --priority 只支持 list / boost / unboost / grant / revoke${C_RESET}" >&2
            return 1
            ;;
    esac
}

format_runtime_cap() {
    local seconds=$1
    if (( 10#$seconds == 0 )); then
        printf '不限时'
    elif (( 10#$seconds % 60 == 0 )); then
        printf '%d 分钟' "$((10#$seconds / 60))"
    else
        printf '%d 秒' "$((10#$seconds))"
    fi
}

# The padded columns contain only ASCII and full-width Chinese text.
# Keep free-form user lists in the final column, without truncation.
config_row() {
    local LC_ALL=C.UTF-8 field cells padding width=22
    printf '  %s │ ' "${1:-        }"
    shift
    while (( $# > 1 )); do
        field=$1
        cells=${field//[! -~]/xx}
        padding=$((width - ${#cells}))
        (( padding >= 2 )) || padding=2
        printf '%s%*s' "$field" "$padding" ''
        width=24
        shift
    done
    printf '%s\n' "$1"
}

show_runtime_limits() {
    local seconds="${MAX_TIME_HARD_CAP:-0}" entry exceptions=""
    if [[ "$seconds" =~ ^[0-9]+$ ]]; then
        config_row 运行时长 "默认上限：$(format_runtime_cap "$seconds")"
    else
        config_row 运行时长 '默认上限配置异常'
    fi
    if [[ -n "${MAX_TIME_HARD_CAP_BY_USER:-}" ]]; then
        if source "$SCRIPT_DIR/schedulers/_runtime_caps.sh" && parse_user_runtime_caps "$MAX_TIME_HARD_CAP_BY_USER"; then
            for entry in "${USER_RUNTIME_CAPS[@]}"; do
                exceptions+="${exceptions:+、}${entry%%=*}（$(format_runtime_cap "${entry#*=}")）"
            done
            config_row "" "例外用户：$exceptions"
        else
            config_row "" '例外用户配置异常'
        fi
    fi
}

show_submission_limits() {
    local policy exceptions
    local -a fields
    if [[ ! -e "$SUBMIT_LIMITS_FILE" && ! -L "$SUBMIT_LIMITS_FILE" ]]; then
        config_row 提交限制 关闭
    elif policy=$(run_submit_limits show); then
        IFS=$'\t' read -ra fields <<< "$policy"
        config_row 提交限制 "${fields[@]}"
        if [[ "$policy" == *$'\n'* ]]; then
            exceptions=${policy#*$'\n'}
            config_row "" "例外用户：$exceptions"
        fi
    else
        config_row 提交限制 配置异常
    fi
}

show_queue_config() {
    local slots="${MAX_STAGING_CONCURRENT:-2}" cap="${MAX_CONCURRENT_8_CARD_TASKS:-0}"
    local total used remaining available
    [[ "$slots" == 0 ]] && slots=不限 || slots+=" 个"
    [[ "$cap" == 0 ]] && cap=不限
    echo "${C_BOLD}=== 配置 ===${C_RESET}"
    config_row 任务并发 "最大并发：${MAX_CONCURRENT:-1}" "8 卡并发：$cap"
    show_runtime_limits
    show_submission_limits
    if [[ -e "$FREQ_POLICY" || -L "$FREQ_POLICY" ]]; then
        local frequencies
        frequencies=$(command -p python3 -I -B -S "$SCRIPT_DIR/aic_frequency.py" show "$FREQ_POLICY" 2>/dev/null) || frequencies=配置异常
        config_row "A5 降频 " "$frequencies"
    fi
    if [[ "${MEMORY_BUDGET:-0}" == 0 ]]; then
        config_row 父子任务 关闭
    else
        IFS=$'\t' read -r total used remaining available <<< "$1"
        if [[ -n "$available" ]]; then
            config_row 父子任务 开启 "准备并发：$slots" "内存预算：$total"
            config_row "" "已预约：$used" "剩余额度：$remaining" "系统可用：$available"
        else
            config_row 父子任务 "$total"
        fi
    fi
    case "${AUTO_CLEAN_ENABLED:-true}" in
        1|true|TRUE|yes|YES|on|ON) config_row 日志清理 开启 "保留时间：${TASK_RETENTION_DAYS-7} 天" ;;
        *) config_row 日志清理 关闭 ;;
    esac
    echo
}

# 列出任务（增强版）
list_tasks() {
    local has_any=false dir
    local -A task_fields=()
    for dir in "$PENDING_DIR" "$RUNNING_DIR" "$DONE_DIR"; do
        if [[ ! -d "$dir" || ! -r "$dir" || ! -x "$dir" ]]; then
            echo "警告: 无法读取 $dir，任务列表可能不完整。请核对 STATE_DIR 和目录权限。" >&2
        fi
    done

    local -a stage_rows=()
    mapfile -t stage_rows < <(stage_cli list --budget="${MEMORY_BUDGET:-0}")
    show_queue_config "${stage_rows[0]:-内存预算：读取失败}"
    show_device_occupancy

    # 维护模式横幅
    if [[ -f "$MAINT_FILE" ]]; then
        local reason
        reason=$(head -1 "$MAINT_FILE" 2>/dev/null)
        echo "${C_RED}${C_BOLD}*** 维护模式 — 任务提交与调度已暂停 ***${C_RESET}"
        [[ -n "$reason" ]] && echo "${C_DIM}    原因: $reason${C_RESET}"
        echo ""
    fi

    show_priority_banner
    local -A child_phases=()
    if (( ${#stage_rows[@]} > 1 )); then
        local row
        for row in "${stage_rows[@]:1}"; do
            if [[ "$row" =~ ^@${QUEUE_TASK_ID_PATTERN}[[:space:]](STARTING|RUNNING)$ ]]; then
                child_phases["${BASH_REMATCH[1]}"]=${BASH_REMATCH[2]}
                continue
            fi
            if [[ "$has_any" == false ]]; then
                echo "=== Memory ==="
                has_any=true
            fi
            printf '%s\n' "$row"
        done
    fi

    # Pending
    local pending_files=() priority_count=0 index f priority_tag
    local PRIORITY_AGING_SECONDS="${PRIORITY_AGING_SECONDS:-1800}"
    echo "${C_BOLD}=== Pending ===${C_RESET}"
    if declare -F scheduler_order_pending_tasks >/dev/null && scheduler_order_pending_tasks :; then
        pending_files=("${SCHEDULER_ORDERED_TASKS[@]}")
        priority_count=$SCHEDULER_PRIORITY_COUNT
    else
        pending_files=("$PENDING_DIR"/{task_*,$QUEUE_SHORT_GLOB})
        echo "  优先队列顺序暂不可用"
    fi
    if (( ${#pending_files[@]} )); then
        for index in "${!pending_files[@]}"; do
            f=${pending_files[index]}
            [[ -f "$f" && "$f" != *.env ]] || continue
            priority_tag=""
            if (( index < SCHEDULER_EMERGENCY_COUNT )); then
                priority_tag="[紧急 #$((index + 1))] "
            elif (( index < priority_count )); then
                priority_tag="[优先 #$((index + 1 - SCHEDULER_EMERGENCY_COUNT))] "
                if (( index < SCHEDULER_EMERGENCY_COUNT + SCHEDULER_BOOST_COUNT )); then
                    priority_tag+="[应急置顶] "
                fi
            fi
            local tid submit_user cmd dev age metadata
            tid=${f##*/}
            metadata=$(stat -c '%Y %U' -- "$f" 2>/dev/null) || continue
            submit_user=${metadata#* }
            read_list_record "$f" task_fields || [[ -f "$f" ]] || continue
            has_any=true
            cmd=${task_fields[COMMAND]:-}
            strip_npu_lock cmd
            dev=${task_fields[DEVICE]:-}
            format_age age "$f" "${metadata%% *}"
            if [[ -f "$STAGE_DIR/children/$tid" ]]; then
                cmd="[WAIT_DEVICE parent=$(cat "$STAGE_DIR/children/$tid")] $cmd"
            fi
            local dev_tag=""
            [[ -n "$dev" ]] && dev_tag="${C_BOLD}[NPU:${dev}]${C_RESET} "
            [[ ${#cmd} -gt 80 ]] && cmd="${cmd:0:77}..."
            printf "  ${C_CYAN}%-12s${C_RESET} %4s  %s[user=%s] %s%s\n" "$tid" "$age" "$priority_tag" "$submit_user" "$dev_tag" "$cmd"
        done
        echo ""
    fi

    # Running
    local running_files=("$RUNNING_DIR"/{task_*,$QUEUE_SHORT_GLOB})
    echo "${C_BOLD}=== Running ===${C_RESET}"
    if (( ${#running_files[@]} )); then
        for f in "${running_files[@]}"; do
            [[ -f "$f" ]] || continue
            [[ "$f" == *.env ]] && continue
            local tid submit_user cmd dev age
            tid=${f##*/}
            read_list_record "$f" task_fields || [[ -f "$f" ]] || continue
            has_any=true
            submit_user=${task_fields[SUBMIT_USER]:-}
            cmd=${task_fields[COMMAND]:-}
            strip_npu_lock cmd
            dev=${task_fields[DEVICE]:-}
            format_age age "$f"
            if [[ -f "$STAGE_DIR/children/$tid" ]]; then
                local parent phase
                parent=$(cat "$STAGE_DIR/children/$tid")
                phase=${child_phases[$tid]:-STARTING}
                cmd="[$phase parent=$parent] $cmd"
            fi
            local dev_tag=""
            [[ -n "$dev" ]] && dev_tag="${C_BOLD}[NPU:${dev}]${C_RESET} "
            [[ ${#cmd} -gt 80 ]] && cmd="${cmd:0:77}..."
            printf "  ${C_YELLOW}%-12s${C_RESET} %4s  [user=%s] %s%s\n" "$tid" "$age" "${submit_user:-未知}" "$dev_tag" "$cmd"
            if [[ -f "$STATE_DIR/usage/tasks/$tid.json" ]]; then
                printf '    '
                python3 -I "$SCRIPT_DIR/device_usage.py" read "$STATE_DIR" "$tid" || true
            fi
        done
        echo ""
    fi

    # Done (最近 20 个)
    local done_files
    done_files=$(stage_cli recent) || return 1
    echo "${C_BOLD}=== Done (recent 20) ===${C_RESET}"
    if [[ -n "$done_files" ]]; then
        local tid submit_user exit_code start_time finish_time reason cmd tag
        while IFS= read -r f; do
            tag=""
            if [[ "$f" == stage$'\t'* ]]; then
                IFS=$'\t' read -r _ tid submit_user exit_code start_time finish_time reason cmd <<< "$f"
                f="$STAGE_DIR/history/$tid"
                tag="[父任务] "
                [[ "$reason" == "-" ]] || tag+="[$reason] "
                [[ "$start_time" != "-" && "$finish_time" != "-" ]] || start_time=""
            elif [[ -f "$f" ]]; then
                tid=${f##*/}
                read_list_record "$f" task_fields || continue
                submit_user=${task_fields[SUBMIT_USER]:-}
                exit_code=${task_fields[EXIT_CODE]:-}
                cmd=${task_fields[COMMAND]:-}
                start_time=${task_fields[START_TIME]:-}
                finish_time=${task_fields[FINISH_TIME]:-}
            else
                continue
            fi
            has_any=true
            strip_npu_lock cmd
            # printf measures the em dash in bytes. Pad it to seven display columns.
            local duration="      —"
            if [[ -n "$start_time" && -n "$finish_time" ]]; then
                local t0 t1
                t0=$(date -d "$start_time" +%s 2>/dev/null)
                t1=$(date -d "$finish_time" +%s 2>/dev/null)
                if [[ -n "$t0" && -n "$t1" ]] && (( t1 >= t0 )); then
                    local diff=$((t1 - t0))
                    if [[ $diff -lt 60 ]]; then
                        duration="${diff}s"
                    elif [[ $diff -lt 3600 ]]; then
                        duration="$((diff / 60))m$((diff % 60))s"
                    else
                        duration="$((diff / 3600))h$((diff % 3600 / 60))m"
                    fi
                fi
            fi
            local age
            format_age age "$f"
            if (( ${#cmd} > 80 )); then
                if [[ -n "$tag" ]]; then
                    cmd="${cmd:0:38}...${cmd: -39}"
                else
                    cmd="${cmd:0:77}..."
                fi
            fi
            local status_color="$C_GREEN"
            local status_text="ok"
            if [[ "$exit_code" != "0" ]]; then
                status_color="$C_RED"
                status_text="exit=$exit_code"
            fi
            printf "  %-12s %4s  ${C_DIM}%7s${C_RESET}  ${status_color}%-10s${C_RESET} [user=%s] %s%s\n" "$tid" "$age" "$duration" "$status_text" "${submit_user:-未知}" "$tag" "$cmd"
        done <<< "$done_files"
        echo ""
    fi

    if [[ "$has_any" == "false" ]]; then
        echo "${C_DIM}(无任务)${C_RESET}"
    fi
}

# Route either ID through the parent lifecycle, including before device enqueue.
case "${1:-}" in
    --status|--log|--wait|--kill|--cancel)
        if [[ -n "${2:-}" ]]; then
            validate_task_id "$2"
            if is_staged "$2"; then
                stage_cli "${1#--}" "$2" --timeout "$WAIT_OVERRIDE"
                exit $?
            fi
        fi ;;
esac

# 主逻辑
case "${1:-}" in
    --version)
        revision="$(cat "$SCRIPT_DIR/.pto-task-release" 2>/dev/null || true)"
        if [[ -z "$revision" ]] && command -v git >/dev/null 2>&1; then
            revision="$(git -C "$SCRIPT_DIR" rev-parse HEAD 2>/dev/null || true)"
        fi
        printf 'pto-task revision %s\n' "${revision:-unknown}"
        ;;
    --skill)
        skill_file="$SCRIPT_DIR/skills/pto-task-operations/SKILL.md"
        if [[ ! -f "$skill_file" ]]; then
            echo "${C_RED}错误: 未找到操作规范文件: $skill_file${C_RESET}" >&2
            echo "${C_DIM}提示: 用 sudo bash setup.sh 重新安装，或从仓库 skills/pto-task-operations/SKILL.md 读取${C_RESET}" >&2
            exit 1
        fi
        case "${2:-}" in
            "") exec cat "$skill_file" ;;
            staging)
                printf 'MEMORY_BUDGET=%s (client configuration, 0 disables staging)\n\n' "${MEMORY_BUDGET:-0}"
                # Keep the concise view and the full skill in sync.
                exec awk '
                    /^## / { show = ($0 == "## Optional weight staging") }
                    show { print; found = 1 }
                    END { if (!found) exit 1 }
                ' "$skill_file" ;;
            *) echo "用法: task-submit --skill [staging]" >&2; exit 1 ;;
        esac
        ;;
    --wait)
        [[ -z "${2:-}" ]] && usage
        wait_task "$2"
        ;;
    --device-usage)
        [[ -z "${2:-}" ]] && usage
        exec python3 -I "$SCRIPT_DIR/device_usage.py" read "$STATE_DIR" "$2" "${@:3}"
        ;;
    --usage-ranking)
        exec python3 -I "$SCRIPT_DIR/device_usage.py" ranking "$STATE_DIR" "${@:2}"
        ;;
    --status)
        [[ -z "${2:-}" ]] && usage
        get_status "$2"
        ;;
    --log)
        [[ -z "${2:-}" ]] && usage
        show_log "$2"
        ;;
    --cancel)
        [[ -z "${2:-}" ]] && usage
        cancel_task "$2"
        ;;
    --kill)
        [[ -z "${2:-}" ]] && usage
        kill_task "$2"
        ;;
    --why)
        [[ $# == 2 ]] || { echo "用法: task-submit --why <完整任务 ID>" >&2; exit 1; }
        validate_task_id "$2"
        python=$(client_python queue_wait.py) || exit 1
        exec "$python" -I -B "$SCRIPT_DIR/queue_wait.py" "$STATE_DIR" "$2"
        ;;
    --list)
        list_tasks
        ;;
    --clean)
        # 前置选项循环遇到 --clean 即 break，故这里再解析尾随的 --days，使
        # `task-submit --clean --days N`（cron 用法）也能正确生效
        shift
        while [[ "${1:-}" == --* ]]; do
            case "$1" in
                --days)
                    [[ $# -ge 2 ]] || { echo "缺少 --days 参数" >&2; exit 1; }
                    CLEAN_DAYS="$2"; shift 2 ;;
                *) echo "未知清理选项: $1" >&2; exit 1 ;;
            esac
        done
        [[ $# -eq 0 ]] || { echo "无效的清理参数: $1" >&2; exit 1; }
        [[ "$CLEAN_DAYS" =~ ^(0|[1-9][0-9]{0,8})$ ]] || { echo "--days 需要非负整数" >&2; exit 1; }
        clean_tasks
        ;;
    --maintenance)
        maintenance_cmd "${@:2}"
        ;;
    --devices)
        devices_cmd "${@:2}"
        ;;
    --find)
        find_tasks "${2:-}"
        ;;
    --stats)
        if [[ -x "$SCRIPT_DIR/pto-task-stats" ]]; then
            exec "$SCRIPT_DIR/pto-task-stats" "${@:2}"
        else
            exec bash "$SCRIPT_DIR/pto-task-stats.sh" "${@:2}"
        fi
        ;;
    --usage)
        shift
        exec python3 "$SCRIPT_DIR/usage_report.py" "${@:-status}"
        ;;
    --emergency)
        shift
        emergency_cmd "$@"
        ;;
    --priority)
        shift
        priority_cmd "${@:-list}"
        ;;
    --help|-h)
        usage 0
        ;;
    "")
        usage
        ;;
    *)
        # 兜底：任务命令不应以 -- 开头。走到这里说明选项解析出了问题，
        # 提交下去只会得到一个必然失败的任务（且可能已锁卡），故直接拒绝。
        if [[ "$1" == --* ]]; then
            echo "${C_RED}错误: 无法把 '$1' 当作任务命令执行${C_RESET}" >&2
            echo "${C_DIM}命令请用引号包裹，例如: task-submit --run \"python train.py\"${C_RESET}" >&2
            exit 1
        fi
        resolve_ptoas
        init_ci_client || exit 1
        task_id=$(submit_task "$1") || exit $?
        show_eight_card_policy_notice "$(build_device_request)"
        if [[ "$RUN_MODE" == "true" ]]; then
            if [[ -n "$CI_CLIENT_PID" ]]; then
                echo "${C_DIM}任务已提交: $task_id (CI 等待客户端退出后自动取消)${C_RESET}" >&2
            else
                echo "${C_DIM}任务已提交: $task_id (断开后可用 task-submit --wait $task_id 重连)${C_RESET}" >&2
            fi
            if [[ "$STAGE_REQUEST" == true ]]; then
                stage_cli wait "$task_id"
            else
                wait_task "$task_id"
            fi
        else
            echo "$task_id"
        fi
        ;;
esac
