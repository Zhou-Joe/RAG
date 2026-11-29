#!/bin/zsh
cd -- "$(dirname -- "$0")" || exit 1
if [[ -x .venv/bin/python ]]; then
    .venv/bin/python start_ovisocr.py "$@"
else
    python3 start_ovisocr.py "$@"
fi
result=$?
printf '\n按回车关闭窗口……'
read -r
exit "$result"
