#!/usr/bin/env bash
# Read-only aggregate report for task metadata and independent usage samples.
set -euo pipefail

APP_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
# The source tree keeps mutable data in <repo>/runtime, outside src/.
if [[ ${APP_DIR##*/} == src ]]; then
    TOOL_ROOT="${APP_DIR%/*}/runtime"
elif [[ -f "$APP_DIR/../config/taskqueue.conf" ]]; then
    TOOL_ROOT="$APP_DIR/.."
else
    TOOL_ROOT="$APP_DIR/runtime"
fi
CONF_FILE="${TASKQUEUE_CONF:-$TOOL_ROOT/config/taskqueue.conf}"
[ -f "$CONF_FILE" ] && source "$CONF_FILE"
STATE_DIR="${STATE_DIR:-$TOOL_ROOT/state}"
days=7
while [[ $# -gt 0 ]]; do
    case "$1" in --days) days="${2:?--days needs a value}"; shift 2 ;; *) echo "usage: pto-task-stats [--days N]" >&2; exit 2;; esac
done
[[ "$days" =~ ^[0-9]+$ ]] || { echo '--days must be a non-negative integer' >&2; exit 2; }
files=()
source "$APP_DIR/schedulers/_task_ids.sh"
for f in "$STATE_DIR/done"/{task_*,$QUEUE_SHORT_GLOB} "$STATE_DIR/archive"/????????/task_* \
         "$STATE_DIR/archive"/????/$QUEUE_SHORT_GLOB "$STATE_DIR/running"/{task_*,$QUEUE_SHORT_GLOB} "$STATE_DIR/usage"/*.csv; do
    if [[ ! -f "$f" && "$f" == "$STATE_DIR/done/"* ]]; then
        id=${f##*/}
        day=${id:0:4}
        [[ "$id" == task_* ]] && day=${id:5:8}
        f="$STATE_DIR/archive/$day/$id"
    fi
    [[ -f "$f" && ! -L "$f" && -r "$f" ]] || continue
    [[ "${f##*/}" != *.* || "$f" == "$STATE_DIR/usage/"*.csv ]] || continue
    [[ "$f" != *$'\n'* ]] && files+=("$f")
done
if [[ ${#files[@]} -eq 0 ]]; then
    echo '(无任务记录)'
    exec python3 -I "$APP_DIR/device_usage.py" stats "$STATE_DIR" "$days"
fi
now=$(date +%s)
report_user="$(id -un)"
[[ "$(id -u)" -eq 0 ]] && report_user=""
# Stream filenames over stdin instead of passing a week of paths in argv.
printf '%s\n' "${files[@]}" | awk -v state="$STATE_DIR" -v now="$now" -v days="$days" -v report_user="$report_user" '
function epoch(s, p,zone,offset,t) {
  p=substr(s,1,19); gsub(/[-T:]/," ",p)
  zone=substr(s,20); sub(/^[.][0-9]+/,"",zone)
  if (zone=="") return mktime(p)
  if (zone=="Z") return mktime(p,1)
  if (zone !~ /^[+-][0-9][0-9]:[0-9][0-9]$/) return -1
  offset=(substr(zone,2,2)*60+substr(zone,5,2))*60
  t=mktime(p,1)
  return t<0 ? -1 : t-(substr(zone,1,1)=="+" ? offset : -offset)
}
function value() { return substr($0,index($0,"=")+1) }
function flush( s,e,d,n,a) {
  # mktime returns -1 for missing timestamps. Never charge queue time or
  # treat a finished record without a valid end as a live allocation.
  if(!have || skipped || start=="" || (report_user!="" && user!=report_user)) return
  s=epoch(start); e=(running && finish=="") ? now : epoch(finish)
  if(s<0 || e<=s || (days>0 && e<now-days*86400)) return
  if(dev!="" && dev!="none" && dev !~ /^[0-9]+(,[0-9]+)*$/) return
  if(days>0 && s<now-days*86400) s=now-days*86400; d=e-s; n=(dev==""||dev=="none")?0:split(dev,a,",")
  tasks[user]++; card[user]+=d*n; total+=d*n
}
BEGIN {
  print "NPU 使用统计"
  while ((getline path < "/dev/stdin") > 0) {
    if (index(path,state "/usage/")==1) {
      while ((getline < path)>0) {
        split($0,a,",")
        if ((report_user=="" || a[7]==report_user) && (a[1]>=now-days*86400 || days==0)) {
          util[a[7]]+=a[3]; samples[a[7]]++
        }
      }
      close(path); continue
    }
    id=path; sub(/^.*\//,"",id)
    if (id in seen) continue
    rc=(getline < path)
    if (rc<0) {
      close(path)
      path=state "/archive/" (id ~ /^task_/ ? substr(id,6,8) : substr(id,1,4)) "/" id
      rc=(getline < path)
    }
    if (rc<=0) { close(path); continue }
    seen[id]=1
    flush(); have=1; skipped=0; user="?"; start=finish=dev=""
    running=(index(path,state "/running/")==1)
    do {
      if (/^SUBMIT_USER=/) user=value()
      if (/^ACCOUNTING_STATE=not_started$/) skipped=1
      if (/^START_TIME=/) start=value()
      if (/^FINISH_TIME=/) finish=value()
      if (/^DEVICE=/) dev=value()
    } while ((getline < path)>0)
    close(path)
  }
  close("/dev/stdin")
}
END { flush(); printf "总卡时: %.1f h\n\n", total/3600; printf "%-16s %6s %10s %10s %8s\n", "用户","任务","卡时(h)","利用率","采样"; for(u in tasks) printf "%-16s %6d %10.1f %9s %8s\n",u,tasks[u],card[u]/3600,(samples[u]?sprintf("%.0f%%",util[u]/samples[u]):"-"),(samples[u]?samples[u]:"-") }
'

# This separate table includes new in-task probes; legacy CSV totals above remain readable.
python3 -I "$APP_DIR/device_usage.py" stats "$STATE_DIR" "$days"
