"""Сетевой модуль клиента комнат: websockets + asyncio, без GUI.

Все методы и callback работают в одном event loop.
"""

import asyncio
import inspect
import json
import logging
import uuid
from typing import Any, Callable

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidURI

log = logging.getLogger(__name__)

CODE_LENGTH = 10
MAX_TEXT_LENGTH = 10_000
MAX_INCOMING = 8 * 1024 * 1024  # history из 100 длинных сообщений больше лимита по умолчанию (1 МиБ)
REQUEST_TIMEOUT = 10.0
MAX_RECONNECT_DELAY = 30.0
NETWORK_ERRORS = (OSError, asyncio.TimeoutError, InvalidHandshake, ConnectionClosed)

EventCallback = Callable[[dict], Any]


class RoomError(Exception):
    """Отказ сервера или неверные данные. code совпадает с полем code из server.py."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class ConnectionLost(RoomError):
    def __init__(self, message: str = "Нет связи с сервером"):
        super().__init__("connection_lost", message)


class RoomClient:
    """Клиент одной комнаты.

    on_event получает все сообщения сервера (room_joined, room_updated, members,
    message, left, error) и локальное событие
    {"type": "connection", "state": "connected" | "reconnecting" | "closed"}.
    """

    def __init__(self, on_event: EventCallback):
        self._on_event = on_event
        self._url = ""
        self._ws: ClientConnection | None = None
        self._runner: asyncio.Task | None = None
        self._rejoin_task: asyncio.Task | None = None
        self._callback_tasks: set[asyncio.Task] = set()
        self._ready = False
        self._lock = asyncio.Lock()  # один запрос за раз: так error относится к нему
        self._pending: tuple[str, str | None, asyncio.Future] | None = None
        self._user_name = ""
        self.room: dict | None = None
        self.you: dict | None = None
        self.members: list[dict] = []
        self.owner_token: str | None = None

    @property
    def connected(self) -> bool:
        return self._ready

    @property
    def code(self) -> str | None:
        return self.room["code"] if self.room else None

    # ---------- Подключение ----------

    async def connect(self, url: str) -> None:
        """url вида ws://host:8000/ws или wss://host/ws."""
        await self.close()
        self._url = url.strip()
        try:
            self._ws = await self._open()
        except InvalidURI as error:
            raise RoomError("bad_url", "Неверный адрес сервера") from error
        except (*NETWORK_ERRORS, ValueError) as error:
            raise ConnectionLost(f"Не удалось подключиться: {error}") from error
        self._ready = True
        self._runner = asyncio.create_task(self._run())
        self._emit({"type": "connection", "state": "connected"})

    async def close(self) -> None:
        """Отключается и забывает комнату."""
        if self._runner is None:
            return
        runner, self._runner = self._runner, None
        self._ready = False
        tasks = [t for t in (runner, self._rejoin_task) if t is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self._ws is not None:
            await self._ws.close()
            self._ws = None
        self._fail_pending(ConnectionLost("Соединение закрыто"))
        self._forget_room()
        self._emit({"type": "connection", "state": "closed"})

    # ---------- Действия ----------

    async def create_room(self, user_name: str, room_name: str | None = None,
                          locked: bool | None = None, max_members: int | None = None) -> str:
        """Создаёт комнату и возвращает её 10-символьный код."""
        payload: dict = {"type": "create_room", "user_name": user_name}
        if room_name is not None:
            payload["room_name"] = room_name
        settings = self._settings(locked, max_members)
        if settings:
            payload["settings"] = settings
        reply = await self._request(payload, "room_joined")
        return reply["room"]["code"]

    async def join_room(self, code: str, user_name: str, owner_token: str | None = None) -> dict:
        """Входит по коду. Возвращает room_joined (room, you, members, history)."""
        clean = "".join(ch for ch in code.upper() if ch.isalnum())
        if len(clean) != CODE_LENGTH:
            raise RoomError("bad_code", f"Код должен состоять из {CODE_LENGTH} символов")
        payload: dict = {"type": "join_room", "code": clean, "user_name": user_name}
        if owner_token:
            payload["owner_token"] = owner_token
        return await self._request(payload, "room_joined")

    async def update_room(self, room_name: str | None = None,
                          locked: bool | None = None, max_members: int | None = None) -> dict:
        """Меняет свою комнату. Не создатель получит RoomError("forbidden")."""
        payload: dict = {"type": "update_room"}
        if room_name is not None:
            payload["room_name"] = room_name
        settings = self._settings(locked, max_members)
        if settings:
            payload["settings"] = settings
        reply = await self._request(payload, "room_updated")
        return reply["room"]

    async def send_message(self, text: str) -> dict:
        """Отправляет текст и ждёт его эхо от сервера (подтверждение доставки)."""
        if not 1 <= len(text) <= MAX_TEXT_LENGTH:
            raise RoomError("bad_text", f"Текст должен быть от 1 до {MAX_TEXT_LENGTH} символов")
        client_id = uuid.uuid4().hex
        payload = {"type": "send_message", "text": text, "client_id": client_id}
        return await self._request(payload, "message", client_id)

    async def get_members(self) -> list[dict]:
        reply = await self._request({"type": "get_members"}, "members")
        return reply["members"]

    async def leave_room(self) -> None:
        if not self._ready:  # связи нет: достаточно не возвращаться в комнату
            if self._rejoin_task is not None:
                self._rejoin_task.cancel()
            self._forget_room()
            if self._ws is not None:
                await self._ws.close()
            return
        if self.room is not None:
            await self._request({"type": "leave_room"}, "left")

    # ---------- Внутреннее ----------

    @staticmethod
    def _settings(locked: bool | None, max_members: int | None) -> dict:
        values = {"locked": locked, "max_members": max_members}
        return {key: value for key, value in values.items() if value is not None}

    async def _open(self) -> ClientConnection:
        return await connect(self._url, max_size=MAX_INCOMING, open_timeout=REQUEST_TIMEOUT)

    async def _request(self, payload: dict, expect: str, client_id: str | None = None,
                       rejoin: bool = False) -> dict:
        async with self._lock:
            ws = self._ws
            if ws is None or not (self._ready or rejoin):
                raise ConnectionLost()
            future = asyncio.get_running_loop().create_future()
            self._pending = (expect, client_id, future)
            if "user_name" in payload:
                self._user_name = payload["user_name"]
            try:
                await ws.send(json.dumps(payload, ensure_ascii=False))
                return await asyncio.wait_for(future, REQUEST_TIMEOUT)
            except ConnectionClosed as error:
                raise ConnectionLost() from error
            except asyncio.TimeoutError as error:
                await ws.close()  # после тайм-аута ответы нельзя сопоставить: переподключаемся
                raise ConnectionLost("Сервер не отвечает") from error
            finally:
                self._pending = None

    async def _run(self) -> None:
        delay = 1.0
        while True:
            try:
                async for raw in self._ws:
                    self._dispatch(raw)
            except ConnectionClosed:
                pass
            if self._ready:
                delay = 1.0  # прошлое подключение было рабочим
            self._ready = False
            self._ws = None
            if self._rejoin_task is not None:
                self._rejoin_task.cancel()
            self._fail_pending(ConnectionLost())
            self._emit({"type": "connection", "state": "reconnecting"})

            while self._ws is None:
                await asyncio.sleep(delay)
                delay = min(delay * 2, MAX_RECONNECT_DELAY)
                try:
                    self._ws = await self._open()
                except NETWORK_ERRORS as error:
                    log.info("Переподключение не удалось: %s", error)

            if self.room is None:
                self._set_ready()
            else:  # отдельная задача, потому что ответ читает этот же цикл
                self._rejoin_task = asyncio.create_task(self._rejoin())

    async def _rejoin(self) -> None:
        payload = {"type": "join_room", "code": self.code, "user_name": self._user_name}
        if self.owner_token:
            payload["owner_token"] = self.owner_token
        try:
            await self._request(payload, "room_joined", rejoin=True)
        except ConnectionLost:
            return  # цикл _run попробует снова
        except RoomError as error:
            if error.code == "room_full":  # сервер мог ещё не убрать наше старое соединение
                await self._ws.close()
                return
            self._forget_room()
            self._emit({"type": "error", "code": error.code, "message": error.message})
        self._set_ready()

    def _set_ready(self) -> None:
        self._ready = True
        self._emit({"type": "connection", "state": "connected"})

    def _dispatch(self, raw: str | bytes) -> None:
        try:
            event = json.loads(raw)
            kind = event["type"]
            self._apply(kind, event)
        except (ValueError, KeyError, TypeError):
            log.warning("Некорректное сообщение сервера")
            return

        rejoining = not self._ready
        if self._pending is not None:
            expect, client_id, future = self._pending
            if not future.done():
                if kind == "error":
                    future.set_exception(RoomError(event["code"], event["message"]))
                    if rejoining:
                        return  # о неудачном возврате сообщит _rejoin
                elif kind == expect and (client_id is None or event.get("client_id") == client_id):
                    future.set_result(event)
        self._emit(event)

    def _apply(self, kind: str, event: dict) -> None:
        if kind == "room_joined":
            self.room, self.you, self.members = event["room"], event["you"], event["members"]
            self.owner_token = event.get("owner_token")
        elif kind == "room_updated":
            self.room = event["room"]
        elif kind == "members":
            self.members = event["members"]
        elif kind == "left":
            self._forget_room()

    def _forget_room(self) -> None:
        self.room, self.you, self.members, self.owner_token = None, None, [], None

    def _fail_pending(self, error: Exception) -> None:
        if self._pending is not None and not self._pending[2].done():
            self._pending[2].set_exception(error)

    def _emit(self, event: dict) -> None:
        try:
            result = self._on_event(event)
            if inspect.iscoroutine(result):  # не блокируем чтение сокета
                task = asyncio.create_task(result)
                self._callback_tasks.add(task)
                task.add_done_callback(self._callback_done)
        except Exception:
            log.exception("Ошибка в callback интерфейса")

    def _callback_done(self, task: asyncio.Task) -> None:
        self._callback_tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.error("Ошибка в callback интерфейса", exc_info=task.exception())
