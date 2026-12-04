import asyncio
import copy
import importlib.util
import json
import os
import subprocess
import unittest
from concurrent.futures import Future
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from socket import gaierror
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import telegram_homework as bot
from aiohttp import ClientConnectorError
from mosdiary.exceptions import APIConnectionException, APIHTTPException, TokenExpired

spec = importlib.util.spec_from_file_location("mesh", bot.SOURCE)
mesh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mesh)

DAY = bot.today() + timedelta(days=1)
TODAY = DAY - timedelta(days=1)
NOW = datetime.fromisoformat(f"{DAY}T08:00:00+03:00")
FINISH = f"{DAY}T10:15:00+03:00"
ROW = (str(DAY), "09:30", "Информатика", "101", "Первый учитель", False, False, FINISH, False)
SNAPSHOT = {"rows": [ROW], "last": str(DAY), "updated_at": NOW.isoformat()}
CONFIG = {
    "users": {"1": "1", "2": "2"},
    "mesh_group": "1",
    "groups": {"1": {}, "2": {"Информатика": {"room": "202"}}},
    "publication": {"chat_id": -100, "message_thread_id": 44},
    "public_access": True,
    "admins": [1],
    "overrides": {},
}


def assignment(day, name, text):
    return {"date": str(day), "subject_name": name, "homework": text}


class PresentationTests(unittest.TestCase):
    def test_buttons_route_to_existing_commands(self):
        markup = bot.inline_keyboard(bot.HUB_ROWS)
        actions = [item["callback_data"] for row in markup["inline_keyboard"] for item in row]
        self.assertEqual({bot.callback_command(action)[0] for action in actions},
                         {f"/{name}" for name in bot.COMMANDS.keys() - {"start", "stop", "hub"}})
        self.assertEqual(bot.callback_command("override"), [])

    def test_week_buttons_cover_monday_through_sunday(self):
        buttons = [button for row in bot.week_keyboard(DAY)["inline_keyboard"] for button in row]
        dates = [bot.callback_command(button["callback_data"])[1] for button in buttons[:-1]]
        monday = DAY - timedelta(days=DAY.weekday())
        self.assertEqual(dates, [str(monday + timedelta(days=offset)) for offset in range(7)])
        self.assertEqual(buttons[-1]["callback_data"], "hub")

    def test_headings_are_bold_and_homework_is_escaped(self):
        text, = bot.messages("Домашние задания на 25.11\n\n25.11\n• Алгебра — <задание>")
        self.assertIn("<b>Домашние задания на 25.11</b>", text)
        self.assertIn("<b>25.11</b>", text)
        self.assertIn("<b>• Алгебра</b> — &lt;задание&gt;", text)


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        self.config = copy.deepcopy(CONFIG)

    def test_five_minute_interval(self):
        self.assertEqual(bot.INTERVAL, 300)

    def test_fetch_covers_this_week_and_three_weeks_of_assessments(self):
        fetch_events = AsyncMock(return_value=[])
        client = Mock(get_schedule_events=fetch_events)
        self.assertEqual(asyncio.run(mesh.fetch_schedule(client, DAY)), [])
        ranges = [call.args for call in fetch_events.await_args_list]
        self.assertEqual(ranges[0][0], DAY - timedelta(days=DAY.weekday()))
        self.assertEqual(ranges[-1][1], DAY + timedelta(days=20))
        self.assertEqual(ranges[0][1] + timedelta(days=1), ranges[1][0])

    def test_legacy_rows_keep_their_meaning(self):
        self.assertEqual(bot.schedule_row(ROW[:6])[-3:], (False, "", None))
        self.assertEqual(bot.changes([ROW[:8]], [ROW], str(DAY), str(DAY), str(DAY)), ([], []))

    def test_room_change_is_visible_only_to_affected_group(self):
        changed = (*ROW[:3], "105", *ROW[4:])
        event = {"removed": [ROW], "added": [changed]}
        self.assertIn("кабинет 101 → 105", bot.notification_text(event, self.config, "1"))
        self.assertEqual(bot.notification_text(event, self.config, "2"), "")

    def test_move_cancellation_addition_and_removal(self):
        moved = (ROW[0], "10:30", *ROW[2:7], f"{DAY}T11:15:00+03:00", False)
        cancelled = (*ROW[:5], True, *ROW[6:])
        self.assertIn("время урока изменилось",
                      bot.notification_text({"removed": [ROW], "added": [moved]}, self.config, "1"))
        self.assertIn("урок отменён",
                      bot.notification_text({"removed": [ROW], "added": [cancelled]}, self.config, "1"))
        self.assertIn("Добавили", bot.notification_text({"removed": [], "added": [ROW]}, self.config, "1"))
        self.assertIn("Убрали", bot.notification_text({"removed": [ROW], "added": []}, self.config, "1"))

    def test_week_and_single_day_replies_keep_group_and_failure(self):
        reply = bot.schedule_reply(SNAPSHOT, DAY, DAY, self.config, "2")
        self.assertIn("202", reply)
        self.assertNotIn("09:30", reply)
        self.assertNotIn("10:15", reply)
        self.assertNotIn("101", reply)
        self.assertNotIn("Информатика", bot.schedule_reply(SNAPSHOT, TODAY, TODAY, self.config, "1"))
        rows = [assignment(TODAY, "Алгебра", "задача на сегодня"),
                assignment(DAY, "Алгебра", "задача на завтра"),
                assignment(DAY, "Информатика", "задание первой группы")]
        reply = bot.homework_reply((rows, NOW), DAY, DAY, self.config, "2")
        self.assertIn("задача на завтра", reply)
        self.assertNotIn("задача на сегодня", reply)
        self.assertNotIn("задание первой группы", reply)

    def test_freshness_footer_follows_all_sections_and_reports_only_failed_sources(self):
        body = "Расписание\n\nДомашние задания\nЗадача 5"
        self.assertEqual(bot.with_freshness(body, ("Расписание", None, NOW)), body)
        reply = bot.with_freshness(body, ("Расписание", 21, NOW), ("Домашние задания", None, NOW),
                                   now=NOW + timedelta(hours=2, minutes=15))
        self.assertTrue(reply.startswith(body + "\n\nРасписание."))
        self.assertIn("2 ч 15 мин назад", reply)
        self.assertTrue(reply.endswith(bot.describe_failure(21)))
        self.assertIn("со стороны сервера", reply)
        no_cache = bot.with_freshness(body, (None, 28, None), now=NOW)
        self.assertIn("Сохранённых данных нет. Сбой со стороны клиента.", no_cache)

    def test_legacy_schedule_has_date_without_invented_time(self):
        updated = bot.schedule_updated({"last": str(DAY + timedelta(days=14))})
        self.assertEqual(updated, DAY)
        reply = bot.with_freshness("Расписание", (None, 21, updated), now=NOW)
        self.assertIn(f"Сохранённые данные от {DAY:%d.%m.%Y}", reply)
        self.assertIn("Точное время неизвестно", reply)

    def test_override_is_limited_to_one_group_and_lesson(self):
        args = f"{DAY} 09:30 2 | Информатика"
        group, _, summary = bot.update_override(
            "/override", args + " | 205", SNAPSHOT, self.config, NOW)
        self.assertEqual(group, "2")
        self.assertIn("кабинет 202 → 205", summary)
        self.assertIn("205", bot.lesson_text(ROW, self.config, "2"))
        self.assertNotIn("Первый учитель", bot.lesson_text(ROW, self.config, "1"))
        restored = bot.update_override("/clear_override", args, SNAPSHOT, self.config, NOW)
        self.assertIn("кабинет 205 → 202", restored[2])
        self.assertEqual(self.config["overrides"], {})

    def test_reject_ambiguous_expired_or_unsupported_override(self):
        args = f"{DAY} 09:30 2 | Информатика | 205"
        with self.assertRaises(ValueError):
            bot.update_override("/override", args, {"rows": [ROW, ROW]}, self.config, NOW)
        with self.assertRaises(ValueError):
            bot.update_override("/override", args, SNAPSHOT, self.config, datetime.fromisoformat(FINISH))
        with self.assertRaises(ValueError):
            bot.update_override("/override", args.replace("Информатика", "Алгебра"), SNAPSHOT, self.config, NOW)
        self.assertEqual(self.config["overrides"], {})

    def test_old_manual_teacher_replacement_is_hidden(self):
        event = {"manual_group": "2", "manual_replacement": True, "manual_text": "Временная правка"}
        self.assertNotIn("Временная правка", bot.replacements_text([event], self.config, "2"))
        self.assertNotIn("Временная правка", bot.replacements_text([event], self.config, "1"))


class FailureTests(unittest.TestCase):
    def test_bot_retries_startup_after_telegram_connection_failure(self):
        identity = {"username": "test_homework_bot"}
        api = Mock(side_effect=[bot.TelegramError("сбой сети"), bot.TelegramError("сбой сети"), identity])
        with patch.object(bot.time, "sleep") as sleep, patch.object(bot, "report_telegram") as report:
            self.assertEqual(bot.telegram_identity(api), identity)
        self.assertEqual(api.call_count, 3)
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(report.call_count, 2)
        self.assertIn("восстановлено", report.call_args.args[0])

    def test_invalid_telegram_token_is_not_retried(self):
        with patch.object(bot.time, "sleep") as sleep:
            with self.assertRaises(bot.TelegramError):
                bot.telegram_identity(Mock(side_effect=bot.TelegramError(401)))
        sleep.assert_not_called()

    def test_client_service_limit_auth_and_dns_have_different_messages(self):
        failures = [
            (TokenExpired("fake"), 20),
            (APIHTTPException("fake", status_code=503), 21),
            (APIHTTPException("fake", status_code=429), 22),
            (APIHTTPException("fake", status_code=400), 26),
            (OSError("fake"), 27),
        ]
        dns = APIConnectionException("fake")
        dns.__cause__ = ClientConnectorError(None, gaierror())
        failures.append((dns, 28))
        for error, code in failures:
            with self.subTest(code=code):
                self.assertEqual(mesh.failure_code(error), code)
                failure = bot.mesh_failure(subprocess.CalledProcessError(code, ["fake"]))
                self.assertEqual(failure, code)
                self.assertNotIn("fake", bot.describe_failure(failure))


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.config = copy.deepcopy(CONFIG)
        self.state = {}
        self.calls = []

    def api(self, method, **fields):
        self.calls.append((method, fields))
        return {"message_id": len(self.calls)}

    def sync(self, rows, now=NOW, **kwargs):
        bot.sync_publications(self.api, self.state, lambda: None, self.config, rows, now, **kwargs)

    def test_publish_update_and_expire_after_restart(self):
        self.sync([ROW])
        self.assertEqual(self.calls[0][1]["message_thread_id"], 44)
        self.state = json.loads(json.dumps(self.state))
        self.sync([ROW])
        self.assertEqual(len(self.calls), 1)
        changed = (*ROW[:3], "105", *ROW[4:])
        self.sync([changed])
        self.assertIn("Группа 1 · кабинет 101 → 105", self.calls[1][1]["text"])
        self.sync([changed], datetime.fromisoformat(FINISH))
        deleted = [fields["message_id"] for method, fields in self.calls if method == "deleteMessage"]
        self.assertEqual(set(deleted), {1, 2})

    def test_outage_and_recovery_edit_the_same_card(self):
        self.sync([ROW])
        original = self.calls[0][1]["text"]
        self.sync([ROW], fresh=False, error=21, updated=NOW)
        self.sync([ROW], fresh=False, error=21, updated=NOW)
        self.assertEqual(len(self.calls), 2)
        action, fields = self.calls[1]
        self.assertEqual(action, "editMessageText")
        self.assertEqual(fields["message_id"], 1)
        self.assertEqual(fields["chat_id"], -100)
        self.assertTrue(fields["text"].startswith(original + "\n\n"))
        self.assertIn(f"{NOW:%d.%m.%Y}", fields["text"])
        self.assertTrue(fields["text"].endswith(bot.describe_failure(21)))
        self.state = json.loads(json.dumps(self.state))
        self.sync(None, fresh=False, error=28, updated=NOW)
        self.assertTrue(self.calls[2][1]["text"].endswith(bot.describe_failure(28)))
        self.sync([ROW])
        self.assertEqual(self.calls[3], ("editMessageText", {
            "chat_id": -100, "message_id": 1, "text": original,
        }))
        self.sync([ROW])
        self.assertEqual(len(self.calls), 4)

    def test_no_separate_message_on_outage_without_cards(self):
        self.sync([ROW], fresh=False, error=21, updated=NOW)
        self.assertEqual(self.calls, [])

    def test_footer_keeps_existing_change_notice(self):
        self.sync([ROW])
        changed = (*ROW[:3], "105", *ROW[4:])
        self.sync([changed])
        original = self.calls[1][1]["text"]
        self.sync([changed], fresh=False, error=21, updated=NOW)
        edit, fields = self.calls[-1]
        self.assertEqual(edit, "editMessageText")
        self.assertEqual(fields["message_id"], 2)
        self.assertTrue(fields["text"].startswith(original + "\n\n"))
        self.assertIn("кабинет 101 → 105", fields["text"])

    def test_override_updates_existing_card_during_outage(self):
        self.sync([ROW])
        bot.update_override("/override", f"{DAY} 09:30 2 | Информатика | 205",
                            SNAPSHOT, self.config, NOW)
        self.sync([ROW], fresh=False, error=28)
        self.assertEqual(len(self.calls), 2)
        self.assertIn("Группа 2 · кабинет 202 → 205", self.calls[-1][1]["text"])
        self.assertTrue(self.calls[-1][1]["text"].endswith(bot.describe_failure(28)))

    def test_legacy_standalone_status_is_removed(self):
        self.state["publication_status"] = {"-100/44": {"id": 500, "text": "Ошибка"}}
        self.sync(None, fresh=False, error=21)
        self.assertEqual(self.calls, [("deleteMessage", {"chat_id": -100, "message_id": 500})])
        self.assertEqual(self.state["publication_status"], {})


class HeadlessLoginTests(unittest.TestCase):
    def test_qr_is_readable_while_waiting_and_removed_after_login(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            qr_file = root / "mesh-login.png"
            session = root / "homework_session.json"

            async def confirm_login(expires):
                self.assertEqual(qr_file.read_bytes(), b"mock QR image")
                self.assertFalse(session.exists())
                return "test-access", "test-refresh"

            factory = MagicMock()
            client = factory.return_value.__aenter__.return_value
            client.start_qr_login = AsyncMock(return_value=(b"mock QR image", 120))
            client.wait_qr_login = AsyncMock(side_effect=confirm_login)
            with patch.multiple(mesh, local=root, session=session, fetch=AsyncMock(return_value=[])), \
                    patch.dict(os.environ, {"MESH_HEADLESS": "1"}), patch.object(mesh.webbrowser, "open") as browser:
                result = asyncio.run(mesh.fetch_after_qr(factory, True))
            self.assertEqual(result, [])
            self.assertEqual(json.loads(session.read_text()), ["test-access", "test-refresh"])
            self.assertFalse(qr_file.exists())
            browser.assert_not_called()


class BotFlowTests(unittest.TestCase):
    def test_successful_refresh_removes_saved_failure_and_footer(self):
        config = copy.deepcopy(CONFIG)
        config["publication"]["chat_id"] = None
        polls = 0
        messages = []

        class ImmediateWorker:
            def submit(self, operation):
                result = Future()
                result.set_result(operation())
                return result

        def fake_api(request, timeout):
            nonlocal polls
            method = request.full_url.rsplit("/", 1)[1]
            fields = json.loads(request.data)
            result = True
            if method == "getMe":
                result = {"username": "test_homework_bot"}
            elif method == "getUpdates":
                polls += 1
                if polls == 1:
                    result = []
                elif polls == 2:
                    result = [{"update_id": 1, "message": {"from": {"id": 1}, "text": "/tomorrow",
                               "chat": {"id": 1, "type": "private"}}}]
                else:
                    raise KeyboardInterrupt
            elif method == "sendMessage":
                messages.append(fields["text"])
            return BytesIO(json.dumps({"result": result}).encode())

        with TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "config").write_text(json.dumps(config))
            (root / "token").write_text("fake")
            (root / "state").write_text(json.dumps({
                "subscribers": [], "snapshot": SNAPSHOT, "offset": None, "history": [],
                "mesh_errors": {"schedule": 21, "homework": 28},
            }))
            with patch.multiple(bot, LOCAL=root, CONFIG=root / "config", STATE=root / "state",
                                TOKEN_CONFIG=root / "token", today=lambda: TODAY, refresh=lambda: [ROW],
                                refresh_homework=lambda: ([], NOW), urlopen=fake_api), \
                    patch.object(bot, "ThreadPoolExecutor") as executor:
                executor.return_value.__enter__.return_value = ImmediateWorker()
                with self.assertRaises(KeyboardInterrupt):
                    bot.main()
            self.assertEqual(json.loads((root / "state").read_text())["mesh_errors"], {})
        self.assertEqual(len(messages), 1)
        self.assertIn("Информатика", messages[0])
        self.assertNotIn("Последнее успешное обновление", messages[0])
        self.assertNotIn("Сбой со стороны", messages[0])

    def test_commands_and_permissions_with_slow_mesh(self):
        config = copy.deepcopy(CONFIG)
        config["publication"]["chat_id"] = None
        config["public_access"] = False
        calls = []
        allow_fetch = Event()
        fetch_started = Event()
        polled = 0

        def slow_schedule():
            fetch_started.set()
            if not allow_fetch.wait(3):
                raise RuntimeError("The command loop waited for МЭШ")
            return [ROW]

        def fake_api(request, timeout):
            nonlocal polled
            method = request.full_url.rsplit("/", 1)[1]
            fields = json.loads(request.data)
            calls.append((method, fields))
            if method == "getMe":
                result = {"username": "test_homework_bot"}
            elif method == "getUpdates":
                polled += 1
                if polled > 1:
                    raise KeyboardInterrupt
                self.assertTrue(fetch_started.wait(2))
                result = [
                    {"update_id": i, "message": {"from": {"id": user}, "text": text,
                     "chat": {"id": user, "type": "private"}}}
                    for i, (user, text) in enumerate([
                        (1, "/today"), (1, "/tomorrow"), (3, "/tomorrow"),
                        (2, f"/override {DAY} 09:30 2 | Информатика | 205"),
                        (1, f"/override {DAY} 09:30 2 | Информатика | 207"),
                        (2, "/tomorrow"),
                    ], start=1)
                ]
                result += [
                    {"update_id": 7, "message": {"from": {"id": 1}, "text": "/hub",
                     "chat": {"id": 1, "type": "private"}}},
                    {"update_id": 8, "callback_query": {"id": "safe-test", "from": {"id": 1},
                     "data": "schedule", "message": {"message_id": 55, "chat": {"id": 1, "type": "private"}}}},
                ]
            else:
                result = True
                if method == "sendMessage" and "207" in fields["text"] and fields["chat_id"] == 2:
                    allow_fetch.set()
            return BytesIO(json.dumps({"result": result}).encode())

        with TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "config").write_text(json.dumps(config))
            (root / "token").write_text("fake")
            (root / "state").write_text(json.dumps({
                "subscribers": [], "snapshot": SNAPSHOT, "offset": None, "history": [],
                "mesh_errors": {"schedule": 21},
            }))
            homework = [assignment(TODAY, "Алгебра", "задача на сегодня"),
                        assignment(DAY, "Алгебра", "задача на завтра")]
            (root / "homework.json").write_text(json.dumps(homework))
            timestamp = (NOW - timedelta(days=1)).timestamp()
            os.utime(root / "homework.json", (timestamp, timestamp))
            with patch.multiple(bot, LOCAL=root, CONFIG=root / "config", STATE=root / "state",
                                TOKEN_CONFIG=root / "token", today=lambda: TODAY,
                                refresh=slow_schedule, refresh_homework=lambda: (homework, NOW),
                                urlopen=fake_api):
                with self.assertRaises(KeyboardInterrupt):
                    bot.main()
            persisted = json.loads((root / "state").read_text())
        self.assertEqual(persisted["offset"], 9)
        self.assertEqual(next(iter(persisted["overrides"].values()))["room"], "207")
        sent = [fields for method, fields in calls if method == "sendMessage"]
        self.assertEqual([message["chat_id"] for message in sent], [1, 1, 2, 1, 2, 1])
        self.assertIn("задача на сегодня", sent[0]["text"])
        self.assertNotIn("задача на завтра", sent[0]["text"])
        self.assertIn("задача на завтра", sent[1]["text"])
        self.assertTrue(sent[1]["text"].endswith(bot.describe_failure(21)))
        self.assertLess(sent[1]["text"].index("задача на завтра"),
                        sent[1]["text"].index("Последнее успешное обновление"))
        self.assertIn("только администратору", sent[2]["text"])
        self.assertIn("207", sent[4]["text"])
        self.assertIn("Автор — Katsu", sent[5]["text"])
        self.assertIn("inline_keyboard", sent[5]["reply_markup"])
        self.assertIn("Домашка МЭШ", sent[5]["text"])
        edit, = [fields for method, fields in calls if method == "editMessageText"]
        self.assertEqual(edit["message_id"], 55)
        self.assertIn("Выбери день", edit["text"])
        self.assertTrue(any(method == "answerCallbackQuery" for method, _ in calls))
        global_menu, admin_menu = [fields for method, fields in calls if method == "setMyCommands"]
        for menu in (global_menu, admin_menu):
            self.assertEqual([command["command"] for command in menu["commands"]], ["start", "stop", "hub"])


if __name__ == "__main__":
    unittest.main()
