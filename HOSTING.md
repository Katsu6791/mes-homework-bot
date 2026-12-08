# Запуск «Домашки МЭШ» на VPS

Инструкция рассчитана на Ubuntu 24.04 с `systemd`, Python 3.12 и SSH. Боту нужен исходящий доступ по HTTPS к Telegram и МЭШ. Для работы бота входящий порт открывать не требуется.

## 1. Помести код на сервер

Выполняй команды на VPS в учётной записи с доступом к `sudo`.

```bash
sudo apt update
sudo apt install -y git python3.12 python3.12-venv ca-certificates
sudo install -d -m 0755 -o "$(id -un)" -g "$(id -gn)" /opt/mes-homework-bot
umask 022
```

После публикации на GitHub клонируй репозиторий в подготовленную папку. Замени адрес на адрес своего репозитория.

```bash
git clone https://github.com/USER/REPO.git /opt/mes-homework-bot
```

Если проект ещё локальный, можешь скопировать рабочие файлы из подготовленной папки с Mac через `scp` или `rsync`. Для самого запуска нужны код, зависимости, пример настроек и файл из `deploy`.

```bash
cd /opt/mes-homework-bot
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m unittest discover -s tests -v
```

## 2. Настрой бота

Служба запускает бота от отдельного пользователя. Настройки, сессия и кэш остаются в `/var/lib/mes-homework-bot` при обновлении кода.

```bash
id mes-homework >/dev/null 2>&1 || sudo useradd --system --user-group \
  --home-dir /var/lib/mes-homework-bot --shell /usr/sbin/nologin mes-homework
sudo install -d -m 0700 -o mes-homework -g mes-homework /var/lib/mes-homework-bot

if ! sudo test -e /var/lib/mes-homework-bot/schedule-config.json; then
  sudo install -m 0600 -o mes-homework -g mes-homework schedule-config.example.json \
    /var/lib/mes-homework-bot/schedule-config.json
fi

if ! sudo test -e /var/lib/mes-homework-bot/telegram-homework-token.txt; then
  sudo install -m 0600 -o mes-homework -g mes-homework /dev/null \
    /var/lib/mes-homework-bot/telegram-homework-token.txt
fi

sudoedit /var/lib/mes-homework-bot/schedule-config.json
sudoedit /var/lib/mes-homework-bot/telegram-homework-token.txt
```

В файл токена вставь токен Telegram-бота. В конфиге `users` сопоставляет разрешённые Telegram ID строкам `"1"` и `"2"`. `mesh_group` указывает группу подключённого дневника. `owner_id` принимает числовой ID. Если хостинг задаёт переменные среды, можно передать числовой ID в `TELEGRAM_OWNER_ID`. Эта переменная имеет приоритет над `owner_id`. Если знаешь только имя аккаунта, укажи `owner_username`, запусти бота и отправь ему `/hub` с этого аккаунта. Бот запомнит числовой ID для личных напоминаний.

Для публикации в двух темах закрытой группы укажи `publication.chat_id`, `publication.message_thread_id` для расписания и `publication.homework_thread_id` для ДЗ. У бота должно быть право писать в этих темах.

## 3. Перенеси сессию или войди по QR

При переезде останови бот на Mac перед запуском службы с тем же токеном Telegram. Два экземпляра с одним токеном конфликтуют при получении команд.

Если переносишь действующую сессию МЭШ, скопируй `homework_session.json` с Mac из `~/Library/Application Support/mesh-sync` в закрытую папку SSH-пользователя на VPS. Затем установи файл в каталог службы:

```bash
sudo install -m 0600 -o mes-homework -g mes-homework "$HOME/homework_session.json" \
  /var/lib/mes-homework-bot/homework_session.json
```

Для сохранения подписок, истории и ID уже опубликованных сводок тем же способом перенеси `telegram-schedule-state.json`. Это имеет смысл только при переезде того же бота. Временно скопированные файлы с учётными данными после переноса можно удалить из домашней папки на VPS.

Установи и запусти службу:

```bash
sudo install -m 0644 deploy/mes-homework-bot.service /etc/systemd/system/mes-homework-bot.service
sudo systemctl daemon-reload
sudo systemctl enable --now mes-homework-bot
sudo systemctl status mes-homework-bot --no-pager
sudo journalctl -u mes-homework-bot -f
```

Если сохранённой сессии нет или МЭШ отклонила продление, в журнале появится «МЭШ: QR готов». Файл доступен только пока бот ждёт входа. Скопируй его в свою закрытую папку на VPS:

```bash
sudo install -m 0600 -o "$(id -un)" -g "$(id -gn)" \
  /var/lib/mes-homework-bot/mesh-login.png "$HOME/mesh-login.png"
```

Затем **на Mac** скачай файл по SSH и отсканируй QR:

```bash
scp SSH_USER@SERVER:mesh-login.png "$HOME/Downloads/mesh-login.png"
open "$HOME/Downloads/mesh-login.png"
```

QR даёт доступ к входу. Держи файл у себя и удали обе копии после входа. Если код успел истечь, дождись следующего «QR готов» и скачай новый файл. После подтверждения бот сохранит сессию сам. Проверь `/hub` в личке.

## Обновление

```bash
cd /opt/mes-homework-bot
git pull --ff-only
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m unittest discover -s tests -v
sudo systemctl restart mes-homework-bot
sudo journalctl -u mes-homework-bot -n 50 --no-pager
```

Если менялся файл службы, заново установи его и выполни `sudo systemctl daemon-reload` перед перезапуском.
