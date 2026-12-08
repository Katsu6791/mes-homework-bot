import html
import hashlib
import json
import logging
import os
import re
import socket
import ssl
import subprocess
import sys
import time
import traceback
from logging.handlers import RotatingFileHandler
from zipfile import ZIP_DEFLATED, ZipFile
from concurrent.futures import ThreadPoolExecutor
from itertools import groupby
from datetime import date, datetime, time as clock_time, timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

if sys.platform == "darwin":
    default_data = Path.home() / "Library/Application Support"
elif sys.platform == "win32":
    default_data = Path(os.environ["LOCALAPPDATA"])
else:
    default_data = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share"))
LOCAL = Path(os.environ.get("MESH_DATA_DIR", default_data / "mesh-sync")).expanduser()
SOURCE = Path(__file__).resolve().parent / "mesh-homework/scripts/homework.py"
STATE = LOCAL / "telegram-schedule-state.json"
OLD_STATE = LOCAL / "telegram-homework-state.json"
CONFIG = Path(os.environ.get(
    "MESH_CONFIG_PATH", Path(__file__).resolve().with_name("schedule-config.json"),
)).expanduser()
SPLIT_SUBJECTS = {"иностранный (английский) язык", "английский язык", "информатика", "программирование"}
OWNER_ID = os.environ.get("TELEGRAM_OWNER_ID")
TOKEN_CONFIG = LOCAL / "telegram-homework-token.txt"
INTERVAL = 300
MOSCOW = ZoneInfo("Europe/Moscow")
COMMANDS = {
    "today": "Расписание и домашка на сегодня",
    "tomorrow": "Расписание и домашка на завтра",
    "dz": "Домашние задания на ближайшую неделю",
    "schedule": "Расписание на ближайшую неделю",
    "replacements": "Последние зафиксированные замены",
    "tests": "Контрольные на три недели",
    "hub": "Открыть главное меню",
    "start": "Включить уведомления",
    "stop": "Выключить уведомления",
    "help": "Показать список команд",
}
HUB_ROWS = (
    (("☀️ Сегодня", "today"), ("🌙 Завтра", "tomorrow")),
    (("📅 Расписание", "schedule"), ("📚 Домашка", "dz")),
    (("🔄 Замены", "replacements"), ("📝 Контрольные", "tests")),
    (("ℹ️ Помощь", "help"),),
)
BACK = (("⬅️ Назад", "hub"),)
HUB_ACTIONS = {action for row in HUB_ROWS for _, action in row} | {"hub"}
WEEKDAYS = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
TEST_LOOKAHEAD = 20


def inline_keyboard(rows):
    return {"inline_keyboard": [[{"text": label, "callback_data": action}
                                 for label, action in row] for row in rows]}


def week_keyboard(first):
    monday = first - timedelta(days=first.weekday())
    days = [monday + timedelta(days=offset) for offset in range(7)]
    buttons = [(f"{'📍 ' if day == first else ''}{WEEKDAYS[i]} {day:%d.%m}", f"day:{day.isoformat()}")
               for i, day in enumerate(days)]
    return inline_keyboard((buttons[:3], buttons[3:6], buttons[6:], BACK))


def callback_command(data):
    if not isinstance(data, str):
        return []
    if data in HUB_ACTIONS:
        return [f"/{data}"]
    if data.startswith("day:"):
        return ["/day", data.removeprefix("day:")]
    return []


ADMIN_COMMANDS = {
    "override": "Временный кабинет",
    "clear_override": "Снять временную правку",
}
FETCH_ERRORS = (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError)
MESH_FAILURES = {
    20: ("клиента", "МЭШ отклонила авторизацию или права подключённого дневника."),
    21: ("сервера", "МЭШ вернула ошибку сервиса."),
    22: ("сервера", "МЭШ временно ограничила число запросов."),
    23: ("клиента", "Бот не смог подключиться. Точное место сбоя неизвестно."),
    24: ("клиента", "Бот не дождался ответа МЭШ. Точное место сбоя неизвестно."),
    25: ("сервера", "МЭШ вернула ответ неожиданного формата."),
    26: ("клиента", "МЭШ отклонила запрос бота."),
    27: ("клиента", "Бот не смог обработать запрос или сохранить данные."),
    28: ("клиента", "Бот не смог определить адрес МЭШ через DNS."),
    29: ("клиента", "Бот не смог установить защищённое соединение с МЭШ."),
    30: ("клиента", "МЭШ отклонила продление сессии. Для нового входа нужен QR из окна бота."),
    31: ("клиента", "МЭШ вернула HTTP 403 на запрос данных."),
}


def mesh_failure(error):
    if isinstance(error, subprocess.CalledProcessError) and error.returncode in MESH_FAILURES:
        return error.returncode
    if isinstance(error, subprocess.TimeoutExpired):
        return 24
    return 27


def describe_failure(code):
    side, cause = MESH_FAILURES[code]
    return f"Сбой со стороны {side}. {cause}"


def schedule_updated(snapshot):
    if snapshot is None:
        return None
    if snapshot.get("updated_at"):
        return datetime.fromisoformat(snapshot["updated_at"])
    # Older snapshots record the end of the 14-day window instead of a timestamp.
    return date.fromisoformat(snapshot["last"]) - timedelta(days=14)


def freshness_note(code, updated, now):
    if isinstance(updated, datetime):
        stamp = updated.astimezone(MOSCOW)
        status = f"Последнее успешное обновление {stamp:%d.%m.%Y в %H:%M} МСК"
        if now is not None:
            minutes = max(0, int((now - stamp).total_seconds() // 60))
            days, remainder = divmod(minutes, 1440)
            hours, minutes = divmod(remainder, 60)
            age = " ".join(filter(None, (f"{days} д" if days else "",
                                        f"{hours} ч" if hours else "",
                                        f"{minutes} мин" if minutes else "")))
            status += f" ({age} назад)" if age else " (меньше минуты назад)"
        status += "."
    elif updated is not None:
        status = f"Сохранённые данные от {updated:%d.%m.%Y}. Точное время неизвестно."
    else:
        status = "Сохранённых данных нет."
    return f"{status} {describe_failure(code)}"


def with_freshness(body, *sources, now=None):
    notes = []
    for label, code, updated in sources:
        if code is not None:
            note = freshness_note(code, updated, now or datetime.now(MOSCOW))
            notes.append(f"{label}. {note}" if label else note)
    return "\n\n".join([body, *notes])


def today():
    return datetime.now(MOSCOW).date()

def run_mesh(*args):
    subprocess.run(
        [sys.executable, "-X", "utf8", str(SOURCE), *args],
        check=True, timeout=180, stdout=subprocess.DEVNULL,
    )


def cached_homework():
    with (LOCAL / "homework.json").open(encoding="utf-8") as cache:
        rows = json.load(cache)
        if not isinstance(rows, list):
            raise ValueError("Некорректный кэш домашних заданий")
        updated = datetime.fromtimestamp(os.fstat(cache.fileno()).st_mtime, MOSCOW)
    return rows, updated


def refresh_homework():
    run_mesh()
    return cached_homework()


def refresh():
    run_mesh("--schedule")
    rows = json.loads((LOCAL / "schedule.json").read_text(encoding="utf-8"))
    return sorted({
        (row["date"], row["time"], row["subject"], row["room"],
         "",
         row["cancelled"], row.get("replaced", False), row.get("finish", ""),
         row.get("assessment"))
        for row in rows
    })


def schedule_row(row):
    # Older snapshots may omit the replacement flag, end time, or assessment flag.
    return (*row[:4], "", *row[5:]) + (False, "", None)[len(row) - 6:]


def changes(before, after, first, last, previous_last):
    end = min(last, previous_last)
    # Newly available metadata should not trigger a notification on its first refresh.
    old = {schedule_row(row)[:7]: schedule_row(row) for row in before if first <= row[0] <= end}
    new = {schedule_row(row)[:7]: schedule_row(row) for row in after if first <= row[0] <= end}
    updated = {key for key in old.keys() & new.keys()
               if (old[key][7] and old[key][7] != new[key][7])
               or (old[key][8] is not None and new[key][8] is not None
                   and old[key][8] != new[key][8])}
    return (
        sorted(old[key] for key in (old.keys() - new.keys()) | updated),
        sorted(new[key] for key in (new.keys() - old.keys()) | updated),
    )


def has_group_data(subject, config, group):
    return group in (None, config["mesh_group"]) or subject.casefold() not in SPLIT_SUBJECTS


def override_key(day, clock, subject, group):
    return json.dumps((day, clock, subject.casefold(), group), ensure_ascii=False)


def lesson_details(row, config, group):
    day, clock, subject, room, _, cancelled, replaced, _, assessment = schedule_row(row)
    if subject.casefold() not in SPLIT_SUBJECTS:
        return room, "", cancelled, replaced, assessment

    settings = config["groups"][group].get(subject, {})
    manual = config.get("overrides", {}).get(override_key(day, clock, subject, group), {})
    if group == config["mesh_group"]:
        room = room or settings.get("room", "")
    else:
        room = settings.get("room", "")
        cancelled = replaced = assessment = False

    return (
        manual.get("room") or room,
        "",
        cancelled,
        replaced,
        assessment,
    )


def detail_text(details):
    room, _, cancelled, replaced, assessment = details
    parts = [f"каб. {room or 'не указан'}"]
    if cancelled:
        parts.append("отменён")
    elif replaced:
        parts.append("замена")
    if assessment:
        parts.append("контрольная")
    return " · ".join(parts)


def lesson_text(row, config, group=None):
    subject = row[2]
    title = subject
    if subject.casefold() not in SPLIT_SUBJECTS:
        return f"{title} · {detail_text(lesson_details(row, config, group))}"

    groups = (group,) if group else ("1", "2")
    return "\n".join([title] + [
        f"Группа {number} · {detail_text(lesson_details(row, config, number))}"
        for number in groups
    ])


def lines(rows, config, group):
    return [
        f"{day[8:10]}.{day[5:7]}\n" + "\n".join(
            f"• {lesson_text(row, config, group)}" for row in assignments
        )
        for day, assignments in groupby(rows, key=lambda row: row[0])
    ]


def homework_text(rows, first, last, config, group):
    assignments = sorted({
        (row["date"][:10], row["subject_name"], row["homework"].strip())
        for row in rows
        if first.isoformat() <= row["date"][:10] <= last.isoformat()
        and isinstance(row["homework"], str) and row["homework"].strip()
        and has_group_data(row["subject_name"], config, group)
    })
    blocks = [
        f"{day[8:10]}.{day[5:7]}\n" + "\n".join(
            f"• {subject} — {task}" for _, subject, task in day_rows
        )
        for day, day_rows in groupby(assignments, key=lambda row: row[0])
    ]
    return "\n\n".join(blocks) or "На эти даты заданий нет."


def homework_reply(cache, first, last, config, group, refreshing=False):
    if cache is None:
        return ("Домашние задания ещё загружаются. Попробуй чуть позже."
                if refreshing else "Домашние задания пока недоступны.")
    rows, updated = cache
    last = min(last, updated.date() + timedelta(days=14))
    if last < first:
        return "Сохранённые домашние задания не охватывают эти даты."
    period = f"на {first:%d.%m}" if first == last else f"с {first:%d.%m} по {last:%d.%m}"
    heading = f"Домашние задания {period}"
    return heading + "\n\n" + homework_text(rows, first, last, config, group)


def schedule_reply(snapshot, first, last, config, group, refreshing=False, tests=False):
    if not snapshot:
        return ("Расписание ещё загружается. Попробуй чуть позже."
                if refreshing else "Расписание пока недоступно.")
    covered_from = snapshot.get("first")
    if covered_from:
        first = max(first, date.fromisoformat(covered_from))
    last = min(last, date.fromisoformat(snapshot["last"]))
    if last < first:
        return "Сохранённое расписание не охватывает эти даты."
    rows = [schedule_row(row) for row in snapshot["rows"]
            if first.isoformat() <= row[0] <= last.isoformat()]
    title = "Расписание"
    empty = "На эти даты уроков нет."
    if tests:
        title = "Контрольные, отмеченные в МЭШ"
        rows = [row for row in rows if row[8] and not row[5]
                and has_group_data(row[2], config, group)]
        empty = "На эти даты нет отметок о контрольных."
    period = f"на {first:%d.%m}" if first == last else f"с {first:%d.%m} по {last:%d.%m}"
    heading = f"{title} {period}"
    return heading + "\n\n" + ("\n\n".join(lines(rows, config, group)) or empty)


def notification_rows(event, config, group):
    def by_visible_content(rows):
        return {(row[0], row[1], schedule_row(row)[7], lesson_text(row, config, group)): row for row in rows}

    removed = by_visible_content(event["removed"])
    added = by_visible_content(event["added"])
    return (
        sorted(removed[key] for key in removed.keys() - added.keys()),
        sorted(added[key] for key in added.keys() - removed.keys()),
    )


def lesson_delta(before, after):
    result = []
    if before[0] != after[0]:
        result.append(f"кабинет {before[0] or 'не указан'} → {after[0] or 'не указан'}")
    for old, new, enabled, disabled in zip(
        before[2:], after[2:],
        ("урок отменён", "отмечена замена", "назначена контрольная"),
        ("урок восстановлен", "отметка о замене снята", "отметка о контрольной снята"),
    ):
        if bool(old) != bool(new):
            result.append(enabled if new else disabled)
    return result


def notification_text(event, config, group):
    removed, added = notification_rows(event, config, group)
    updates = []

    # Match the same lesson at the same time first. Pair a moved lesson only if
    # the remaining old and new entries share a unique subject on that date.
    for key in (lambda row: (row[0], row[1], row[2]), lambda row: (row[0], row[2])):
        old = {}
        new = {}
        for row in removed:
            old.setdefault(key(row), []).append(row)
        for row in added:
            new.setdefault(key(row), []).append(row)
        for match in sorted(old.keys() & new.keys()):
            if len(old[match]) == len(new[match]) == 1:
                before, after = old[match][0], new[match][0]
                day, _, subject = after[:3]
                delta = lesson_delta(lesson_details(before, config, group),
                                     lesson_details(after, config, group))
                if before[1] != after[1] or schedule_row(before)[7] != schedule_row(after)[7]:
                    delta.insert(0, "время урока изменилось")
                if delta:
                    updates.append(f"• {day[8:10]}.{day[5:7]} {subject} · " + " · ".join(delta))
                removed.remove(before)
                added.remove(after)

    parts = []
    if updates:
        parts.append("\n".join(updates))
    if removed:
        parts.append("Убрали из расписания\n" + "\n\n".join(lines(removed, config, group)))
    if added:
        parts.append("Добавили в расписание\n" + "\n\n".join(lines(added, config, group)))
    return "\n\n".join(parts)


OVERRIDE_USAGE = (
    "/override ГГГГ-ММ-ДД ЧЧ:ММ группа | Предмет | кабинет\n"
    "Группа 1 или 2.\n"
    "/clear_override ГГГГ-ММ-ДД ЧЧ:ММ группа | Предмет"
)


def update_override(action, args, snapshot, config, now):
    parts = [part.strip() for part in args.split("|")]
    if len(parts) != (3 if action == "/override" else 2):
        raise ValueError(OVERRIDE_USAGE)
    day, clock, group = parts[0].split() if len(parts[0].split()) == 3 else ("", "", "")
    subject = parts[1]
    if group not in ("1", "2") or subject.casefold() not in SPLIT_SUBJECTS:
        raise ValueError("Укажи группу 1 или 2 и предмет: английский, информатика или программирование.\n"
                         + OVERRIDE_USAGE)
    try:
        day = date.fromisoformat(day).isoformat()
        clock = clock_time.fromisoformat(clock).strftime("%H:%M")
    except ValueError:
        raise ValueError(OVERRIDE_USAGE) from None

    matches = [schedule_row(row) for row in (snapshot or {}).get("rows", [])
               if row[0] == day and row[1] == clock and row[2].casefold() == subject.casefold()]
    if len(matches) != 1:
        raise ValueError("В сохранённом расписании не удалось однозначно найти такой урок.")
    row = matches[0]
    if not row[7] or datetime.fromisoformat(row[7]) <= now:
        raise ValueError("Урок уже закончился или в расписании нет времени окончания.")

    overrides = config["overrides"]
    key = override_key(day, clock, subject, group)
    before = lesson_details(row, config, group)
    if action == "/clear_override":
        if key not in overrides:
            raise ValueError("Для этого урока и группы временной правки нет.")
        del overrides[key]
    else:
        room = parts[2]
        if not room or room == "-" or len(room) > 60:
            raise ValueError("Укажи кабинет допустимой длины.\n" + OVERRIDE_USAGE)
        overrides[key] = {"room": room, "finish": row[7]}
    after = lesson_details(row, config, group)
    delta = lesson_delta(before, after)
    label = "Временная правка снята" if action == "/clear_override" else "Временная правка"
    detail = f"{day[8:10]}.{day[5:7]} · {row[2]} · группа {group}"
    return group, f"{label}\n{detail}", "\n".join(delta)


def replacements_text(history, config, group):
    blocks = []
    for event in reversed(history):
        if event.get("manual_group"):
            continue
        before = {schedule_row(row) for row in event["removed"]}
        observed = datetime.fromisoformat(event["time"])
        for row in sorted(map(schedule_row, event["added"])):
            day, _, subject, _, _, cancelled, replaced, _, _ = row
            if not replaced or cancelled or not has_group_data(subject, config, group):
                continue
            # End-time or assessment-only changes should not repeat a logged replacement.
            if any(previous[:7] == row[:7] for previous in before):
                continue
            blocks.append(f"Урок {day[8:10]}.{day[5:7]} · замечено {observed:%d.%m %H:%M}\n"
                          + lesson_text(row, config, group))
            if len(blocks) == 10:
                return "\n\n".join(blocks)
    return "\n\n".join(blocks) or "Пока нет зафиксированных замен."


def register_commands(api, chat=None):
    scope = {"type": "all_private_chats"} if chat is None else {"type": "chat", "chat_id": chat}
    api("setMyCommands", scope=scope, commands=[
        {"command": command, "description": COMMANDS[command]}
        for command in ("start", "stop", "hub")
    ])


def sync_publications(api, state, save, config, rows, now, *, fresh=True, error=None, updated=None):
    destination = config["publication"]
    chat = destination.get("chat_id")
    if chat is None:
        return
    thread = destination.get("message_thread_id")
    target = {"chat_id": chat}
    if thread is not None:
        target["message_thread_id"] = thread

    # Keep message IDs across restarts and keep the topic isolated from other chats.
    destination_key = f"{chat}/{thread}"
    records = state.setdefault("publications", {}).setdefault(destination_key, {})

    def delete(message_id):
        try:
            api("deleteMessage", chat_id=chat, message_id=message_id)
        except TelegramError as error:
            if "message to delete not found" not in error.description.lower():
                raise

    footer = freshness_note(error, updated, None) if error is not None else ""

    def card_text(text):
        return f"{text}\n\n{footer}" if footer else text

    def publish(key, body, finish, previous=None, *, notice="", details=None):
        text = f"{notice}\n{body}" if notice else body
        message = api("sendMessage", **target, text=card_text(text))
        retired = (previous["retired"] + [previous["id"]]) if previous else []
        records[key] = {
            "id": message["message_id"], "body": body, "text": text, "footer": footer,
            "finish": finish, "retired": retired, "details": details,
        }
        save()

    for key, record in list(records.items()):
        if datetime.fromisoformat(record["finish"]) <= now:
            delete(record["id"])
            for message_id in record["retired"]:
                delete(message_id)
            del records[key]
            save()
        else:
            while record["retired"]:
                delete(record["retired"][0])
                record["retired"].pop(0)
                save()

    desired = {}
    for row in map(schedule_row, rows or ()):
        day, clock, subject, _, _, _, _, finish, _ = row
        if day == now.date().isoformat() and finish and datetime.fromisoformat(finish) > now:
            key = json.dumps((day, clock, subject), ensure_ascii=False)
            groups = ("1", "2") if subject.casefold() in SPLIT_SUBJECTS else ("общая",)
            details = {group: lesson_details(row, config, group) for group in groups}
            desired[key] = (f"{now:%d.%m}\n{lesson_text(row, config)}", finish, details)

    for key, (body, finish, details) in desired.items():
        previous = records.get(key)
        if not fresh and (previous is None or previous["body"].startswith("Урок снят\n")):
            continue
        if previous and previous["body"].removeprefix("Изменение в расписании\n") == body:
            if not previous.get("details"):
                previous["details"] = details
                save()
            continue
        notice = ""
        if previous:
            updates = ["Изменение в расписании"]
            old_details = previous.get("details") or {}
            for group, current in details.items():
                if group in old_details:
                    delta = lesson_delta(old_details[group], current)
                    if delta:
                        prefix = "" if group == "общая" else f"Группа {group} · "
                        updates.append(prefix + " · ".join(delta))
            notice = "\n".join(updates)
        publish(key, body, finish, previous, notice=notice, details=details)

    if fresh and rows is not None:
        for key in records.keys() - desired.keys():
            previous = records[key]
            if previous["body"].startswith("Урок снят\n"):
                continue
            day, _, subject = json.loads(key)
            publish(key, f"Урок снят\n{day[8:10]}.{day[5:7]} · {subject}",
                    previous["finish"], previous)

    for key, record in list(records.items()):
        if record.get("footer", "") == footer:
            continue
        text = card_text(record.get("text", record["body"]))
        try:
            api("editMessageText", chat_id=chat, message_id=record["id"], text=text)
        except TelegramError as edit_error:
            description = edit_error.description.lower()
            if "message to edit not found" in description:
                del records[key]
                save()
                continue
            if "message is not modified" not in description:
                raise
        record["footer"] = footer
        save()

    # Remove old standalone alerts once the cards carry the current status.
    statuses = state.get("publication_status", {})
    status = statuses.get(destination_key)
    if status:
        try:
            delete(status["id"])
        except TelegramError as delete_error:
            if "message can't be deleted" not in delete_error.description.lower():
                raise
            api("editMessageText", chat_id=chat, message_id=status["id"],
                text="Статус обновления указан в карточках уроков.")
        del statuses[destination_key]
        save()


def topic_failure_reason(error):
    description = error.description.lower()
    for marker, explanation in (
        ("message thread not found", "ID темы не найден. Проверь, что скопирована ссылка на тему."),
        ("topic_closed", "Тема закрыта для публикации."),
        ("topic closed", "Тема закрыта для публикации."),
        ("chat not found", "Бот не видит группу. Проверь ID группы и участие бота."),
        ("not enough rights", "У бота нет прав для этого действия."),
        ("chat_write_forbidden", "У бота нет права писать в группу."),
        ("message can't be edited", "Telegram не разрешил изменить прежнее сообщение."),
        ("message is too long", "Сообщение превышает лимит Telegram."),
    ):
        if marker in description:
            return explanation
    # Telegram descriptions can contain user-supplied data. Log only the classification.
    return "Telegram отклонил запрос. Не удалось определить причину по безопасным полям ответа."


def sync_class_topics(api, state, save, config, snapshot, homework, now, *, schedule_error=None, homework_error=None):
    target = config["publication"]
    chat = target.get("chat_id")
    schedule_thread = target.get("message_thread_id")
    homework_thread = target.get("homework_thread_id")
    if chat is None or schedule_thread is None or homework_thread is None:
        return
    if schedule_thread == homework_thread:
        raise ValueError("Для домашки и расписания нужны разные темы.")

    records = state.setdefault("class_topics", {})

    def topic_api(method, thread, **fields):
        try:
            return api(method, **fields)
        except TelegramError as error:
            if method == "editMessageText" and any(
                text in error.description.lower()
                for text in ("message is not modified", "message to edit not found")
            ):
                raise
            reason = topic_failure_reason(error)
            audit("topic_error", thread=thread, method=method, status=error.args[0], reason=reason)
            title = "Расписание" if thread == schedule_thread else "Домашние работы"
            raise TelegramError(error.args[0], f"{title} (тема {thread}): {reason}") from None


    def update(thread, period, body, *, freeze_period=False):
        key = f"{chat}/{thread}"
        previous = records.get(key)
        if previous and (previous["period"] == period and freeze_period or previous["body"] == body):
            return
        if previous:
            try:
                topic_api("editMessageText", thread, chat_id=chat, message_id=previous["id"], text=body)
            except TelegramError as error:
                reason = error.description.lower()
                if "message is not modified" in reason:
                    pass
                elif "message to edit not found" in reason:
                    previous = None
                else:
                    raise
        if previous is None:
            previous = topic_api("sendMessage", thread, chat_id=chat, message_thread_id=thread, text=body)
            previous = {"id": previous["message_id"]}
        records[key] = {"id": previous["id"], "period": period, "body": body}
        save()
        audit("topic_updated", thread=thread)

    day = now.date()
    try:
        if snapshot and date.fromisoformat(snapshot["last"]) >= day:
            rows = [schedule_row(row) for row in snapshot["rows"] if row[0] == day.isoformat()]
            upcoming = [schedule_row(row) for row in snapshot["rows"] if row[0] >= day.isoformat()]
            replaced = {row for row in upcoming if row[6] and not row[5]}
            for event in state["history"]:
                replaced.update(schedule_row(row) for row in event.get("added", [])
                                if row[0] == day.isoformat() and schedule_row(row)[6] and not row[5])
            lessons = "\n".join(f"• {lesson_text(row, config)}" for row in rows)
            body = f"Расписание на {day:%d.%m}\n\n{lessons or 'Уроков нет.'}"
            if schedule_error is not None:
                body += "\n\n" + freshness_note(schedule_error, schedule_updated(snapshot), None)
            try:
                update(schedule_thread, day.isoformat(), body)
            except TelegramError as error:
                print(f"Публикация расписания — Telegram {error.args[0]}. {error.description}", flush=True)

            if schedule_error is None:
                target_key = f"{chat}/{schedule_thread}"
                announcements = state.setdefault("class_replacements", {})
                sent = announcements.setdefault(target_key, {"lessons": []})
                sent["lessons"] = [key for key in sent["lessons"] if json.loads(key)[0] >= day.isoformat()]
                active = {row[:3]: row for row in upcoming if row[6] and not row[5]}
                for row in sorted(replaced, key=lambda item: item[:4]):
                    key = json.dumps(row[:3], ensure_ascii=False)
                    if key in sent["lessons"]:
                        continue
                    lesson = active.get(row[:3], row)
                    topic_api("sendMessage", schedule_thread, chat_id=chat, message_thread_id=schedule_thread,
                        text=f"🔄 Замена на {date.fromisoformat(row[0]):%d.%m}\n\n{lesson_text(lesson, config)}")
                    sent["lessons"].append(key)
                    save()
    except TelegramError as error:
        print(f"Публикация расписания — Telegram {error.args[0]}. {error.description}", flush=True)

    monday = day - timedelta(days=day.weekday())
    if homework and homework_error is None and homework[1].date() >= monday:
        rows, updated = homework
        sunday = monday + timedelta(days=6)
        first = max(monday, updated.date())
        body = f"Домашка с {first:%d.%m} по {sunday:%d.%m}\n\n"
        body += homework_text(rows, first, sunday, config, config["mesh_group"])
        if len(body) > 3900:
            body = body[:3840].rstrip() + "\n\nПродолжение доступно через /dz в личке."
        try:
            update(homework_thread, monday.isoformat(), body, freeze_period=True)
        except TelegramError as error:
            print(f"Публикация ДЗ — Telegram {error.args[0]}. {error.description}", flush=True)


def messages(body):
    blocks = body.split("\n\n")
    chunks = []
    current = ""
    for block in blocks:
        if current and len(current) + len(block) + 2 > 3900:
            chunks.append(current)
            current = ""
        while len(block) > 3900:
            cut = block.rfind(" ", 0, 3900)
            if cut < 1:
                cut = 3900
            chunks.append(block[:cut])
            block = block[cut:].lstrip()
        current = "\n\n".join(filter(None, (current, block)))
    if current:
        chunks.append(current)
    for chunk in chunks:
        formatted = []
        for line in chunk.split("\n"):
            escaped = html.escape(line)
            if re.fullmatch(r"\d{2}\.\d{2}", line) or line.startswith((
                "Домашка МЭШ", "Расписание с ", "Расписание на ", "Домашние задания с ", "Домашние задания на ",
                "Контрольные, отмеченные в МЭШ ", "Последние замены", "Изменения в расписании",
            )):
                escaped = f"<b>{escaped}</b>"
            elif line.startswith("• "):
                heading, separator, tail = line.partition(" · ")
                if not separator:
                    heading, separator, tail = line.partition(" — ")
                if separator:
                    escaped = f"<b>{html.escape(heading)}</b>{html.escape(separator + tail)}"
            formatted.append(escaped)
        yield "\n".join(formatted)


class TelegramError(Exception):
    def __init__(self, code, description=""):
        super().__init__(code)
        self.description = description


def telegram_network_error(error):
    reason = error.reason if isinstance(error, URLError) else error
    if isinstance(reason, socket.gaierror):
        return "не удалось определить адрес api.telegram.org через DNS"
    if isinstance(reason, ssl.SSLError):
        return "не удалось установить защищённое соединение с Telegram"
    if isinstance(reason, TimeoutError):
        return "Telegram не ответил вовремя"
    return "не удалось подключиться к api.telegram.org:443"


def audit(event, **fields):
    try:
        LOCAL.mkdir(mode=0o700, parents=True, exist_ok=True)
        handler = RotatingFileHandler(LOCAL / "bot-audit.log", maxBytes=512_000,
                                      backupCount=3, encoding="utf-8")
        try:
            handler.setFormatter(logging.Formatter("%(message)s"))
            payload = json.dumps({"time": datetime.now(MOSCOW).isoformat(), "event": event, **fields},
                                 ensure_ascii=False)
            handler.handle(logging.LogRecord("bot", logging.INFO, "", 0, payload, (), None))
        finally:
            handler.close()
    except OSError:
        print("Не удалось записать журнал бота.", file=sys.stderr)


def report_telegram(message):
    print(message, flush=True)
    audit("telegram_status", status=message)


def collect_logs():
    audit("archive_requested")
    stamp = datetime.now(MOSCOW).strftime("%Y%m%d-%H%M%S-%f")
    output_dir = Path.home() / "Desktop" if sys.platform == "darwin" else LOCAL / "exports"
    output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    destination = output_dir / f"mesh-homework-logs-{stamp}.zip"
    with ZipFile(destination, "x", compression=ZIP_DEFLATED) as archive:
        for path in sorted(LOCAL.glob("bot-audit.log*")):
            if path.suffix in {".log", ".1", ".2", ".3"} and path.is_file():
                archive.write(path, path.name)
    print(destination)


def telegram_identity(api):
    last_problem = None
    while True:
        try:
            identity = api("getMe")
        except TelegramError as error:
            code = error.args[0]
            if isinstance(code, int) and code != 429 and not 500 <= code < 600:
                raise
            if code != last_problem:
                report_telegram(f"Telegram при запуске: {code}. Повторю подключение через 15 секунд.")
                last_problem = code
            time.sleep(15)
        else:
            if last_problem is not None:
                report_telegram("Соединение с Telegram восстановлено.")
            return identity


def main():
    config = json.loads(CONFIG.read_text(encoding="utf-8"))
    destination = config["publication"]
    if destination.get("homework_thread_id") is not None and (
        destination.get("chat_id") is None or destination.get("message_thread_id") is None
        or destination["message_thread_id"] == destination["homework_thread_id"]
    ):
        raise ValueError("Для двух тем укажи ID группы и разные ID тем расписания и домашки.")
    allowed = {int(user): group for user, group in config["users"].items()}
    admins = {int(user) for user in config.get("admins", [])}
    owner_id = config.get("owner_id")
    if OWNER_ID is not None:
        try:
            owner_id = int(OWNER_ID)
        except ValueError:
            raise ValueError("TELEGRAM_OWNER_ID должен быть числовым Telegram ID.") from None
    owner_username = config.get("owner_username", "").lstrip("@").casefold()
    if owner_id is not None and (type(owner_id) is not int or owner_id <= 0):
        raise ValueError("owner_id должен быть положительным числовым Telegram ID.")
    if config["mesh_group"] not in {"1", "2"} or any(group not in {"1", "2"} for group in allowed.values()):
        raise ValueError("В schedule-config.json группы обозначаются строками 1 и 2.")
    def group_for(user_id):
        fallback = config["mesh_group"] if user_id in admins or config.get("public_access") is True else None
        return allowed.get(user_id, fallback)

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token and TOKEN_CONFIG.exists():
        token = TOKEN_CONFIG.read_text(encoding="utf-8").strip()
    if not token:
        raise TelegramError(f"сохрани токен в файле {TOKEN_CONFIG}")

    def api(method, **fields):
        request = Request(
            f"https://api.telegram.org/bot{token}/{method}",
            json.dumps(fields).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
        try:
            with urlopen(request, timeout=30) as response:
                return json.load(response)["result"]
        except HTTPError as error:
            audit("telegram_http_error", method=method, status=error.code)
            try:
                description = json.load(error).get("description", "")
            except (OSError, ValueError):
                description = ""
            raise TelegramError(error.code, description) from None
        except OSError as error:
            reason = telegram_network_error(error)
            audit("telegram_connection_error", method=method, reason=reason)
            raise TelegramError(reason) from None
        except (ValueError, KeyError, TypeError):
            raise TelegramError("неожиданный ответ Telegram") from None

    def send(chat, body, *, keyboard=None, edit_id=None):
        chunks = list(messages(body))
        for index, chunk in enumerate(chunks):
            options = {"reply_markup": keyboard or inline_keyboard((BACK,))} if index == len(chunks) - 1 else {}
            fields = {"chat_id": chat, "text": chunk, "parse_mode": "HTML",
                      "link_preview_options": {"is_disabled": True}, **options}
            if index == 0 and edit_id is not None:
                try:
                    api("editMessageText", message_id=edit_id, **fields)
                except TelegramError as error:
                    reason = error.description.lower()
                    if "message is not modified" in reason:
                        continue
                    if "message to edit not found" not in reason and "message can't be edited" not in reason:
                        raise
                else:
                    continue
            api("sendMessage", **fields)

    LOCAL.mkdir(mode=0o700, parents=True, exist_ok=True)
    username = telegram_identity(api)["username"].casefold()

    try:
        register_commands(api)
    except TelegramError as error:
        print(f"Меню команд: ошибка Telegram {error.args[0]}.")

    for admin in sorted(admins):
        try:
            register_commands(api, admin)
        except TelegramError as error:
            print(f"Меню администратора: ошибка Telegram {error.args[0]}.")

    if STATE.exists():
        state = json.loads(STATE.read_text(encoding="utf-8"))
    else:
        old = json.loads(OLD_STATE.read_text(encoding="utf-8")) if OLD_STATE.exists() else {}
        state = {
            "subscribers": old.get("subscribers", []),
            "offset": old.get("offset"),
            "history": [],
            "snapshot": None,
        }

    config["overrides"] = state.setdefault("overrides", {})

    def save():
        temp = STATE.with_suffix(".tmp")
        temp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        temp.replace(STATE)

    def save_schedule(rows):
        first = today()
        last = first + timedelta(days=TEST_LOOKAHEAD)
        previous = state["snapshot"]
        if previous:
            removed, added = changes(previous["rows"], rows, first.isoformat(),
                                     last.isoformat(), previous["last"])
            if removed or added:
                state["history"].append({
                    "time": datetime.now(MOSCOW).isoformat(),
                    "removed": removed,
                    "added": added,
                    "pending": state["subscribers"].copy(),
                })
        state["snapshot"] = {
            "rows": rows, "first": (first - timedelta(days=first.weekday())).isoformat(),
            "last": last.isoformat(), "updated_at": datetime.now(MOSCOW).isoformat(),
        }
        save()

    def notify():
        delivered = state.setdefault("private_notices", {})
        for event in state["history"]:
            for chat in event["pending"].copy():
                group = group_for(chat)
                if group is not None and chat in state["subscribers"]:
                    manual_group = event.get("manual_group")
                    if manual_group:
                        body = ""
                        if manual_group == group and not event.get("manual_replacement"):
                            body = re.sub(r"(?m)^(\d{2}\.\d{2}) \d{2}:\d{2} ·", r"\1 ·", event["manual_text"])
                    else:
                        summary = notification_text(event, config, group)
                        body = f"Изменения в расписании\n\n{summary}" if summary else ""
                    if body:
                        dates = sorted({row[0] for key in ("removed", "added") for row in event.get(key, [])})
                        fingerprint = hashlib.sha256(
                            json.dumps((dates, body), ensure_ascii=False).encode("utf-8")
                        ).hexdigest()
                        notices = delivered.setdefault(str(chat), [])
                        if fingerprint not in notices:
                            try:
                                send(chat, body)
                            except TelegramError as error:
                                if error.args[0] != 403:
                                    continue
                                state["subscribers"].remove(chat)
                            else:
                                notices.append(fingerprint)
                                del notices[:-100]
                event["pending"].remove(chat)
                save()

    def manage_override(chat_id, sender, action, args):
        if sender not in admins:
            audit("access_denied", scope="administrator", command=action)
            send(chat_id, "Эта команда доступна только администратору.")
            return False
        now = datetime.now(MOSCOW)
        try:
            group, label, delta = update_override(action, args, state["snapshot"], config, now)
        except ValueError as error:
            audit("override_rejected", command=action)
            send(chat_id, str(error))
            return False
        if delta:
            state["history"].append({
                "time": now.isoformat(),
                "manual_group": group,
                "manual_text": f"{label}\n{delta}",
                "pending": [user for user in state["subscribers"]
                            if user != chat_id and group_for(user) == group],
            })
        save()
        send(chat_id, f"{label}\n{delta}" if delta else label)
        return True

    def poll(worker):
        nonlocal owner_id
        binding = state.get("owner_binding", {})
        if owner_id is None and owner_username and binding.get("username") == owner_username:
            owner_id = binding["id"]
        report_telegram("Бот подключён к Telegram и принимает команды в личном чате.")
        next_check = 0
        next_publication = 0
        schedule_job = homework_job = None
        fresh = False
        mesh_errors = state.setdefault("mesh_errors", {})
        polling_problem = None
        try:
            homework = cached_homework()
        except (OSError, ValueError):
            homework = None

        next_owner_reminder = 0
        qr_attempt = LOCAL / "mesh-qr-attempt"
        while True:
            if not qr_attempt.exists():
                next_owner_reminder = 0
            elif owner_id is not None and time.monotonic() >= next_owner_reminder:
                try:
                    instructions = (
                        "Скопируй текущий QR с сервера по SSH и отсканируй его."
                        if os.environ.get("MESH_HEADLESS") == "1"
                        else "Открой QR-код, который бот показывает на компьютере, и отсканируй его."
                    )
                    api("sendMessage", chat_id=owner_id,
                        text=f"Нужно восстановить вход в МЭШ. {instructions}")
                except TelegramError as error:
                    audit("mesh_owner_reminder_failed", status=error.args[0])
                    next_owner_reminder = time.monotonic() + 60
                else:
                    audit("mesh_owner_reminder_sent")
                    next_owner_reminder = time.monotonic() + INTERVAL

            if schedule_job is not None and schedule_job.done():
                try:
                    rows = schedule_job.result()
                except FETCH_ERRORS as error:
                    fresh = False
                    code = mesh_failure(error)
                    if mesh_errors.get("schedule") != code:
                        mesh_errors["schedule"] = code
                        save()
                    audit("mesh_error", source="schedule", code=code)
                    print(f"Расписание: {describe_failure(code)}")
                else:
                    mesh_errors.pop("schedule", None)
                    save_schedule(rows)
                    fresh = True
                    audit("mesh_updated", source="schedule")
                schedule_job = None
                notify()
                next_publication = 0

            if homework_job is not None and homework_job.done():
                try:
                    homework = homework_job.result()
                except FETCH_ERRORS as error:
                    code = mesh_failure(error)
                    if mesh_errors.get("homework") != code:
                        mesh_errors["homework"] = code
                        save()
                    audit("mesh_error", source="homework", code=code)
                    print(f"Домашние задания: {describe_failure(code)}")
                else:
                    if mesh_errors.pop("homework", None) is not None:
                        save()
                    audit("mesh_updated", source="homework")
                homework_job = None

            if schedule_job is None and homework_job is None and time.monotonic() >= next_check:
                # One worker lets both jobs reuse the same local МЭШ session safely.
                schedule_job = worker.submit(refresh)
                homework_job = worker.submit(refresh_homework)
                next_check = time.monotonic() + INTERVAL

            if time.monotonic() >= next_publication:
                try:
                    now = datetime.now(MOSCOW)
                    overrides = config["overrides"]
                    expired = [key for key, override in overrides.items()
                               if datetime.fromisoformat(override["finish"]) <= now]
                    for key in expired:
                        del overrides[key]
                    if expired:
                        save()
                    snapshot = state["snapshot"]
                    if config["publication"].get("homework_thread_id") is not None:
                        sync_class_topics(api, state, save, config, snapshot, homework, now,
                                          schedule_error=mesh_errors.get("schedule"),
                                          homework_error=mesh_errors.get("homework"))
                    else:
                        sync_publications(api, state, save, config,
                                          snapshot["rows"] if snapshot else None, now,
                                          fresh=fresh, error=mesh_errors.get("schedule"),
                                          updated=schedule_updated(snapshot))
                except TelegramError as error:
                    print(f"Публикация расписания: ошибка Telegram {error.args[0]}.")
                next_publication = time.monotonic() + 15
            updates = []
            update = None
            try:
                wait = 5 if schedule_job is not None or homework_job is not None else 15
                updates = api("getUpdates", offset=state["offset"], timeout=wait,
                              allowed_updates=["message", "callback_query"])
                if polling_problem is not None:
                    report_telegram("Telegram снова принимает запросы бота.")
                    polling_problem = None
                for update in updates:
                    callback = update.get("callback_query")
                    message = callback.get("message", {}) if callback else update.get("message", {})
                    chat = message.get("chat", {})
                    command = (callback_command(callback.get("data")) if callback else
                               message.get("text", "").split(maxsplit=1))
                    account = (callback if callback else message).get("from", {})
                    sender = account.get("id")
                    if (owner_id is None and owner_username and not callback
                            and chat.get("type") == "private" and sender == chat.get("id")
                            and type(sender) is int and sender > 0
                            and account.get("username", "").casefold() == owner_username):
                        owner_id = sender
                        state["owner_binding"] = {"username": owner_username, "id": owner_id}
                        save()
                    group = group_for(sender) if sender is not None else None
                    if callback:
                        try:
                            api("answerCallbackQuery", callback_query_id=callback["id"])
                        except TelegramError as error:
                            if error.args[0] != 400:
                                raise
                    if chat.get("type") == "private" and command and command[0].startswith("/"):
                        action = command[0].lower().removesuffix("@" + username)
                        name = action[1:]
                        known = name if name in COMMANDS or name in ADMIN_COMMANDS or name == "day" else "unknown"
                        if group is None:
                            audit("access_denied", scope="private", command=known)
                        else:
                            audit("command_started", command=known)
                    if chat.get("type") == "private" and command and group is not None:
                        chat_id = chat["id"]
                        action = command[0].lower().removesuffix("@" + username)
                        started = time.monotonic()
                        edit_id = message.get("message_id") if callback else None

                        def respond(body, *, keyboard=None):
                            send(chat_id, body, keyboard=keyboard, edit_id=edit_id)

                        if action == "/stop":
                            if chat_id in state["subscribers"]:
                                state["subscribers"].remove(chat_id)
                                save()
                            respond("Уведомления выключены.")
                        elif action == "/hub":
                            respond("Домашка МЭШ\n\nРасписание, домашка, замены и контрольные из МЭШ."
                                 "\n\nАвтор — Katsu",
                                 keyboard=inline_keyboard(HUB_ROWS))
                        elif action == "/schedule":
                            respond("Выбери день текущей недели.", keyboard=week_keyboard(today()))
                        elif action == "/day":
                            first = today()
                            monday = first - timedelta(days=first.weekday())
                            try:
                                selected = date.fromisoformat(command[1]) if len(command) == 2 else None
                            except ValueError:
                                selected = None
                            if selected is None or not monday <= selected <= monday + timedelta(days=6):
                                respond("Выбери день текущей недели.", keyboard=week_keyboard(first))
                            else:
                                snapshot = state["snapshot"]
                                error = mesh_errors.get("schedule")
                                reply = schedule_reply(snapshot, selected, selected, config, group,
                                                       schedule_job is not None and error is None)
                                respond(with_freshness(reply, (None, error, schedule_updated(snapshot))),
                                     keyboard=inline_keyboard(((("⬅️ Назад", "schedule"),),)))
                        elif action == "/help":
                            visible = {**COMMANDS, **ADMIN_COMMANDS} if sender in admins else COMMANDS
                            help_text = "\n".join(f"/{name} — {description}" for name, description in visible.items())
                            if sender in admins:
                                help_text += f"\n\n{OVERRIDE_USAGE}"
                            respond(help_text + "\n\nБот не видит имена учителей.")
                        elif action in ("/override", "/clear_override"):
                            if manage_override(chat_id, sender, action, command[1] if len(command) == 2 else ""):
                                next_publication = 0
                                notify()
                        elif action == "/replacements":
                            reply = "Последние замены\n\n" + replacements_text(state["history"], config, group)
                            respond(with_freshness(reply, (
                                None, mesh_errors.get("schedule"), schedule_updated(state["snapshot"]),
                            )))
                        elif action == "/dz":
                            first = today()
                            error = mesh_errors.get("homework")
                            reply = homework_reply(homework, first, first + timedelta(days=6),
                                                   config, group, homework_job is not None and error is None)
                            respond(with_freshness(reply, (None, error, homework[1] if homework else None)))
                        elif action == "/start":
                            if chat_id not in state["subscribers"]:
                                state["subscribers"].append(chat_id)
                                save()
                            respond("Уведомления включены. Сделано с любовью ❤️", keyboard={"remove_keyboard": True})
                        elif action in {"/tests", "/today", "/tomorrow"}:
                            first = today() + timedelta(days=action == "/tomorrow")
                            one_day = action in ("/today", "/tomorrow")
                            last = first if one_day else first + timedelta(days=TEST_LOOKAHEAD)
                            snapshot = state["snapshot"]
                            error = mesh_errors.get("schedule")
                            reply = schedule_reply(snapshot, first, last, config, group,
                                                   schedule_job is not None and error is None,
                                                   tests=action == "/tests")
                            sources = [("Расписание" if one_day else None, error, schedule_updated(snapshot))]
                            if one_day:
                                error = mesh_errors.get("homework")
                                homework_body = homework_reply(homework, first, last, config, group,
                                                               homework_job is not None and error is None)
                                reply += f"\n\n{homework_body}"
                                sources.append(("Домашние задания", error, homework[1] if homework else None))
                            respond(with_freshness(reply, *sources))
                        if action.startswith("/"):
                            audit("command_finished", command=known,
                                  duration_ms=round((time.monotonic() - started) * 1000))
                    state["offset"] = update["update_id"] + 1
                    save()
            except TelegramError as error:
                code = error.args[0]
                if code in (401, 409):
                    raise
                if update is None and code != polling_problem:
                    report_telegram(f"Telegram не отдаёт входящие сообщения: {code}.")
                    polling_problem = code
                if code == 403 and update is not None:
                    state["offset"] = update["update_id"] + 1
                    save()
                time.sleep(3)


    with ThreadPoolExecutor(max_workers=1) as worker:
        poll(worker)


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["--collect-logs"]:
            collect_logs()
        else:
            main()
    except TelegramError as error:
        explanation = {
            401: "Telegram не принял сохранённый токен бота",
            409: "Telegram сообщил о конфликте. Проверь, не запущен ли второй экземпляр бота",
        }.get(error.args[0], str(error))
        report_telegram(f"Telegram: {explanation}.")
        sys.exit(1)
    except KeyboardInterrupt:
        audit("stopped")
    except Exception as error:
        frames = traceback.extract_tb(error.__traceback__)
        audit("unexpected_error", error_type=type(error).__name__, location=[
            f"{Path(frame.filename).name}:{frame.lineno}" for frame in frames[-8:]
        ])
        print("Бот остановился. Место сбоя записано в журнал.", file=sys.stderr)
        sys.exit(1)
