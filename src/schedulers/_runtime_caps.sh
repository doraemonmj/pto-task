# Bash read -t uses unsigned 32-bit seconds on supported hosts. In particular
# 2^32 can return immediately without arming the timeout.
valid_runtime_seconds() {
    local seconds=$1
    [[ "$seconds" =~ ^[0-9]+$ ]] || return 1
    seconds=${seconds#"${seconds%%[!0]*}"}
    seconds=${seconds:-0}
    (( ${#seconds} <= 10 && seconds <= 4294967295 ))
}

# Unlike the host policy, an NPU container must always have a deadline.
valid_docker_cap() {
    valid_runtime_seconds "$1" && (( 10#$1 > 0 ))
}

# Shared by the daemon and task-submit --list. Publish only a fully parsed
# list so a malformed hot reload cannot partially replace the active policy.
parse_user_runtime_caps() {
    local value=$1 entry user seconds
    local -a entries=() parsed=()
    local -A seen=()
    local pattern='^([[:alnum:]_.-]+[$]?)=([0-9]+)$'
    [[ "$value" != *, && "$value" != *$'\n'* ]] || return 1
    IFS=, read -ra entries <<< "$value"
    for entry in "${entries[@]}"; do
        [[ "$entry" =~ $pattern ]] || return 1
        user=${BASH_REMATCH[1]}
        seconds=${BASH_REMATCH[2]}
        seconds=${seconds#"${seconds%%[!0]*}"}
        seconds=${seconds:-0}
        [[ ! ${seen[$user]+set} ]] || return 1
        valid_runtime_seconds "$seconds" || return 1
        seen[$user]=1
        parsed+=("$user=$seconds")
    done
    USER_RUNTIME_CAPS=("${parsed[@]}")
}
