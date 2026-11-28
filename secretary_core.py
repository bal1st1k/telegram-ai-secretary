"""Хранилище, ограничения запросов и переключение моделей. Без Telegram-сессии."""
import asyncio
import json
import math
import re
import secrets
import sqlite3
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class StaleRequest(Exception):
    """Запрос отменён владельцем или заменён новыми сообщениями."""


class AIUnavailable(Exception):
    pass


class StateStore:
    def __init__(self, path):
        self.path = Path(path)
        self.db = sqlite3.connect(str(path), timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=10000")
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS chats(
                id INTEGER PRIMARY KEY, label TEXT NOT NULL DEFAULT '',
                mode TEXT NOT NULL DEFAULT 'default', mute_until REAL NOT NULL DEFAULT 0,
                eligible INTEGER NOT NULL DEFAULT 0,
                memory TEXT NOT NULL DEFAULT '', memory_cleared_at REAL NOT NULL DEFAULT 0,
                greeted_at REAL NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS models(
                name TEXT PRIMARY KEY, until REAL NOT NULL DEFAULT 0,
                failures INTEGER NOT NULL DEFAULT 0, reason TEXT NOT NULL DEFAULT '');
            CREATE TABLE IF NOT EXISTS counters(name TEXT PRIMARY KEY, value REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS attempts(
                id INTEGER PRIMARY KEY AUTOINCREMENT, stamp REAL NOT NULL,
                chat_id INTEGER NOT NULL, model TEXT NOT NULL, seconds REAL NOT NULL DEFAULT 0,
                ok INTEGER NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '',
                input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0,
                thought_tokens INTEGER NOT NULL DEFAULT 0, total_tokens INTEGER NOT NULL DEFAULT 0);
            CREATE INDEX IF NOT EXISTS attempts_stamp ON attempts(stamp);
            CREATE TABLE IF NOT EXISTS model_totals(
                model TEXT PRIMARY KEY, attempts INTEGER NOT NULL DEFAULT 0,
                successes INTEGER NOT NULL DEFAULT 0, seconds REAL NOT NULL DEFAULT 0,
                input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0,
                thought_tokens INTEGER NOT NULL DEFAULT 0, total_tokens INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS notes(
                chat_id INTEGER NOT NULL, batch_key TEXT NOT NULL, note TEXT NOT NULL,
                created REAL NOT NULL, delivered INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(chat_id,batch_key));
            CREATE TABLE IF NOT EXISTS transcripts(
                chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL, text TEXT NOT NULL,
                created REAL NOT NULL, PRIMARY KEY(chat_id,message_id));
            CREATE TABLE IF NOT EXISTS sent_messages(
                chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
                PRIMARY KEY(chat_id,message_id));
            CREATE TABLE IF NOT EXISTS inbox(
                chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
                preview TEXT NOT NULL, received REAL NOT NULL, updated REAL NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending', reason TEXT NOT NULL DEFAULT '',
                PRIMARY KEY(chat_id,message_id));
            CREATE INDEX IF NOT EXISTS inbox_updated ON inbox(updated);
            CREATE TABLE IF NOT EXISTS digest_jobs(
                day TEXT PRIMARY KEY, since REAL NOT NULL, until REAL NOT NULL,
                complete INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS digest_pages(
                day TEXT NOT NULL, page INTEGER NOT NULL, body TEXT NOT NULL,
                random_id INTEGER NOT NULL, sent INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(day,page));
        ''')
        self.db.commit()

    def close(self):
        self.db.close()

    def remember_sent(self, chat_id, message_id):
        with self.db:
            self.db.execute('INSERT OR IGNORE INTO sent_messages VALUES(?,?)', (chat_id, message_id))

    def was_sent(self, chat_id, message_id):
        return self.db.execute('SELECT 1 FROM sent_messages WHERE chat_id=? AND message_id=?',
                               (chat_id, message_id)).fetchone() is not None

    def get(self, key, default=None):
        row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, key, value):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)",
                            (key, json.dumps(value, ensure_ascii=False)))

    def chat(self, chat_id):
        row = self.db.execute("SELECT * FROM chats WHERE id=?", (chat_id,)).fetchone()
        if row:
            return dict(row)
        return dict(id=chat_id, label=str(chat_id), mode="default", mute_until=0, eligible=0,
                    memory="", memory_cleared_at=0, greeted_at=0)

    def update_chat(self, chat_id, **values):
        allowed = {"label", "mode", "mute_until", "memory", "memory_cleared_at", "greeted_at", "eligible"}
        if not values or not values.keys() <= allowed:
            raise ValueError("Неверные поля настроек чата")
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO chats(id) VALUES(?)", (chat_id,))
            names = list(values)
            self.db.execute("UPDATE chats SET " + ",".join(name + "=?" for name in names)
                            + " WHERE id=?", [values[name] for name in names] + [chat_id])

    def clear_memory(self, chat_id):
        with self.db:
            self.update_chat(chat_id, memory="", memory_cleared_at=time.time())
            self.db.execute("DELETE FROM transcripts WHERE chat_id=?", (chat_id,))

    def chats(self):
        return [dict(r) for r in self.db.execute("SELECT * FROM chats ORDER BY id")]

    def bump(self, name, count=1):
        with self.db:
            self.db.execute("INSERT INTO counters VALUES(?,?) ON CONFLICT(name) "
                            "DO UPDATE SET value=value+excluded.value", (name, count))

    def counters(self):
        return {r[0]: r[1] for r in self.db.execute("SELECT name,value FROM counters")}

    def model(self, name):
        r = self.db.execute("SELECT * FROM models WHERE name=?", (name,)).fetchone()
        return dict(r) if r else dict(name=name, until=0, failures=0, reason="")

    def model_failure(self, name, seconds, reason):
        previous = self.model(name)
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO models VALUES(?,?,?,?)",
                            (name, time.time() + seconds, previous['failures'] + 1, reason))

    def model_success(self, name):
        with self.db:
            self.db.execute("DELETE FROM models WHERE name=?", (name,))

    def reset_models(self):
        with self.db:
            self.db.execute("DELETE FROM models")
        self.set("auth_until", 0)

    def begin_attempt(self, chat_id, model):
        with self.db:
            result = self.db.execute("INSERT INTO attempts(stamp,chat_id,model) VALUES(?,?,?)",
                                     (time.time(), chat_id, model))
            self.db.execute("INSERT INTO model_totals(model,attempts) VALUES(?,1) "
                            "ON CONFLICT(model) DO UPDATE SET attempts=attempts+1", (model,))
        return result.lastrowid

    def finish_attempt(self, attempt_id, ok, seconds, error="", usage=None):
        usage = usage or {}
        counts = [max(0, int(usage.get(k, 0) or 0)) for k in
                  ("input_tokens", "output_tokens", "thought_tokens", "total_tokens")]
        with self.db:
            row = self.db.execute("SELECT model FROM attempts WHERE id=?", (attempt_id,)).fetchone()
            self.db.execute("UPDATE attempts SET ok=?,seconds=?,error=?,input_tokens=?,"
                            "output_tokens=?,thought_tokens=?,total_tokens=? WHERE id=?",
                            [int(ok), seconds, error, *counts, attempt_id])
            if row:
                self.db.execute("UPDATE model_totals SET successes=successes+?,seconds=seconds+?,"
                                "input_tokens=input_tokens+?,output_tokens=output_tokens+?,"
                                "thought_tokens=thought_tokens+?,total_tokens=total_tokens+? WHERE model=?",
                                [int(ok), seconds, *counts, row[0]])

    def recent_attempts(self, since):
        return self.db.execute("SELECT stamp,chat_id FROM attempts WHERE stamp>=? ORDER BY stamp",
                               (since,)).fetchall()

    def model_totals(self):
        return [dict(r) for r in self.db.execute("SELECT * FROM model_totals ORDER BY attempts DESC")]

    def errors(self, limit=10):
        return [dict(r) for r in self.db.execute("SELECT stamp,model,error FROM attempts "
                "WHERE error!='' ORDER BY id DESC LIMIT ?", (limit,))]

    def save_transcripts(self, chat_id, items):
        with self.db:
            self.db.executemany("INSERT OR REPLACE INTO transcripts VALUES(?,?,?,?)",
                [(chat_id, item['message_id'], item['text'], time.time()) for item in items])

    def transcript(self, chat_id, message_id):
        r = self.db.execute("SELECT text FROM transcripts WHERE chat_id=? AND message_id=?",
                            (chat_id, message_id)).fetchone()
        return r[0] if r else ""

    def note(self, chat_id, key, text):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO notes VALUES(?,?,?,?,0)",
                            (chat_id, key, text, time.time()))
        return dict(self.db.execute("SELECT * FROM notes WHERE chat_id=? AND batch_key=?",
                                    (chat_id, key)).fetchone())

    def deliver_note(self, chat_id, key):
        with self.db:
            self.db.execute("UPDATE notes SET delivered=1 WHERE chat_id=? AND batch_key=?",
                            (chat_id, key))

    def capture_message(self, chat_id, message):
        """Сохраняем короткий текст, но не сами медиа; повтор события не создаёт копию."""
        preview = (message.raw_text or '').strip()
        media = ('[Голосовое] ' if getattr(message, 'voice', False) else
                 '[Фото] ' if getattr(message, 'photo', False) else
                 '[Вложение] ' if getattr(message, 'media', None) else '')
        now = time.time()
        with self.db:
            result = self.db.execute('INSERT OR IGNORE INTO inbox '
                '(chat_id,message_id,preview,received,updated) VALUES(?,?,?,?,?)',
                (chat_id, message.id, (media+preview)[:600] or '[Без текста]', now, now))
        return bool(result.rowcount)

    def mark_messages(self, chat_id, ids, status, reason=''):
        if status not in ('answered', 'handled', 'missed', 'reviewed'):
            raise ValueError('Неверный статус сообщения.')
        with self.db:
            self.db.executemany('UPDATE inbox SET status=?,reason=?,updated=? '
                "WHERE chat_id=? AND message_id=? AND status NOT IN ('answered','reviewed') "
                'AND (status!=? OR reason!=?)',
                [(status, reason, time.time(), chat_id, mid, status, reason) for mid in ids])

    def review_chat(self, chat_id, before_id=None):
        with self.db:
            self.db.execute("UPDATE inbox SET status='reviewed' WHERE chat_id=? "
                "AND status IN ('pending','missed') AND (? IS NULL OR message_id<?)",
                (chat_id, before_id, before_id))

    def recover_inbox(self):
        with self.db:
            self.db.execute("UPDATE inbox SET status='missed',reason='restart',updated=? "
                            "WHERE status='pending'", (time.time(),))

    def missed(self, since=0, until=None, limit=None):
        query = "SELECT * FROM inbox WHERE status='missed' AND updated>? AND updated<=? ORDER BY updated"
        values = [since, time.time() if until is None else until]
        if limit is not None:
            query = query.replace('ORDER BY updated', 'ORDER BY updated DESC')+' LIMIT ?'
            values.append(limit)
        return [dict(r) for r in self.db.execute(query, values)]

    def clear_missed(self):
        with self.db:
            return self.db.execute("UPDATE inbox SET status='reviewed' WHERE status='missed'").rowcount

    def report_notes(self, since, until):
        return [dict(r) for r in self.db.execute(
            'SELECT * FROM notes WHERE created>? AND created<=? ORDER BY created', (since, until))]

    def pending_digest(self):
        row = self.db.execute('SELECT * FROM digest_jobs WHERE complete=0 ORDER BY until LIMIT 1').fetchone()
        return dict(row) if row else None

    def create_digest(self, day, since, until, pages):
        with self.db:
            result = self.db.execute('INSERT OR IGNORE INTO digest_jobs VALUES(?,?,?,0)', (day, since, until))
            if result.rowcount:
                self.db.executemany('INSERT INTO digest_pages VALUES(?,?,?,?,0)',
                    [(day, i, body, secrets.randbits(63) or 1) for i, body in enumerate(pages)])

    def digest_pages(self, day):
        return [dict(r) for r in self.db.execute(
            'SELECT * FROM digest_pages WHERE day=? AND sent=0 ORDER BY page', (day,))]

    def sent_digest_page(self, day, page):
        with self.db:
            self.db.execute('UPDATE digest_pages SET sent=1 WHERE day=? AND page=?', (day, page))

    def finish_digest(self, job):
        if self.digest_pages(job['day']):
            return False
        values = {'digest_cursor': max(self.get('digest_cursor', 0), job['until']),
                  'digest_last_day': max(self.get('digest_last_day', ''), job['day'])}
        with self.db:
            self.db.execute('UPDATE digest_jobs SET complete=1 WHERE day=?', (job['day'],))
            self.db.executemany('INSERT OR REPLACE INTO settings VALUES(?,?)',
                                [(key, json.dumps(value)) for key, value in values.items()])
        return True

    def prune(self):
        with self.db:
            self.db.execute("DELETE FROM attempts WHERE stamp<?", (time.time()-30*86400,))
            self.db.execute("DELETE FROM transcripts WHERE created<?", (time.time()-30*86400,))
            self.db.execute("DELETE FROM inbox WHERE received<?", (time.time()-30*86400,))
            self.db.execute('DELETE FROM digest_pages WHERE day IN '
                            '(SELECT day FROM digest_jobs WHERE complete=1 AND until<?)',
                            (time.time()-30*86400,))
            self.db.execute('DELETE FROM digest_jobs WHERE complete=1 AND until<?', (time.time()-30*86400,))


SCHEDULE_DEFAULTS = dict(timezone='Europe/Kyiv', quiet_enabled=False,
                         quiet_start='23:00', quiet_end='08:00',
                         digest_enabled=False, digest_time='09:00')


def clock_minutes(value):
    if not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', value):
        raise ValueError('Время указывай как ЧЧ:ММ, например 23:00 или 08:30.')
    hour, minute = map(int, value.split(':'))
    return hour*60+minute


class Schedule:
    def __init__(self, store):
        self.store = store
        self.zone()  # На Windows необходим tzdata из requirements.txt.

    def settings(self):
        return {**SCHEDULE_DEFAULTS, **self.store.get('schedule', {})}

    def zone(self, name=None):
        name = name or self.settings()['timezone']
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError('Не найден часовой пояс. Пример: Europe/Kyiv, Europe/Warsaw, UTC. '
                             'Если правильное имя не принимается, запусти install.bat для установки tzdata.') from None

    def update(self, **values):
        settings = {**self.settings(), **values}
        if not values.keys() <= SCHEDULE_DEFAULTS.keys():
            raise ValueError('Неизвестная настройка расписания.')
        self.zone(settings['timezone'])
        for key in ('quiet_start', 'quiet_end', 'digest_time'):
            clock_minutes(settings[key])
        if settings['quiet_start'] == settings['quiet_end']:
            raise ValueError('Начало и конец тихих часов должны отличаться.')
        self.store.set('schedule', settings)

    def local(self, stamp=None):
        return datetime.fromtimestamp(time.time() if stamp is None else stamp, self.zone())

    def quiet(self, stamp=None):
        settings = self.settings()
        if not settings['quiet_enabled']:
            return False
        local = self.local(stamp)
        minute = local.hour*60+local.minute
        start, end = clock_minutes(settings['quiet_start']), clock_minutes(settings['quiet_end'])
        return start <= minute < end if start < end else minute >= start or minute < end

    def due_day(self, stamp=None):
        settings = self.settings()
        if not settings['digest_enabled']:
            return None
        local = self.local(stamp)
        minute = clock_minutes(settings['digest_time'])
        day = local.date() if local.hour*60+local.minute >= minute else local.date()-timedelta(days=1)
        slot = datetime(day.year, day.month, day.day, minute//60, minute%60, tzinfo=self.zone())
        if slot.timestamp() < self.store.get('digest_enabled_at', float('inf')):
            return None
        # Один календарный день, даже при повторном часе во время перевода часов.
        return day.isoformat() if day.isoformat() > self.store.get('digest_last_day', '') else None


class RequestGate:
    """Общий скользящий лимит; каждый реальный вызов, включая повторы, занимает слот."""
    def __init__(self, store, rpm=6, per_chat=6, window=60, max_wait=300):
        self.rpm, self.per_chat = max(1, rpm), max(1, per_chat)
        self.window, self.max_wait = window, max_wait
        self.calls = deque((float(r[0]), r[1]) for r in store.recent_attempts(time.time()-window))
        self.lock = asyncio.Lock()

    async def acquire(self, chat_id, current=lambda: True):
        started = time.monotonic()
        # asyncio.Lock обслуживает ожидающих по очереди.
        async with self.lock:
            while True:
                if not current():
                    raise StaleRequest()
                if time.monotonic()-started > self.max_wait:
                    raise AIUnavailable("Очередь запросов занята. Попробуйте позже.")
                now = time.time()
                while self.calls and self.calls[0][0] <= now-self.window:
                    self.calls.popleft()
                own = [stamp for stamp, cid in self.calls if cid == chat_id]
                waits = []
                if len(self.calls) >= self.rpm:
                    waits.append(self.calls[0][0]+self.window-now)
                if len(own) >= self.per_chat:
                    waits.append(own[0]+self.window-now)
                if not waits:
                    self.calls.append((now, chat_id))
                    return
                await asyncio.sleep(min(1, max(0.01, max(waits))))


def retry_after(exc):
    response = getattr(exc, "response", None)
    value = getattr(response, "headers", {}).get("retry-after", "") if response else ""
    raw = getattr(exc, "response_json", {}) or {}
    if not isinstance(raw, dict):
        raw = {}
    details = raw.get("error", raw).get("details", [])
    for detail in details:
        if isinstance(detail, dict) and "retryDelay" in detail:
            value = detail["retryDelay"]
    if isinstance(value, dict):
        value = value.get("seconds", 0)
    try:
        return min(86400, max(0, float(str(value).rstrip("s"))))
    except (ValueError, TypeError):
        return 0


def response_usage(result):
    usage = getattr(result, "usage_metadata", None)
    return {key: getattr(usage, attr, 0) or 0 for key, attr in (
        ("input_tokens", "prompt_token_count"), ("output_tokens", "candidates_token_count"),
        ("thought_tokens", "thoughts_token_count"), ("total_tokens", "total_token_count"))}


@dataclass
class Generated:
    data: dict
    model: str
    seconds: float
    usage: dict


class ModelRouter:
    def __init__(self, ai, store, models, gate, logger, timeout=35):
        self.ai, self.store, self.models = ai, store, list(dict.fromkeys(models))
        self.gate, self.log, self.timeout = gate, logger, timeout
        self.model_locks = {m: asyncio.Lock() for m in self.models}

    async def generate(self, payload, config, chat_id, validator, current=lambda: True):
        if self.store.get("auth_until", 0) > time.time():
            raise AIUnavailable("Временно нет доступа к ИИ. Владелец должен проверить ключ API.")
        preferred = self.store.get("preferred_model", "auto")
        order = self.models[:]
        if preferred in order:
            order.remove(preferred)
            order.insert(0, preferred)
        previous = None
        for index, model in enumerate(order):
            if not current():
                raise StaleRequest()
            if self.store.model(model)['until'] > time.time():
                continue
            async with self.model_locks[model]:
                if self.store.model(model)['until'] > time.time():
                    continue
                for attempt in range(2):
                    await self.gate.acquire(chat_id, current)
                    if self.store.get("auth_until", 0) > time.time():
                        raise AIUnavailable("Нет доступа к ИИ. Проверьте ключ API.")
                    if previous != model and (previous is not None or index > 0):
                        self.store.bump("switches")
                    previous = model
                    attempt_id = self.store.begin_attempt(chat_id, model)
                    started = time.monotonic()
                    usage = {}
                    try:
                        result = await asyncio.wait_for(self.ai.models.generate_content(
                            model=model, contents=payload, config=config), timeout=self.timeout)
                        usage = response_usage(result)
                        data = validator(result.text or "")
                    except asyncio.CancelledError:
                        self.store.finish_attempt(attempt_id, False, time.monotonic()-started,
                                                  "cancelled", usage)
                        raise
                    except Exception as exc:
                        code = getattr(exc, "code", None)
                        reason = f"HTTP {code}" if code else type(exc).__name__
                        self.store.finish_attempt(attempt_id, False, time.monotonic()-started, reason, usage)
                        self.log.warning("Gemini %s: %s", model, reason)
                        if code in (401, 403):
                            self.store.set("auth_until", time.time()+300)
                            raise AIUnavailable("Нет доступа к ИИ. Владелец должен проверить ключ и права API.") from None
                        failure_count = self.store.model(model)['failures']
                        delay = min(600, 30 * 2**min(failure_count, 4))
                        if code == 429:
                            delay = max(60, delay, retry_after(exc))
                        elif code in (400, 404):
                            delay = 600
                        elif attempt == 0 and (code in (500, 502, 503, 504)
                                               or isinstance(exc, (ValueError, TimeoutError))):
                            await asyncio.sleep(1)
                            continue
                        self.store.model_failure(model, delay, reason)
                        self.log.info("%s пропускается %s сек.", model, math.ceil(delay), extra={"kind": "model"})
                        break
                    else:
                        seconds = time.monotonic()-started
                        self.store.finish_attempt(attempt_id, True, seconds, usage=usage)
                        self.store.model_success(model)
                        return Generated(data, model, seconds, usage)
        waits = [max(0, self.store.model(m)['until']-time.time()) for m in order]
        nearest = math.ceil(min(waits)) if waits else 0
        raise AIUnavailable(f"Модели временно недоступны. Попробуйте примерно через {max(1, nearest)} сек.")


def parse_duration(value):
    match = re.fullmatch(r"([1-9]\d*)(s|m|h|d|с|м|ч|д)", value.lower())
    if not match:
        raise ValueError("Укажи время: 30m, 2h или 1d.")
    factor = dict(s=1, m=60, h=3600, d=86400, с=1, м=60, ч=3600, д=86400)[match[2]]
    seconds = int(match[1])*factor
    if seconds > 365*86400:
        raise ValueError("Максимальный срок — 365 дней.")
    return seconds
