import asyncio
import json
import os
import sys
import time
import webbrowser
from datetime import datetime, timedelta
from pathlib import Path
from socket import gaierror
from tempfile import TemporaryDirectory
from uuid import UUID
from zoneinfo import ZoneInfo

from aiohttp import ClientConnectorError, ClientSSLError
from mosdiary import MOSDiaryClient
from mosdiary.enums import ScheduleEventType
from mosdiary.exceptions import (
    APIConnectionException, APIException, APIHTTPException, APITimeoutException,
    AuthenticationException, InvalidResponseException, LoginException, TokenExpired,
)

if sys.platform == "darwin":
    default_data = Path.home() / "Library/Application Support"
elif sys.platform == "win32":
    default_data = Path(os.environ["LOCALAPPDATA"])
else:
    default_data = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share"))
local = Path(os.environ.get("MESH_DATA_DIR", default_data / "mesh-sync")).expanduser()
session = local / "homework_session.json"

def save(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)

def moscow_time(value):
    zone = ZoneInfo("Europe/Moscow")
    return value.astimezone(zone) if value.tzinfo is not None else value.replace(tzinfo=zone)


def schedule_rows(events):
    rows = []
    for event in events:
        start = moscow_time(event.start_at)
        rows.append({
            "date": start.date().isoformat(),
            "time": start.strftime("%H:%M"),
            "finish": moscow_time(event.finish_at).isoformat(),
            "subject": event.subject_name,
            "room": event.room_number or event.room_name,
            "cancelled": event.is_cancelled,
            "replaced": event.is_replaced,
            "assessment": event.course_lesson_type == "THEMATIC_TEST",
        })
    return rows

async def fetch_schedule(client, today):
    first = today - timedelta(days=today.weekday())
    last = today + timedelta(days=20)
    events = []
    while first <= last:
        end = min(first + timedelta(days=13), last)
        events.extend(await client.get_schedule_events(
            first, end, source_types=[ScheduleEventType.LESSON],
        ))
        first = end + timedelta(days=1)
    return schedule_rows(events)


async def fetch(client, schedule):
    today = datetime.now(ZoneInfo("Europe/Moscow")).date()
    if schedule:
        return await fetch_schedule(client, today)
    items = await client.get_homework(today, today + timedelta(days=14))
    return [item.model_dump(mode="json", include={"date", "subject_name", "homework"}) for item in items]

class ScheduleClient(MOSDiaryClient):
    _family_profile = None

    async def get_schedule_events(self, *args, **kwargs):
        if self.id is None:
            await self.get_family_info()
        if self.uid is None:
            try:
                await self.get_base_info()
            except TokenExpired:
                profile = self._family_profile
                if not isinstance(profile, dict) or profile.get("id") != self.id:
                    raise
                person_id = profile.get("person_id")
                if not isinstance(person_id, str):
                    raise
                try:
                    uid = UUID(person_id)
                except ValueError:
                    uid = None
                if uid is None:
                    raise
                self.uid = str(uid)
                print("МЭШ: для расписания использую ID из профиля дневника.", file=sys.stderr, flush=True)
        return await super().get_schedule_events(*args, **kwargs)

    async def _send_request(self, method, endpoint, *args, **kwargs):
        try:
            result = await super()._send_request(method, endpoint, *args, **kwargs)
            if endpoint == "family/web/v1/profile":
                self._family_profile = result.get("profile")
            return result
        except (APIHTTPException, AuthenticationException) as error:
            stages = {
                "family/web/v1/profile": "профиль ученика",
                "https://school.mos.ru/v1/oauth/userinfo": "профиль для расписания",
                "eventcalendar/v1/api/events": "события расписания",
                "https://school.mos.ru/v3/token/refresh": "продление токена",
            }
            stage = stages.get(endpoint)
            if stage:
                status = getattr(error, "status_code", None)
                detail = f"HTTP {status}" if status is not None else type(error).__name__
                print(f"МЭШ: {stage} — {detail}.", file=sys.stderr, flush=True)
            raise


class SessionRenewalRejected(Exception):
    pass


async def fetch_with_session(client, schedule):
    try:
        return await fetch(client, schedule)
    except TokenExpired:
        try:
            refreshed = await client.refresh_session()
        except AuthenticationException as error:
            raise SessionRenewalRejected from error
        except APIHTTPException as error:
            if error.status_code in (401, 403):
                raise SessionRenewalRejected from error
            raise
        save(session, refreshed)
        (local / "mesh-qr-attempt").unlink(missing_ok=True)
        print("Сессия МЭШ продлена автоматически.", file=sys.stderr, flush=True)
        return await fetch(client, schedule)


async def fetch_after_qr(client_class, schedule):
    attempt = local / "mesh-qr-attempt"
    try:
        last_attempt = attempt.stat().st_mtime
    except FileNotFoundError:
        last_attempt = 0
    if time.time() - last_attempt < 300:
        raise SessionRenewalRejected

    attempt.touch()
    async with client_class() as client:
        qr, expires = await client.start_qr_login(return_type="qr")
        with TemporaryDirectory(dir=local) as directory:
            picture = Path(directory) / "mesh-login.png"
            picture.write_bytes(qr)
            headless = os.environ.get("MESH_HEADLESS") == "1"
            if headless:
                picture = picture.replace(local / "mesh-login.png")
                print("МЭШ: QR готов. Скопируйте mesh-login.png из каталога данных по SSH.",
                      file=sys.stderr, flush=True)
            elif webbrowser.open(picture.as_uri()):
                print("МЭШ: открыл QR в браузере. Отсканируйте его для входа.", file=sys.stderr, flush=True)
            else:
                print(f"МЭШ: откройте QR вручную: {picture}", file=sys.stderr, flush=True)
            try:
                async with asyncio.timeout(120 if headless else None):
                    access, refresh = await client.wait_qr_login(expires)
            except TimeoutError as error:
                raise LoginException("Время ожидания подтверждения QR истекло") from error
            finally:
                if headless:
                    picture.unlink(missing_ok=True)
        save(session, [access, refresh])
        attempt.unlink(missing_ok=True)
        return await fetch(client, schedule)


async def main(schedule=False):
    local.mkdir(mode=0o700, parents=True, exist_ok=True)
    client_class = ScheduleClient if schedule else MOSDiaryClient
    data = None
    if session.exists():
        settings = json.loads(session.read_text(encoding="utf-8"))
        try:
            async with client_class(aupd_token=settings[0], aupd_refresh_token=settings[1]) as client:
                data = await fetch_with_session(client, schedule)
        except SessionRenewalRejected:
            pass
    if data is None:
        data = await fetch_after_qr(client_class, schedule)
    filename = "schedule.json" if schedule else "homework.json"
    label = "Уроков получено" if schedule else "Домашних заданий получено"
    save(local / filename, data)
    print(f"{label}: {len(data)}", flush=True)

def failure_code(error):
    # The Telegram process reads only the exit code. Exception details can contain account data.
    if isinstance(error, SessionRenewalRejected):
        return 30
    if isinstance(error, APIHTTPException):
        if error.status_code == 403:
            return 31
        if error.status_code == 401:
            return 20
        if error.status_code == 429:
            return 22
        if 500 <= error.status_code < 600:
            return 21
        return 26
    if isinstance(error, (AuthenticationException, LoginException)):
        return 20
    if isinstance(error, APITimeoutException):
        return 24
    if isinstance(error, APIConnectionException):
        cause = error.__cause__
        if isinstance(cause, ClientConnectorError) and isinstance(cause.os_error, gaierror):
            return 28
        if isinstance(cause, ClientSSLError):
            return 29
        return 23
    if isinstance(error, InvalidResponseException):
        return 25
    if isinstance(error, APIException):
        return 23
    return 27


if __name__ == "__main__":
    try:
        asyncio.run(main(schedule="--schedule" in sys.argv[1:]))
    except Exception as error:
        print(f"Ошибка МЭШ: {type(error).__name__}", file=sys.stderr, flush=True)
        raise SystemExit(failure_code(error)) from None
