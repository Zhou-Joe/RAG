#!/bin/sh
# 容器启动（Dockerfile 的 CMD）：先换入待恢复的数据、迁移、建管理员，再起网页和定时调度器。
set -e
python manage.py finalize_restore
python manage.py migrate --noinput
python manage.py ensure_admin

# 随部署下发的一次性维护任务（kb/maintenance_requests.json）：没有待办就立刻退出；有就在后台执行一次，
# 结果记在数据目录的 maintenance/ 下，下次启动不会再做。与网页进程并行，不挡启动。
python manage.py run_maintenance &

# 数据源的 cron 采集和报告计划由独立进程执行（kb/feeds.py run_due），网页进程不做调度。
# 旧服务器靠 Windows 计划任务起它；容器里不启动，已启用的数据源就只会在有人点
# 「立即刷新」时更新。调度器进程退出后 5 秒拉起；网页进程是前台主进程，它退出容器随之重启。
while true; do
    python manage.py run_feed_scheduler --interval 30 || echo "feed scheduler exited (code $?), restarting in 5s" >&2
    sleep 5
done &
exec daphne -b 0.0.0.0 -p 8080 fos_rag.container_asgi:application
