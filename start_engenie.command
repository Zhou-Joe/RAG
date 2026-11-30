#!/bin/zsh
cd -- "$(dirname -- "$0")" || exit 1
.venv/bin/python manage.py migrate --noinput || exit 1
.venv/bin/python manage.py check || exit 1
.venv/bin/python manage.py run_report_scheduler &
report_scheduler_pid=$!
stop_report_scheduler() {
  if [[ -n "$report_scheduler_pid" ]]; then
    kill "$report_scheduler_pid" 2>/dev/null
    wait "$report_scheduler_pid" 2>/dev/null
    report_scheduler_pid=''
  fi
}
trap stop_report_scheduler EXIT
trap 'exit 130' INT
trap 'exit 143' TERM HUP
.venv/bin/python manage.py runserver 127.0.0.1:8000 --noreload
result=$?
stop_report_scheduler
printf '\n按回车关闭窗口……'
read -r
exit "$result"
