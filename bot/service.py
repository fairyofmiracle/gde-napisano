"""Логика бота без привязки к библиотеке Telegram: проверки, распознавание голоса, вопрос к docagent."""
from __future__ import annotations

import asyncio
import logging
import re
import tempfile
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

from bot.api import ApiError, DocagentClient, RateLimited
from bot.audio import AudioError, convert_to_wav
from bot.formatting import can_simplify, format_answer, format_simplified, split_message
from bot.limiter import UserRateLimiter
from bot.settings import BotSettings
from bot.transcribe import Transcriber

log = logging.getLogger(__name__)

# reply(text) или reply(text, buttons) — кнопки: список (подпись, callback_data)
Reply = Callable[..., Awaitable[None]]
Download = Callable[[Path], Awaitable[None]]

HELP = ("Я бот «Где написано?». Задайте вопрос по регламентам текстом или голосовым сообщением. Отвечу по "
        "загруженным документам и покажу, из какого пункта взят ответ.")
MSG_BUSY = "Слишком много вопросов подряд, подождите минуту."
MSG_DENIED = ("Этот бот только для сотрудников из списка доступа. "
              "Если вам нужен доступ — напишите администратору.")
MSG_APP_DOWN = "Сервис поиска сейчас недоступен. Попробуйте позже."
MSG_SHORT = "Вопрос слишком короткий. Напишите хотя бы пару слов."
MSG_LONG = "Вопрос слишком длинный, максимум 2000 символов."
MSG_CONFIRM = "Подтверждать ничего не нужно. Задайте вопрос по регламентам текстом или голосовым."
MSG_THANKS = "Пожалуйста. Если появится вопрос по регламентам, напишите его или запишите голосовым."
MSG_VOICE_BUSY = "Сейчас распознаётся много голосовых. Подождите минуту или напишите вопрос текстом."


_CONFIRM_WORDS = {"да", "нет", "ок", "окей", "ага", "угу", "хорошо", "ладно", "понятно", "ясно", "верно", "точно",
                  "неверно", "не то", "не так"}
_THANKS_WORDS = {"спасибо", "спс", "благодарю", "благодарствую", "пасиб"}
# Типичные ошибки распознавания профильных слов (в регламентах это «пресейл»)
_ASR_FIXES = ((re.compile(r"\b(ри|ре|при|прес{1,2})сейл", re.IGNORECASE | re.UNICODE), "пресейл"),)


def fix_asr_terms(text: str) -> str:
    out = text
    for rx, repl in _ASR_FIXES:
        out = rx.sub(lambda m: (repl.capitalize() if m.group(0)[:1].isupper() else repl), out)
    return out


def _plain_reaction(text: str) -> str | None:
    """Ответ «да», «спасибо» и т. п. не вопрос по регламентам: в приложение не уходит и заявку не создаёт."""
    word = re.sub(r"[^\w\s]", "", text.lower()).strip()
    word = re.sub(r"\s+", " ", word)
    if word in _CONFIRM_WORDS:
        return MSG_CONFIRM
    if word in _THANKS_WORDS:
        return MSG_THANKS
    return None


class _LiveMessage:
    """Пока ответ готовится, бот показывает «печатает…». Промежуточных сообщений о ходе работы нет:
    пользователь получает одно итоговое сообщение с ответом, цитатой и источником."""

    def __init__(self, reply) -> None:
        self.reply = reply
        self._typing = asyncio.create_task(self._keep_typing()) if getattr(reply, "typing", None) else None

    async def _keep_typing(self) -> None:
        try:
            while True:
                try:
                    await self.reply.typing()
                except Exception:
                    pass
                await asyncio.sleep(4)
        except asyncio.CancelledError:
            pass

    def stop_typing(self) -> None:
        if self._typing:
            self._typing.cancel()
            self._typing = None

    async def on_event(self, ev: dict) -> None:
        return None  # события хода ответа пользователю не показываются


class BotService:
    def __init__(self, settings: BotSettings, api: DocagentClient, transcriber: Transcriber | None,
                 limiter: UserRateLimiter | None = None) -> None:
        self.settings = settings
        self.api = api
        self.transcriber = transcriber
        self.limiter = limiter or UserRateLimiter(settings.rate_limit_per_minute)
        self.voice_limiter = UserRateLimiter(settings.voice_per_minute)
        self._stt_lock = asyncio.Lock()  # распознавание по одному: процессор общий с поиском
        self._voice_pending = 0
        self.last_used = time.monotonic()
        self._pending: dict[int, str] = {}  # вопрос, по которому ждём выбор подразделения

    def welcome(self) -> str:
        text = HELP
        if not self.transcriber:
            text += " Голосовые сообщения отключены."
        url = (self.settings.web_public_url or "").strip().rstrip("/")
        if url:
            text += f"\n\nТот же поиск в браузере: {url}"
        return text

    def allowed(self, user_id: int) -> bool:
        allow = self.settings.allowed_users
        if allow:
            return user_id in allow
        # Пустой список: либо открытый демо (TELEGRAM_OPEN=true), либо никому
        return bool(self.settings.telegram_open)

    def chat_allowed(self, chat_type: str, chat_id: int, from_bot: bool = False) -> bool:
        """Личные сообщения от людей — да; группы и каналы — только из TELEGRAM_ALLOWED_CHATS; другие боты — нет."""
        if from_bot:
            return False
        if chat_type == "private":
            return True
        return chat_id in self.settings.allowed_chats

    async def deliver_notifications(self, send: Callable[[int, str], Awaitable[str]]) -> int:
        """Ответы службы качества на вопросы из Telegram → автору в личный чат. send(user_id, text) возвращает
        "ok", "permanent" (чат недоступен: повторять нет смысла) или "transient" (попробуем позже).
        Возвращает число отмеченных ответов."""
        done = 0
        for it in await self.api.pending_notifications():
            sid = str(it.get("session_id") or "")
            try:
                user_id = int(sid[3:]) if sid.startswith("tg-") else 0
            except ValueError:
                user_id = 0
            if user_id <= 0 or not self.allowed(user_id):
                result = "permanent"  # сессия не из Telegram или человека нет в списке доступа: не отправляем
            else:
                result = await send(user_id, str(it.get("text") or ""))
            if result in ("ok", "permanent"):
                await self.api.ack_notification(int(it["id"]))
                done += 1
        return done

    async def handle_text(self, user_id: int, text: str, reply: Reply) -> None:
        if not self.allowed(user_id):
            return await reply(MSG_DENIED)
        if not self.limiter.allow(user_id):
            return await reply(MSG_BUSY)
        await self._answer(text, reply, user_id)

    async def handle_voice(self, user_id: int, duration: int | None, file_size: int | None,
                           download: Download, reply: Reply) -> None:
        s = self.settings
        if not self.allowed(user_id):
            return await reply(MSG_DENIED)
        if self.transcriber is None:
            return await reply("Голосовые сообщения отключены. Напишите вопрос текстом.")
        # Дешёвые проверки до скачивания файла
        if duration is not None and duration > s.voice_max_seconds:
            return await reply(f"Голосовое длиннее {s.voice_max_seconds} с. Запишите покороче или напишите текстом.")
        if file_size is not None and file_size > s.max_file_bytes:
            return await reply(f"Файл больше {s.max_file_bytes // (1024 * 1024)} МБ.")
        if not self.voice_limiter.allow(user_id):
            return await reply(f"Не больше {s.voice_per_minute} голосовых в минуту. Подождите или напишите текстом.")
        if not self.limiter.allow(user_id):
            return await reply(MSG_BUSY)
        if self._voice_pending >= max(1, s.voice_queue_max):
            return await reply(MSG_VOICE_BUSY)
        self._voice_pending += 1
        try:
            await self._handle_voice(download, reply, user_id)
        finally:
            self._voice_pending -= 1

    async def _handle_voice(self, download: Download, reply: Reply, user_id: int = 0) -> None:
        s = self.settings
        with tempfile.TemporaryDirectory(prefix="voice_") as tmp:
            src, wav = Path(tmp) / "in.bin", Path(tmp) / "out.wav"
            try:
                await download(src)
                if src.stat().st_size > s.max_file_bytes:
                    return await reply(f"Файл больше {s.max_file_bytes // (1024 * 1024)} МБ.")
                real = await convert_to_wav(src, wav, max_seconds=s.voice_max_seconds, ffmpeg=s.ffmpeg_cmd)
            except AudioError as e:
                log.warning("аудио не обработано: %s", e)
                return await reply("Не получилось прочитать аудио. Отправьте голосовое ещё раз или напишите текстом.")
            except OSError as e:
                log.warning("файл не скачан: %s", e)
                return await reply("Не получилось скачать голосовое. Попробуйте ещё раз.")
            if real > s.voice_max_seconds:
                return await reply(f"Голосовое длиннее {s.voice_max_seconds} с. Запишите покороче или напишите текстом.")

            try:
                async with self._stt_lock:
                    text = await asyncio.to_thread(self.transcriber.transcribe, wav)
                self.last_used = time.monotonic()
            except Exception:  # модель не скачалась, не хватило памяти и т. п.
                log.exception("ошибка распознавания")
                return await reply("Распознавание речи сейчас не работает. Напишите вопрос текстом.")

        text = (text or "").strip()
        if not text:
            return await reply("Речь не разобрана. Скажите ещё раз поближе к микрофону или напишите текстом.")
        text = fix_asr_terms(text)
        # Расшифровка идёт первой строкой итогового сообщения, отдельного сообщения и подтверждения нет
        await self._answer(text, reply, user_id, heard=text)

    async def _answer(self, question: str, reply: Reply, user_id: int = 0, division: str | None = None,
                      heard: str | None = None) -> None:
        question = question.strip()
        if len(question) < 2:
            return await reply(MSG_SHORT)
        if len(question) > 2000:
            return await reply(MSG_LONG)
        if division is None:
            hint = _plain_reaction(question)
            if hint:
                return await reply(hint)
        session = f"tg-{user_id}" if user_id else None
        live = _LiveMessage(reply) if getattr(reply, "typing", None) and hasattr(self.api, "ask_stream") else None
        try:
            if live:
                data = await self.api.ask_stream(question, live.on_event, session_id=session, division=division)
            else:
                data = await self.api.ask(question, session_id=session, division=division)
        except RateLimited as e:
            return await reply(f"Слишком много вопросов подряд, подождите {e.retry_after} с.")
        except ApiError as e:
            log.error("docagent: %s", e)
            return await reply(MSG_APP_DOWN)
        finally:
            if live:
                live.stop_typing()
        body = format_answer(data, self.settings.web_public_url)
        if heard:
            body = f"Вопрос: «{heard}»\n\n{body}"
        parts = split_message(body)
        if data.get("mode") == "clarify" and data.get("clarify"):
            self._pending[user_id] = data["clarify"].get("pending_question") or question
            buttons = [(o["label"], f"div:{o['id']}") for o in data["clarify"].get("options") or []]
            for part in parts[:-1]:
                await reply(part)
            return await reply(parts[-1] if parts else "В каком вы подразделении?", buttons)
        buttons = None
        if can_simplify(data):
            buttons = [("Не понял", f"simp:{data['answer_id']}")]
        for part in parts[:-1]:
            await reply(part)
        if parts:
            await reply(parts[-1], buttons)

    async def handle_division(self, user_id: int, division: str, reply: Reply) -> None:
        """Нажата кнопка подразделения: отвечаем на отложенный вопрос по его регламенту."""
        if not self.allowed(user_id):
            return await reply(MSG_DENIED)
        question = self._pending.pop(user_id, None)
        if not question:
            return await reply("Вопрос уже неактуален. Задайте его ещё раз.")
        if not self.limiter.allow(user_id):
            return await reply(MSG_BUSY)
        await self._answer(question, reply, user_id, division=division[:32])

    async def handle_simplify(self, user_id: int, answer_id: str, reply: Reply) -> None:
        if not self.allowed(user_id):
            return await reply(MSG_DENIED)
        if not self.limiter.allow(user_id):
            return await reply(MSG_BUSY)
        try:
            data = await self.api.simplify(answer_id)
        except RateLimited as e:
            return await reply(f"Слишком много вопросов подряд, подождите {e.retry_after} с.")
        except ApiError as e:
            if str(e) == "simplify_unavailable":
                return await reply("Для этого ответа упрощение недоступно.")
            if str(e) == "answer_not_found":
                return await reply("Ответ уже неактуален. Задайте вопрос ещё раз.")
            log.error("docagent simplify: %s", e)
            return await reply(MSG_APP_DOWN)
        parts = split_message(format_simplified(data, self.settings.web_public_url))
        for part in parts:
            await reply(part)

    async def unload_if_idle(self, now: float | None = None) -> bool:
        """Выгружает модель, если голосовых давно не было. Возвращает True, если выгрузила."""
        idle = self.settings.transcriber_idle_seconds
        now = time.monotonic() if now is None else now
        t = self.transcriber
        if t is None or not t.loaded or idle <= 0 or now - self.last_used < idle or self._stt_lock.locked():
            return False
        await asyncio.to_thread(t.unload)
        return True
