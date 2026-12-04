#!/bin/bash
set -e
umask 077
export PATH="/usr/local/bin:/opt/homebrew/bin:$PATH"
cd -- "$(dirname -- "$0")"
if [[ -r /etc/ssl/cert.pem ]]; then
    export PIP_CERT="${PIP_CERT:-/etc/ssl/cert.pem}"
    export SSL_CERT_FILE="${SSL_CERT_FILE:-/etc/ssl/cert.pem}"
fi
user_frameworks="$HOME/Library/Frameworks"
user_python="$user_frameworks/Python.framework/Versions/3.12"
if [[ -x "$user_python/bin/python3.12" ]]; then
    export DYLD_FRAMEWORK_PATH="$user_frameworks"
    export DYLD_LIBRARY_PATH="$user_python/lib"
fi
if ! .venv/bin/python -c 'import sys; sys.exit(sys.version_info[:2] != (3, 12))' 2>/dev/null; then
    runtime=""
    for candidate in "$user_python/bin/python3.12" python3.12 /Library/Frameworks/Python.framework/Versions/3.12/bin/python3.12; do
        if command -v "$candidate" >/dev/null && "$candidate" -c 'import sys; sys.exit(sys.version_info[:2] != (3, 12))'; then
            runtime="$candidate"
            break
        fi
    done
    if [[ -z "$runtime" ]]; then
        echo 'Для запуска нужен Python 3.12. Установите его и снова откройте ярлык.'
        exit 1
    fi
    "$runtime" -m venv .venv
fi
if ! .venv/bin/python -c 'from mosdiary import MOSDiaryClient; from zoneinfo import ZoneInfo; ZoneInfo("Europe/Moscow")' 2>/dev/null; then
    .venv/bin/python -m pip install 'mosdiary==0.3.2' tzdata
fi
# Watch the launcher's PID because exec preserves it. Launching Python through
# caffeinate would strip the environment needed by a user-installed framework.
/usr/bin/caffeinate -s -w "$$" &
exec .venv/bin/python -X utf8 -u telegram_homework.py "$@"
