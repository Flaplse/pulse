"""Сервер комнат: FastAPI + WebSocket. Состояние хранится в памяти одного процесса."""

import asyncio
import json
import secrets
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Annotated, Literal, Union

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter, ValidationError

CODE_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"  # без похожих 0/O и 1/I
CODE_LENGTH = 10
HISTORY_LIMIT = 100
MAX_ROOMS = 1000
EMPTY_ROOM_TTL = 24 * 60 * 60  # секунд пустая комната ждёт возвращения участников
SEND_QUEUE_LIMIT = 200


# ---------- Входящие сообщения ----------

UserName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=32)]
RoomName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class SettingsPatch(Strict):
    locked: bool | None = None
    max_members: int | None = Field(default=None, ge=1, le=100)


class CreateRoom(Strict):
    type: Literal["create_room"]
    user_name: UserName
    room_name: RoomName = "Новая комната"
    settings: SettingsPatch | None = None


class JoinRoom(Strict):
    type: Literal["join_room"]
    code: str = Field(max_length=32)
    user_name: UserName
    owner_token: str | None = Field(default=None, max_length=128)


class UpdateRoom(Strict):
    type: Literal["update_room"]
    room_name: RoomName | None = None
    settings: SettingsPatch | None = None


class GetMembers(Strict):
    type: Literal["get_members"]


class SendMessage(Strict):
    type: Literal["send_message"]
    text: str = Field(min_length=1, max_length=10_000)
    client_id: str | None = Field(default=None, max_length=64)


class LeaveRoom(Strict):
    type: Literal["leave_room"]


Incoming = Annotated[
    Union[CreateRoom, JoinRoom, UpdateRoom, GetMembers, SendMessage, LeaveRoom],
    Field(discriminator="type"),
]
incoming_adapter = TypeAdapter(Incoming)


# ---------- Состояние ----------

class ClientError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(eq=False)
class Connection:
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(SEND_QUEUE_LIMIT))
    overflow: asyncio.Event = field(default_factory=asyncio.Event)
    name: str = ""
    is_owner: bool = False
    room: "Room | None" = None

    def send(self, payload: dict) -> None:
        """Ставит сообщение в очередь, не блокируя остальных участников."""
        try:
            self.queue.put_nowait(payload)
        except asyncio.QueueFull:
            self.overflow.set()  # клиент не успевает читать: отключаем его

    def public(self) -> dict:
        return {"id": self.id, "name": self.name, "is_owner": self.is_owner}


@dataclass(eq=False)
class Room:
    code: str
    name: str
    owner_token: str
    locked: bool = False
    max_members: int = 20
    members: dict[str, Connection] = field(default_factory=dict)
    history: list[dict] = field(default_factory=list)
    empty_since: float | None = None

    def public(self) -> dict:
        return {
            "code": self.code,
            "name": self.name,
            "settings": {"locked": self.locked, "max_members": self.max_members},
        }

    def member_list(self) -> list[dict]:
        return [member.public() for member in self.members.values()]

    def broadcast(self, payload: dict) -> None:
        for member in self.members.values():
            member.send(payload)

    def apply_settings(self, patch: SettingsPatch | None) -> None:
        if patch is None:
            return
        if patch.locked is not None:
            self.locked = patch.locked
        if patch.max_members is not None:
            self.max_members = patch.max_members


# Все изменения rooms выполняются без await, поэтому в одном event loop
# блокировки не нужны, а порядок сообщений одинаков для всех участников.
rooms: dict[str, Room] = {}


def purge_expired_rooms() -> None:
    deadline = time.monotonic() - EMPTY_ROOM_TTL
    expired = [c for c, r in rooms.items() if r.empty_since is not None and r.empty_since < deadline]
    for code in expired:
        del rooms[code]


def generate_code() -> str:
    while True:
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
        if code not in rooms:
            return code


def normalize_code(raw: str) -> str:
    """Принимает код в любом регистре, с пробелами и дефисами после копирования."""
    return "".join(ch for ch in raw.upper() if ch.isalnum())


# ---------- Обработчики ----------

def enter_room(conn: Connection, room: Room, user_name: str, is_owner: bool) -> None:
    conn.name, conn.is_owner, conn.room = user_name, is_owner, room
    room.members[conn.id] = conn
    room.empty_since = None

    reply = {
        "type": "room_joined",
        "room": room.public(),
        "you": conn.public(),
        "members": room.member_list(),
        "history": list(room.history),
    }
    if is_owner:
        reply["owner_token"] = room.owner_token
    conn.send(reply)

    for member in room.members.values():
        if member is not conn:
            member.send({"type": "members", "members": room.member_list()})


def leave_current_room(conn: Connection) -> None:
    room = conn.room
    if room is None:
        return
    room.members.pop(conn.id, None)
    conn.room, conn.is_owner = None, False
    if room.members:
        room.broadcast({"type": "members", "members": room.member_list()})
    else:
        room.empty_since = time.monotonic()


def handle(conn: Connection, msg) -> None:
    if isinstance(msg, (CreateRoom, JoinRoom)):
        if conn.room is not None:
            raise ClientError("already_in_room", "Сначала выйдите из текущей комнаты")

        if isinstance(msg, CreateRoom):
            purge_expired_rooms()
            if len(rooms) >= MAX_ROOMS:
                raise ClientError("server_full", "Достигнут лимит комнат на сервере")
            room = Room(code=generate_code(), name=msg.room_name, owner_token=secrets.token_urlsafe(32))
            room.apply_settings(msg.settings)
            rooms[room.code] = room
            enter_room(conn, room, msg.user_name, is_owner=True)
            return

        purge_expired_rooms()
        room = rooms.get(normalize_code(msg.code))
        if room is None:
            raise ClientError("room_not_found", "Комната с таким кодом не найдена")
        is_owner = msg.owner_token is not None and secrets.compare_digest(
            msg.owner_token.encode(), room.owner_token.encode()
        )
        if not is_owner:
            if room.locked:
                raise ClientError("room_locked", "Создатель закрыл вход в комнату")
            if len(room.members) >= room.max_members:
                raise ClientError("room_full", "В комнате нет свободных мест")
        enter_room(conn, room, msg.user_name, is_owner)
        return

    room = conn.room
    if room is None:
        raise ClientError("not_in_room", "Вы не находитесь в комнате")

    if isinstance(msg, UpdateRoom):
        if not conn.is_owner:
            raise ClientError("forbidden", "Изменять комнату может только создатель")
        if msg.room_name is not None:
            room.name = msg.room_name
        room.apply_settings(msg.settings)
        room.broadcast({"type": "room_updated", "room": room.public()})

    elif isinstance(msg, GetMembers):
        conn.send({"type": "members", "members": room.member_list()})

    elif isinstance(msg, SendMessage):
        message = {
            "type": "message",
            "id": uuid.uuid4().hex,
            "client_id": msg.client_id,
            "sender": {"id": conn.id, "name": conn.name},
            "text": msg.text,
            "ts": int(time.time() * 1000),
        }
        room.history.append(message)
        del room.history[:-HISTORY_LIMIT]
        room.broadcast(message)

    elif isinstance(msg, LeaveRoom):
        leave_current_room(conn)
        conn.send({"type": "left"})


# ---------- Транспорт ----------

app = FastAPI(title="Room Sync Server")


@app.get("/health")
async def health() -> dict:
    return {"status": "ok", "rooms": len(rooms)}


async def reader(ws: WebSocket, conn: Connection) -> None:
    while True:
        event = await ws.receive()
        if event["type"] == "websocket.disconnect":
            return
        try:
            raw = event.get("text")
            if raw is None:
                raise ClientError("bad_request", "Ожидается текстовый JSON")
            handle(conn, incoming_adapter.validate_python(json.loads(raw)))
        except ClientError as error:
            conn.send({"type": "error", "code": error.code, "message": error.message})
        except ValidationError as error:
            first = error.errors()[0]
            where = ".".join(str(part) for part in first["loc"])
            conn.send({"type": "error", "code": "bad_request", "message": f"{where}: {first['msg']}"})
        except (json.JSONDecodeError, RecursionError):
            conn.send({"type": "error", "code": "bad_request", "message": "Некорректный JSON"})
        # даём writer-задачам отправить накопленное, если клиент шлёт без пауз
        await asyncio.sleep(0)


async def writer(ws: WebSocket, conn: Connection) -> None:
    while True:
        await ws.send_json(await conn.queue.get())


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket) -> None:
    await ws.accept()
    conn = Connection()
    tasks = [
        asyncio.create_task(reader(ws, conn)),
        asyncio.create_task(writer(ws, conn)),
        asyncio.create_task(conn.overflow.wait()),
    ]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        leave_current_room(conn)
        for task in tasks:
            task.cancel()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        with suppress(Exception):  # соединение уже может быть закрыто
            await ws.close(code=1013 if conn.overflow.is_set() else 1000)
        for result in results:
            if isinstance(result, Exception) and not isinstance(result, (WebSocketDisconnect, OSError, RuntimeError)):
                raise result
