#!/bin/zsh
cd -- "$(dirname -- "$0")" || exit 1
.venv/bin/python manage.py migrate --noinput || exit 1
.venv/bin/python manage.py check || exit 1
.venv/bin/python manage.py runserver 127.0.0.1:8000 --noreload
result=$?
printf '\n按回车关闭窗口……'
read -r
exit "$result"
