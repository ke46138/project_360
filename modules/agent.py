from html import escape
from pathlib import Path

import asyncio
import contextlib
import datetime

from aiogram import Router, types, Bot
from aiogram.filters import Command

from google import genai
from google.genai import types

from modules import botdebug as d
from modules import filters
from modules import mysql_adapter as sql
import config

router = Router()

class GeminiLiveManager:
    def __init__(self, model: str) -> None:
        BASE_DIR = Path(__file__).resolve().parent.parent

        with open(BASE_DIR / "assets" / "GEMINI_PROMPT.md", "r") as file:
            self.SYSTEM_PROMPT = file.read()

        self._client = genai.Client(
            http_options={
                "base_url": config.AI_ENDPOINT,
                "api_version": "v1beta"
            }
        )
        self._model = model
        self._session: genai.live.AsyncSession | None = None
        self._resumption_handle: str | None = None
        self._lock = asyncio.Lock()
        self._ready_event = asyncio.Event()
        self._pending_future: asyncio.Future[str] | None = None
        self._buffer: list[str] = []
        self._worker_task: asyncio.Task[None] | None = None
        self._running = False
        self._resumption_handle: str | None = None

    async def _load_context(self, session):
        history = await sql.load_ai_history()
        turns = []
        for item in history:
            turns.append(
                types.Content(
                    role=item["role"],
                    parts=[types.Part.from_text(text=item["text"])],
                )
            )
        await session.send_client_content(turns=turns, turn_complete=False)

    async def start(self) -> None:
        self._running = True
        self._worker_task = asyncio.create_task(self._connection_loop())
        await asyncio.wait_for(self._ready_event.wait(), timeout=15.0)

    async def stop(self) -> None:
        self._running = False
        if self._worker_task:
            self._worker_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._worker_task

    def inject_system_prompt(
        self,
        prompt_raw,
        chat_id,
        user_id,
        fullname,
        username
    ):
        now_str = datetime.datetime.now(datetime.timezone.utc).astimezone().isoformat(timespec="seconds")
        return f"""
<meta>
    <time>{now_str}</time>
    <chat_id>{chat_id}</chat_id>
    <user_id>{user_id}</user_id>
    <fullname>{fullname}</fullname>
    <username>{username}</username>
</meta>

{prompt_raw}"""

    async def ask(
        self,
        prompt: str,
        chat_id: int, 
        user_id: int,
        fullname: str,
        username: str,
        timeout: float = 60.0
    ) -> str:
        async with self._lock:
            await asyncio.wait_for(self._ready_event.wait(), timeout=15.0)
            if not self._session:
                raise RuntimeError("Сессия Gemini Live недоступна")

            loop = asyncio.get_running_loop()
            self._buffer.clear()
            self._pending_future = loop.create_future()

            injected_prompt = self.inject_system_prompt(
                prompt,
                chat_id,
                user_id,
                fullname,
                username
            )

            await self._session.send_realtime_input(
                text=injected_prompt
            )
            try:
                await self._append_history("user", injected_prompt)
                response = await asyncio.wait_for(self._pending_future, timeout=timeout)
                await self._append_history("model", response)
                return response
            finally:
                self._pending_future = None

    async def _append_history(self, role, text):
        await sql.append_ai_history(role, text)

    async def _connection_loop(self) -> None:
        while self._running:
            config = types.LiveConnectConfig(
                response_modalities=["AUDIO"],
                output_audio_transcription={},
                context_window_compression=types.ContextWindowCompressionConfig(
                    sliding_window=types.SlidingWindow()
                ),
                session_resumption=types.SessionResumptionConfig(
                    handle=self._resumption_handle
                ),
                system_instruction=types.Content(
                    parts=[types.Part.from_text(
                        text=self.SYSTEM_PROMPT
                    )]
                ),
            )

            try:
                async with self._client.aio.live.connect(model=self._model, config=config) as session:
                    if not self._resumption_handle:
                        await self._load_context(session)

                    self._session = session
                    self._ready_event.set()

                    async for response in session.receive():
                        if response.session_resumption_update:
                            update = response.session_resumption_update
                            if update.resumable and update.new_handle:
                                self._resumption_handle = update.new_handle

                        server_content = response.server_content
                        if not server_content:
                            continue

                        if server_content.output_transcription and server_content.output_transcription.text:
                            self._buffer.append(server_content.output_transcription.text)

                        if server_content.turn_complete and self._pending_future and not self._pending_future.done():
                            full_text = "".join(self._buffer).strip() or "[Пустой ответ]"
                            self._pending_future.set_result(full_text)

            except asyncio.CancelledError:
                break
            except Exception as exc:
                if self._pending_future and not self._pending_future.done():
                    self._pending_future.set_exception(exc)
                await asyncio.sleep(2.0)
            finally:
                self._ready_event.clear()
                self._session = None

gemini = GeminiLiveManager(model=config.AI_MODEL)

@router.message(Command("agent"))
@d.bugreport
@filters.cooldown
@filters.only_sentry_instance
async def ai_command(message: types.Message, bot: Bot):
    """Создать запрос к ИИ"""
    user_message = message.text.split(" ", 1)[1] if " " in message.text else "" # type: ignore

    if not user_message:
        await message.reply("⚠️ [BETA] Недостаточно аргументов. Использование: /agent сообщение")
        return

    status = await message.reply("[BETA] Генерация...")

    await bot.send_chat_action(message.chat.id, action="typing")
    result = await gemini.ask(
        message.text.split(maxsplit=1)[1] if message.text.split() else "",
        message.chat.id,
        message.from_user.id,
        message.from_user.full_name,
        escape(message.from_user.username) or "[отсутствует]" # type: ignore
    )

    await status.edit_text(result)
