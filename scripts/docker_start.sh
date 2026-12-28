#!/bin/sh
# 容器启动（Dockerfile 的 CMD）：先换入待恢复的数据、迁移、建管理员，再起网页和定时调度器。
set -e
# An entrypoint run gets one ID. Background service retries do not start a new run.
FOS_BOOT_ID=$(python -m fos_rag.service_history begin) || FOS_BOOT_ID=
export FOS_BOOT_ID
record_step() {
    python -m fos_rag.service_history "$@" || :
}
start_step() {
    record_step "$1"
    python manage.py "$@" || {
        status=$?
        echo "EnGenie startup failed: $1 (exit $status)" >&2
        record_step "$1" "$status"
        exit "$status"
    }
}
start_step finalize_restore
start_step migrate --noinput
start_step ensure_admin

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

# Teams 机器人（Socket Mode 只走出站连接，不监听端口；docs/teams-chat.md）是独立进程，和网页共用数据目录、
# 数据库和推理服务。三项配置齐了才启动：FOS_TEAMS_APP_ID、FOS_TEAMS_TENANT_ID，以及密钥
# （FOS_TEAMS_CLIENT_SECRET，或 FOS_TEAMS_CLIENT_SECRET_FILE 指向 /data 下的文件）；缺任何一项就不启动。
# 进程退出后 30 秒拉起；密钥不会进日志（run_teams_bot 和 kb/teams_socket.py 只写固定的提示）。
if [ -n "${FOS_TEAMS_APP_ID:-}" ] && [ -n "${FOS_TEAMS_TENANT_ID:-}" ] && \
   { [ -n "${FOS_TEAMS_CLIENT_SECRET:-}" ] || { [ -n "${FOS_TEAMS_CLIENT_SECRET_FILE:-}" ] && [ -r "$FOS_TEAMS_CLIENT_SECRET_FILE" ]; }; }; then
    echo "Teams bot: configured, starting" >&2
    while true; do
        python manage.py run_teams_bot || echo "Teams bot exited (code $?), restarting in 30s" >&2
        sleep 30
    done &
else
    echo "Teams bot: not configured (needs FOS_TEAMS_APP_ID, FOS_TEAMS_TENANT_ID and a client secret), not started" >&2
fi

# 个人微信 ClawBot 通过出站 HTTPS 接收私聊。未绑定时不发起网络请求，禁用时正常退出。
(
    until python manage.py run_wechat; do
        echo "WeChat receiver exited, restarting in 30s" >&2
        sleep 30
    done
) &

# 个人账号按各自的聊天清单监听 Hi EnGenie，不依赖站点共用账号或机器人。
if command -v "${FOS_TEAMS_CLI:-teams}" >/dev/null 2>&1; then
    while true; do
        python manage.py run_teams_personal || echo "Teams personal channel exited (code $?), restarting in 30s" >&2
        sleep 30
    done &
fi

# 保留共用账号，供已配对的用户使用。
if [ -n "${FOS_TEAMS_OWNER_EMAIL:-}" ] && command -v "${FOS_TEAMS_CLI:-teams}" >/dev/null 2>&1; then
    echo "Teams owner channel: configured, starting" >&2
    while true; do
        python manage.py run_teams_owner || echo "Teams owner channel exited (code $?), restarting in 30s" >&2
        sleep 30
    done &
else
    echo "Teams owner channel: not configured (needs FOS_TEAMS_OWNER_EMAIL and the teams CLI), not started" >&2
fi
record_step web
exec daphne -b 0.0.0.0 -p 8080 fos_rag.container_asgi:application
