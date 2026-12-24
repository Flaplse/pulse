"""Flet-клиент комнат (Windows и Android)."""

import asyncio

import flet as ft

from client_net import CODE_LENGTH, MAX_TEXT_LENGTH, RoomClient, RoomError

WIDE_FROM = 720  # от этой ширины панель комнаты и чат стоят рядом
DEFAULT_SERVER = "192.168.88.224:8000"
PREFS = "roomsync."


def server_url(raw: str) -> str:
    """'192.168.1.5:8000' -> 'ws://192.168.1.5:8000/ws'."""
    url = raw.strip().rstrip("/")
    if "://" not in url:
        url = "ws://" + url
    if "/" not in url.split("://", 1)[1]:
        url += "/ws"
    return url


def clean_code(raw: str) -> str:
    return "".join(ch for ch in raw.upper() if ch.isalnum())[:CODE_LENGTH]


async def main(page: ft.Page):
    page.title = "Room Sync"
    page.padding = 0
    page.theme = ft.Theme(color_scheme_seed=ft.Colors.INDIGO)

    prefs = ft.SharedPreferences()
    clipboard = ft.Clipboard()
    in_room = False
    busy = False
    sending = False
    wide = False

    def notify(text: str):
        page.show_dialog(ft.SnackBar(ft.Text(text)))

    # ---------- Элементы стартового экрана ----------

    saved_server = await prefs.get(PREFS + "server")
    if saved_server in (None, "", "localhost:8000"):  # старое значение по умолчанию
        saved_server = DEFAULT_SERVER
    server_field = ft.TextField(label="Адрес сервера", hint_text=DEFAULT_SERVER,
                                value=saved_server)
    name_field = ft.TextField(label="Ваше имя", max_length=32,
                              value=await prefs.get(PREFS + "name") or "")
    code_field = ft.TextField(label=f"Код из {CODE_LENGTH} символов",
                              capitalization=ft.TextCapitalization.CHARACTERS)
    create_button = ft.FilledButton("Создать сервер", icon=ft.Icons.ADD)
    join_button = ft.Button("Присоединиться", icon=ft.Icons.LOGIN)
    progress = ft.ProgressBar(visible=False)

    # ---------- Элементы экрана комнаты ----------

    room_title = ft.Text(size=18, weight=ft.FontWeight.BOLD, max_lines=1,
                         overflow=ft.TextOverflow.ELLIPSIS, expand=True)
    code_text = ft.Text(weight=ft.FontWeight.BOLD, font_family="monospace", selectable=True,
                        text_align=ft.TextAlign.CENTER)
    status_text = ft.Text(color=ft.Colors.ERROR, visible=False)
    copy_button = ft.FilledButton("Скопировать", icon=ft.Icons.COPY)
    edit_button = ft.Button("Редактировать", icon=ft.Icons.EDIT, visible=False)
    leave_button = ft.IconButton(ft.Icons.LOGOUT, tooltip="Выйти из комнаты")
    members_title = ft.Text(weight=ft.FontWeight.BOLD)
    members_list = ft.ListView(spacing=4)
    chat = ft.ListView(expand=True, spacing=8, padding=8, auto_scroll=True)
    message_field = ft.TextField(hint_text="Сообщение", expand=True, multiline=True,
                                 shift_enter=True, min_lines=1, max_lines=4,
                                 max_length=MAX_TEXT_LENGTH, counter="")
    send_button = ft.IconButton(ft.Icons.SEND, tooltip="Отправить")

    root = ft.Container(expand=True, padding=12)

    # ---------- Отрисовка ----------

    def show_start():
        nonlocal in_room
        in_room = False
        form = ft.Column(
            [
                ft.Text("Room Sync", size=28, weight=ft.FontWeight.BOLD),
                server_field,
                name_field,
                create_button,
                ft.Divider(),
                code_field,
                join_button,
                progress,
            ],
            spacing=12,
            horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
        )
        root.content = ft.Column(
            [ft.ResponsiveRow(
                [ft.Container(form, col={"xs": 12, "sm": 8, "md": 6, "lg": 4})],
                alignment=ft.MainAxisAlignment.CENTER,
            )],
            scroll=ft.ScrollMode.AUTO,
            expand=True,
        )

    def arrange_room():
        nonlocal wide
        wide = (page.width or 0) >= WIDE_FROM
        code_text.size = 30 if wide else 26
        header = [
            ft.Row([room_title, leave_button]),
            code_text,
            ft.Row([copy_button, edit_button], wrap=True,
                   alignment=ft.MainAxisAlignment.CENTER),
            status_text,
        ]
        input_row = ft.Row([message_field, send_button],
                           vertical_alignment=ft.CrossAxisAlignment.END)
        if wide:
            members_list.height = None
            members_list.expand = True
            side = ft.Column([*header, ft.Divider(), members_title, members_list],
                             width=300, horizontal_alignment=ft.CrossAxisAlignment.STRETCH)
            root.content = ft.Row(
                [side, ft.VerticalDivider(), ft.Column([chat, input_row], expand=True)],
                expand=True,
                vertical_alignment=ft.CrossAxisAlignment.STRETCH,
            )
        else:
            members_list.expand = False
            members_list.height = 120  # на телефоне список не должен вытеснять чат
            members = ft.ExpansionTile(title=members_title, controls=[members_list])
            root.content = ft.Column(
                [*header, members, ft.Divider(height=1), chat, input_row],
                expand=True,
                horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
            )

    def render_room():
        room_title.value = client.room["name"]
        code_text.value = client.room["code"]
        edit_button.visible = bool(client.you and client.you["is_owner"])

    def render_members():
        members_title.value = f"Онлайн: {len(client.members)}"
        members_list.controls = [
            ft.Row([
                ft.Icon(ft.Icons.STAR if m["is_owner"] else ft.Icons.PERSON, size=18),
                ft.Text(
                    m["name"] + (" (вы)" if m["id"] == client.you["id"] else ""),
                    expand=True, max_lines=1, overflow=ft.TextOverflow.ELLIPSIS,
                ),
            ])
            for m in client.members
        ]

    def bubble(message: dict) -> ft.Control:
        own = client.you is not None and message["sender"]["id"] == client.you["id"]
        box = ft.Container(
            ft.Column(
                [
                    ft.Text(message["sender"]["name"], size=12, color=ft.Colors.PRIMARY),
                    ft.Text(message["text"], selectable=True),
                ],
                spacing=2,
                tight=True,
            ),
            bgcolor=ft.Colors.PRIMARY_CONTAINER if own else ft.Colors.SURFACE_CONTAINER_HIGHEST,
            border_radius=12,
            padding=10,
            expand=6,
            expand_loose=True,  # пузырь по тексту, но не шире 6/7 ленты
        )
        gap = ft.Container(expand=1)
        return ft.Row(
            [gap, box] if own else [box, gap],
            alignment=ft.MainAxisAlignment.END if own else ft.MainAxisAlignment.START,
        )

    # ---------- События сети ----------

    def set_online(online: bool):
        status_text.value = "" if online else "Нет связи, переподключаемся…"
        status_text.visible = not online
        send_button.disabled = not online
        edit_button.disabled = not online

    async def remember_room(code: str, token: str | None):
        await prefs.set(PREFS + "server", server_field.value)
        await prefs.set(PREFS + "name", name_field.value)
        if token:  # чтобы вернуть права создателя после перезапуска
            await prefs.set(PREFS + "token." + code, token)

    def on_event(event: dict):
        nonlocal in_room
        kind = event["type"]
        if kind == "room_joined":
            first_time = not in_room
            in_room = True
            render_room()
            render_members()
            chat.controls = [bubble(m) for m in event["history"]]
            if first_time:
                message_field.value = ""
                set_online(True)
                arrange_room()
            page.run_task(remember_room, client.code, client.owner_token)
        elif not in_room:
            return
        elif kind == "connection" and event["state"] != "closed":
            set_online(event["state"] == "connected")
        elif kind == "room_updated":
            render_room()
        elif kind == "members":
            render_members()
        elif kind == "message":
            chat.controls.append(bubble(event))
            del chat.controls[:-500]  # не копим бесконечную ленту в памяти
        elif kind == "error" and client.room is None:  # не удалось вернуться в комнату
            show_start()
            notify(event["message"])
            page.run_task(client.close)
        page.update()

    client = RoomClient(on_event)

    # ---------- Действия пользователя ----------

    async def enter(code: str | None):
        """code=None создаёт комнату, иначе входит по коду."""
        nonlocal busy
        if busy:
            return
        name = (name_field.value or "").strip()
        if not name:
            notify("Введите имя")
            return
        if not (server_field.value or "").strip():
            notify("Введите адрес сервера")
            return
        if code is not None and len(code) != CODE_LENGTH:
            notify(f"Код должен состоять из {CODE_LENGTH} символов")
            return
        busy = True
        create_button.disabled = join_button.disabled = progress.visible = True
        page.update()
        try:
            await client.connect(server_url(server_field.value))
            if code is None:
                await client.create_room(name)
            else:
                token = await prefs.get(PREFS + "token." + code)
                await client.join_room(code, name, token)
        except RoomError as error:
            await client.close()
            notify(error.message)
        finally:
            busy = False
            create_button.disabled = join_button.disabled = progress.visible = False
            page.update()

    async def on_create(e):
        await enter(None)

    async def on_join(e):
        await enter(clean_code(code_field.value or ""))

    def on_code_change(e):
        value = clean_code(code_field.value or "")
        if value != code_field.value:
            code_field.value = value

    async def on_copy(e):
        await clipboard.set(client.code)
        notify("Код скопирован")

    async def on_leave(e):
        nonlocal in_room
        in_room = False
        await client.close()
        show_start()
        page.update()

    async def on_send(e):
        nonlocal sending
        text = message_field.value or ""
        if sending or not text.strip() or not client.connected:
            return
        sending = True
        try:
            await client.send_message(text)
            if message_field.value == text:  # не стираем то, что набрали во время отправки
                message_field.value = ""
                page.update()
            await message_field.focus()
        except RoomError as error:
            notify(f"Не отправлено: {error.message}")
        finally:
            sending = False

    def on_edit(e):
        settings = client.room["settings"]
        title = ft.TextField(label="Название", value=client.room["name"], max_length=64)
        limit = ft.TextField(label="Максимум участников (1–100)",
                             value=str(settings["max_members"]),
                             keyboard_type=ft.KeyboardType.NUMBER)
        locked = ft.Switch(label="Закрыть вход", value=settings["locked"])

        def close_dialog(e=None):
            dialog.open = False
            page.update()

        async def save(e):
            new_name = (title.value or "").strip()
            raw = (limit.value or "").strip()
            if not new_name:
                notify("Введите название")
                return
            if not (raw.isdecimal() and 1 <= int(raw) <= 100):
                notify("Максимум участников: число от 1 до 100")
                return
            try:
                await client.update_room(new_name, locked.value, int(raw))
            except RoomError as error:
                notify(error.message)
                return
            close_dialog()

        dialog = ft.AlertDialog(
            title=ft.Text("Комната"),
            content=ft.Column([title, limit, locked], tight=True, width=320),
            scrollable=True,  # на низком экране с клавиатурой диалог прокручивается
            actions=[ft.TextButton("Отмена", on_click=close_dialog),
                     ft.FilledButton("Сохранить", on_click=save)],
        )
        page.show_dialog(dialog)

    def on_resize(e):
        if in_room and ((page.width or 0) >= WIDE_FROM) != wide:
            arrange_room()
            page.update()

    async def on_disconnect(e):
        await client.close()

    create_button.on_click = on_create
    join_button.on_click = on_join
    code_field.on_change = on_code_change
    code_field.on_submit = on_join
    copy_button.on_click = on_copy
    edit_button.on_click = on_edit
    leave_button.on_click = on_leave
    send_button.on_click = on_send
    message_field.on_submit = on_send
    page.on_resize = on_resize
    page.on_disconnect = on_disconnect

    show_start()
    page.add(ft.SafeArea(root, expand=True))


if __name__ == "__main__":
    ft.run(main)
