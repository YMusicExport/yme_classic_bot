import asyncio
import io
import re
import time
from telebot import types
from yandex_music import ClientAsync
from yandex_music.exceptions import NotFoundError, YandexMusicError
from config import ADMIN_ID
from stats import get_stats
from export import (
    export_playlist, playlist_api_primary, playlist_sources_configured, PlaylistApiError,
    PLAYLIST_API_PRIMARY_SETTING, PLAYLIST_SOURCES, SERVICE_TOKEN_SETTING,
    RE_LIBRARY_STATUS, RE_UUID_PLAYLIST, RE_OLD_PLAYLIST_URL,
)
from promo import get_promo, set_promo, clear_promo
from logger import log
import db

RE_ADMIN_CHAT = re.compile(r"/chat\s+((?:\d+\s+)*\d+)\s+([\s\S]+)")
RE_ADMIN_CHAT_ALL = re.compile(r"/chat_all\s+([\s\S]+)")
RE_SET_PROMO = re.compile(r"/set_promo\s+([\s\S]+)")
RE_PLAYLIST_API = re.compile(r"/playlist_api(?:\s+(\S+))?\s*$")
PLAYLIST_API_NAMES = {"yandex": "Яндекс Облако", "cloudru": "Cloud.ru", "account": "Служебный аккаунт"}

LIKES_KEYWORDS = (
    "мне нравится", "нравится", "любимое", "любимые", "избранное",
    "likes", "liked", "favourites", "favorites", "favourite", "favorite",
)
LIKES_PLAYLIST_KIND = 3

user_feedback = {}
_pending_dur: dict[int, int] = {}   # chat_id → need_duration ответ на шаге 1
_pending_exp: dict[int, dict] = {}  # chat_id → export kwargs, ждущие настроек


async def _settings_flow(bot, chat_id: int, *, call=None, export_kwargs: dict | None = None):
    """Двухшаговый флоу настроек.

    Старт флоу: вызвать с export_kwargs (None = /settings без экспорта).
    Шаг 1 → 2: вызвать с call, data начинается на 'set_dur:'.
    Шаг 2 → сохранение: вызвать с call, data начинается на 'set_num:'; возвращает
    kwargs отложенного экспорта (если был), запускает его вызывающий.
    """
    if export_kwargs is not None:
        if export_kwargs:
            _pending_exp[chat_id] = export_kwargs
        markup = types.InlineKeyboardMarkup(row_width=2)
        markup.add(
            types.InlineKeyboardButton("Да", callback_data="set_dur:1"),
            types.InlineKeyboardButton("Нет", callback_data="set_dur:0"),
        )
        await bot.send_message(
            chat_id,
            "⚙️ <b>Настройки экспорта</b>\n\nВключать длительность треков в файл?\n\n"
            "Пример: <code>Melanie C - Rock Me [3:12]</code>",
            parse_mode="HTML",
            reply_markup=markup,
        )
    elif call.data.startswith("set_dur:"):
        _pending_dur[chat_id] = int(call.data.split(":")[1])
        markup = types.InlineKeyboardMarkup(row_width=2)
        markup.add(
            types.InlineKeyboardButton("Да", callback_data="set_num:1"),
            types.InlineKeyboardButton("Нет", callback_data="set_num:0"),
        )
        await bot.edit_message_text(
            "⚙️ Включать нумерацию треков в файл?\n\nПример: <code>1. Melanie C - Rock Me</code>",
            chat_id,
            call.message.message_id,
            parse_mode="HTML",
            reply_markup=markup,
        )
    elif call.data.startswith("set_num:"):
        need_dur = _pending_dur.pop(chat_id, 0)
        need_num = int(call.data.split(":")[1])
        await db.set_user_settings(chat_id, need_dur, need_num)
        await bot.edit_message_text(
            f"✅ Настройки сохранены:\n• Длительность: {'да' if need_dur else 'нет'}\n"
            f"• Нумерация: {'да' if need_num else 'нет'}\n\nИзменить: /settings",
            chat_id,
            call.message.message_id,
        )
        return _pending_exp.pop(chat_id, None)


MAX_POLL_INTERVAL = 30


class LoginCodeExpired(Exception):
    """The device code ran out before the user confirmed it."""


async def _device_login(on_code) -> str:
    """Device-code sign-in that waits out Yandex OAuth rate limits.

    The library's device_auth gives up on the first 429 while polling; here a
    429 only stretches the pause between polls. Returns the access token.
    """
    client = ClientAsync()
    code = await client.request_device_code()
    await on_code(code)

    interval = code.interval
    deadline = time.monotonic() + code.expires_in
    while time.monotonic() < deadline:
        await asyncio.sleep(interval)
        try:
            token = await client.poll_device_token(code.device_code)
        except YandexMusicError as e:
            status = RE_LIBRARY_STATUS.search(str(e))
            if status and status.group(1) == "429":
                interval = min(interval * 2, MAX_POLL_INTERVAL)
                continue
            # Yandex answers an expired (or unknown) code with a bare invalid_grant.
            if "invalid_grant" in str(e):
                raise LoginCodeExpired() from e
            raise
        if token is not None:
            return token.access_token
    raise LoginCodeExpired()


def print_error(e, chat_id=0):
    log.error(f"[{chat_id}] {e}")


EXPORT_ALTERNATIVES = (
    "Чтобы экспортировать плейлист, вы можете войти в аккаунт /login — тогда плейлист берётся напрямую "
    "из вашего аккаунта — или запустить "
    "<a href='https://github.com/YMusicExport/YandexMusicExport'>скрипт у себя на устройстве</a>."
)
SERVICE_ERROR_TEXTS = {
    "region": (
        "⚠️ Вероятнее всего, у вас нет подписки Яндекс Плюс, доступ к Яндекс Музыке отсутствует. "
        "Или Яндекс Музыка недоступна для этого аккаунта или региона: если вы вошли через /login, вероятно, "
        "аккаунт зарегистрирован в стране, где сервис не работает."
    ),
    "busy": f"⚠️ Яндекс Музыка сейчас перегружена или ограничила запросы. Попробуйте ещё раз через пару минут.\n\n{EXPORT_ALTERNATIVES}",
    "down": f"⚠️ Не удалось подключиться к Яндекс Музыке. Возможно, сервис временно недоступен.\n\n{EXPORT_ALTERNATIVES}",
}
# yandex_music (signed-in exports) reports the status only inside its message,
# as "(451)" / "(429)"; requests' connection errors have no status at all.
RE_LIBRARY_STATUS = re.compile(r"\((\d{3})\)")
LIBRARY_KINDS = {451: "region", 429: "busy"}
NETWORK_KEYWORDS = ('ssl', 'connection', 'timeout', 'timed out', 'eof', 'max retries')


def _service_error_text(e) -> str | None:
    """A message for errors on Yandex's side, where the user's link is fine."""
    if isinstance(e, PlaylistApiError):
        return SERVICE_ERROR_TEXTS.get(e.kind)

    error_str = str(e).lower()
    status = RE_LIBRARY_STATUS.search(error_str)
    if status and int(status.group(1)) in LIBRARY_KINDS:
        return SERVICE_ERROR_TEXTS[LIBRARY_KINDS[int(status.group(1))]]
    if any(kw in error_str for kw in NETWORK_KEYWORDS):
        return SERVICE_ERROR_TEXTS["down"]
    return None


async def _send_export_error(bot, message, e, bad_input_msg, _error_id: str = ""):
    error_str = str(e).lower()
    service_error = _service_error_text(e)
    if service_error:
        await bot.reply_to(message, service_error, parse_mode="HTML", link_preview_options=types.LinkPreviewOptions(is_disabled=True))
    elif 'tracks' in error_str or 'artists' in error_str:
        await bot.reply_to(
            message,
            "⚠️ Этот плейлист, вероятно, не получится экспортировать без авторизации. Войдите в аккаунт /login или запустите <a href='https://github.com/YMusicExport/YandexMusicExport'>скрипт у себя на устройстве</a>.",
            parse_mode="HTML",
            link_preview_options=types.LinkPreviewOptions(is_disabled=True)
        )
    else:
        await bot.reply_to(message, f"Ошибка! {bad_input_msg} Инструкция /start\n\nКод ошибки: <code>{_error_id}</code>", parse_mode="HTML")
    await bot.send_message(message.chat.id, "📨 Вопросы, идеи, предложения? /feedback")


async def _send_progress(bot, prev_msg_id, done, total):
    if prev_msg_id:
        try:
            await bot.delete_message(ADMIN_ID, prev_msg_id)
        except Exception:
            pass
    msg = await bot.send_message(ADMIN_ID, f"⚡ Прогресс {(done * 100) // total}%")
    await asyncio.sleep(0.5)
    return msg.message_id


def register_handlers(bot):

    # ── Admin ─────────────────────────────────────────────────────────────────

    @bot.message_handler(func=lambda m: m.chat.id == ADMIN_ID and m.text == '/clean_ids')
    async def clean_ids_file(message):
        ids = await db.get_all_user_ids()
        await bot.send_message(message.chat.id, f"📊 <b>Количество уникальных юзеров: {len(ids)}</b>", parse_mode="HTML")

    @bot.message_handler(func=lambda m: m.chat.id == ADMIN_ID and m.text == '/admin_stats')
    async def admin_stats(message):
        await bot.send_message(message.chat.id, f"📊 <b>Статистика успешных экспортов (с 21.03.26)</b>\n\n{await get_stats()}", parse_mode="HTML")

    @bot.message_handler(func=lambda m: m.chat.id == ADMIN_ID and RE_ADMIN_CHAT.match(m.text or ""))
    async def chat_with_user(message):
        match = RE_ADMIN_CHAT.match(message.text)
        ids_str, text = match.group(1), match.group(2)
        ids = [i for i in ids_str.split() if i.isdigit()]
        if not ids:
            await bot.send_message(message.chat.id, "Пожалуйста, укажите корректные id пользователей.")
            return
        sent = failed = 0
        for chat_id in ids:
            try:
                await bot.send_message(int(chat_id), f"<b>📩 Сообщение от админа</b>\n\n{text}", parse_mode="HTML")
                sent += 1
            except Exception as e:
                print_error(e, chat_id)
                failed += 1
        await bot.send_message(message.chat.id, f"<b>Было отправлено сообщений:</b> {sent}\n<b>Не удалось отправить:</b> {failed}", parse_mode="HTML")

    @bot.message_handler(func=lambda m: m.chat.id == ADMIN_ID and RE_ADMIN_CHAT_ALL.match(m.text or ""))
    async def chat_all_users(message):
        text = RE_ADMIN_CHAT_ALL.match(message.text).group(1).strip()
        if not text:
            await bot.send_message(message.chat.id, "Пожалуйста, введите сообщение для отправки.")
            return

        user_ids = await db.get_all_user_ids()
        total = len(user_ids)
        progress_msg_id = None
        sent = failed = 0

        for i, user_id in enumerate(user_ids):
            if i % 100 == 0:
                progress_msg_id = await _send_progress(bot, progress_msg_id, i, total)
            try:
                await bot.send_message(user_id, f"<b>📩 Сообщение от админа</b>\n\n{text}", parse_mode="HTML")
                sent += 1
            except Exception as e:
                print_error(e, user_id)
                failed += 1

        if progress_msg_id:
            try:
                await bot.delete_message(ADMIN_ID, progress_msg_id)
            except Exception:
                pass
        await bot.send_message(ADMIN_ID, f"✅ Сообщение отправлено:\n\n- Успешно: {sent}\n- Не удалось отправить: {failed}")

    @bot.message_handler(func=lambda m: m.chat.id == ADMIN_ID and m.text == '/user_stats')
    async def user_stats(message):
        try:
            user_ids = await db.get_all_user_ids()
            log.info(f"user_stats started, total: {len(user_ids)}")

            async def check_user(user_id):
                try:
                    await bot.get_chat(user_id)
                    await db.set_user_active(user_id, True)
                    log.info(f"user_stats [{user_id}] active")
                except Exception as e:
                    await db.set_user_active(user_id, False)
                    log.info(f"user_stats [{user_id}] inactive: {e}")

            await asyncio.gather(*[check_user(uid) for uid in user_ids])

            active_ids = await db.get_active_user_ids()
            inactive_ids = await db.get_inactive_user_ids()

            active_file = io.BytesIO("\n".join(str(i) for i in active_ids).encode())
            active_file.name = "active_users.txt"
            inactive_file = io.BytesIO("\n".join(str(i) for i in inactive_ids).encode())
            inactive_file.name = "inactive_users.txt"

            await bot.send_document(ADMIN_ID, active_file, caption="Список активных пользователей")
            await bot.send_document(ADMIN_ID, inactive_file, caption="Список неактивных пользователей")

        except Exception as e:
            print_error(e, message.chat.id)
            await bot.send_message(message.chat.id, f"<b>Ошибка!</b> {e}", parse_mode="HTML")

    @bot.message_handler(func=lambda m: m.chat.id == ADMIN_ID and RE_SET_PROMO.match(m.text or ""))
    async def admin_set_promo(message):
        text = RE_SET_PROMO.match(message.text).group(1).strip()
        await set_promo(text)
        await bot.send_message(message.chat.id, f"✅ Партнёрское сообщение установлено:\n\n{text}", parse_mode="HTML")

    # /playlist_api — which source of export by link goes first; /playlist_api yandex|cloudru|account switches it.
    @bot.message_handler(func=lambda m: m.chat.id == ADMIN_ID and RE_PLAYLIST_API.match(m.text or ""))
    async def admin_playlist_api(message):
        name = RE_PLAYLIST_API.match(message.text).group(1)
        if name is not None:
            if name not in PLAYLIST_SOURCES:
                await bot.send_message(message.chat.id, "Укажите <code>yandex</code>, <code>cloudru</code> или <code>account</code>.", parse_mode="HTML")
                return
            await db.set_setting(PLAYLIST_API_PRIMARY_SETTING, name)

        primary = await playlist_api_primary()
        configured = await playlist_sources_configured()
        missing = {"account": "⚠️ токен не задан — /service_login"}
        lines = [
            f"{'▶️' if key == primary else '↪️'} {PLAYLIST_API_NAMES[key]} (<code>{key}</code>): "
            + ("настроен" if configured[key] else missing.get(key, "⚠️ адрес не задан"))
            for key in PLAYLIST_SOURCES
        ]
        await bot.send_message(
            message.chat.id,
            f"<b>Экспорт по ссылке</b>\nОсновной: {PLAYLIST_API_NAMES[primary]}, остальные — фолбек по порядку.\n\n" + "\n".join(lines)
            + "\n\nПереключить: <code>/playlist_api yandex</code>, <code>/playlist_api cloudru</code> или <code>/playlist_api account</code>",
            parse_mode="HTML",
        )

    # /service_login — the service account for export by link: same device
    # flow as /login, but the token goes to the settings table, not to the admin's chat.
    @bot.message_handler(func=lambda m: m.chat.id == ADMIN_ID and m.text == '/service_login')
    async def admin_service_login(message):
        chat_id = message.chat.id

        async def on_code(code):
            await bot.send_message(
                chat_id,
                f"🔗 Откройте {code.verification_url}, войдите <b>служебным</b> аккаунтом и введите код <code>{code.user_code}</code>",
                parse_mode="HTML",
            )

        try:
            token = await _device_login(on_code)
            client = await ClientAsync(token).init()
            await db.set_setting(SERVICE_TOKEN_SETTING, token)
            login = client.me.account.login if client.me and client.me.account else "?"
            log.info(f"service account set: {login}")
            await bot.send_message(chat_id, f"✅ Служебный аккаунт для экспорта по ссылке: <code>{login}</code>\n\nПорядок: /playlist_api", parse_mode="HTML")
        except Exception as e:
            log.error(f"service login error: {e}")
            await bot.send_message(chat_id, f"❌ Не удалось войти служебным аккаунтом: {e}")

    @bot.message_handler(func=lambda m: m.chat.id == ADMIN_ID and m.text == '/clear_promo')
    async def admin_clear_promo(message):
        await clear_promo()
        await bot.send_message(message.chat.id, "🗑 Партнёрское сообщение удалено. Показывается сообщение о донате.")

    @bot.message_handler(func=lambda m: m.chat.id == ADMIN_ID and m.text == '/show_promo')
    async def admin_show_promo(message):
        promo = await get_promo()
        if promo:
            await bot.send_message(message.chat.id, f"📋 <b>Текущее партнёрское сообщение:</b>\n\n{promo}", parse_mode="HTML")
        else:
            await bot.send_message(message.chat.id, "Партнёрское сообщение не задано. Показывается сообщение о донате.")

    @bot.message_handler(func=lambda m: m.chat.id == ADMIN_ID and (m.text or "").startswith('/error '))
    async def admin_get_error(message):
        error_id = message.text.split(maxsplit=1)[1].strip()
        error = await db.get_error(error_id)
        if not error:
            await bot.send_message(message.chat.id, f"Ошибка <code>{error_id}</code> не найдена.", parse_mode="HTML")
            return
        await bot.send_message(
            message.chat.id,
            f"🔴 <b>{error['error_id']}</b>\n"
            f"👤 chat_id: <code>{error['chat_id']}</code>\n"
            f"🕐 {error['created_at']}\n\n"
            f"<pre>{error['message']}</pre>",
            parse_mode="HTML"
        )

    @bot.message_handler(func=lambda m: m.chat.id == ADMIN_ID and m.text == '/test_promo')
    async def admin_test_promo(message):
        promo = await get_promo()
        if promo:
            await bot.send_message(message.chat.id, promo, parse_mode="HTML")
        else:
            await bot.send_message(message.chat.id, "Партнёрское сообщение не задано — нечего тестировать.")

    @bot.message_handler(func=lambda m: m.chat.id == ADMIN_ID and m.text == '/reset_promo')
    async def admin_reset_promo(message):
        await db.reset_promo_shown(message.chat.id)
        await bot.send_message(message.chat.id, "🔄 Флаг promo_shown сброшен. Следующий экспорт покажет промо.")

    # ── User ──────────────────────────────────────────────────────────────────

    @bot.message_handler(commands=['start'])
    async def send_welcome(message):
        is_new = await db.add_user(message.chat.id)
        if is_new:
            log.info(f"new user [{message.chat.id}]")
        await bot.send_message(
            message.chat.id,
            "<b>🎵 Экспорт Яндекс Музыки</b>\n\n"
            "Бот экспортирует плейлисты Яндекс Музыки в текстовый файл "
            "в формате: ИСПОЛНИТЕЛЬ - НАЗВАНИЕ ТРЕКА.\n\n"
            "<b>📝 Без авторизации:</b>\n"
            "Отправьте ссылку на публичный плейлист:\n"
            "<code>https://music.yandex.ru/playlists/...</code>\n\n"
            "<b>🔐 С авторизацией (/login):</b>\n"
            "• Приватные плейлисты, а также те, которые не получается экспортировать без авторизации\n"
            "• Поиск по своим плейлистам — просто напишите название\n\n"
            "<b>💬 Связь:</b>\n"
            "Фидбек, предложения: /feedback или https://t.me/aleqsanbr",
            parse_mode="HTML"
        )
        await asyncio.sleep(1)
        await bot.send_message(message.chat.id, "👇 Отправьте ссылку на плейлист или войдите через /login")

    @bot.message_handler(commands=['feedback'])
    async def feedback_start(message):
        user_feedback[message.chat.id] = []
        markup = types.ReplyKeyboardMarkup(resize_keyboard=True)
        markup.add(types.KeyboardButton("Отправить"), types.KeyboardButton("Отмена"))
        await bot.send_message(
            message.chat.id,
            "📝 Напишите сообщение и прикрепите файлы (если нужно). Пожалуйста, не присылайте голые ссылки без комментариев и комменатрии без ссылок — я не знаю, что с ними делать)) Укажите, пожалуйста, код ошибки, если бот вам его прислал.\n\n"
            "⚠️ <b>Когда закончите — нажмите кнопку «Отправить»</b>\n\n"
            "<i>Не видите кнопку? Нажмите на значок клавиатуры (☰) внизу экрана</i>",
            reply_markup=markup,
            parse_mode="HTML"
        )

    @bot.message_handler(
        func=lambda m: m.chat.id in user_feedback and m.text not in ["Отправить", "Отмена"],
        content_types=['text', 'photo', 'document', 'audio', 'video', 'voice', 'sticker', 'location', 'contact']
    )
    async def collect_feedback(message):
        user_feedback[message.chat.id].append(message)

    @bot.message_handler(func=lambda m: m.text == "Отмена")
    async def cancel_feedback(message):
        user_feedback.pop(message.chat.id, None)
        await bot.send_message(message.chat.id, "Отправка отменена", reply_markup=types.ReplyKeyboardRemove())

    @bot.message_handler(func=lambda m: m.text == "Отправить" and m.chat.id in user_feedback)
    async def send_feedback(message):
        if not user_feedback[message.chat.id]:
            await bot.send_message(message.chat.id, "Вы ничего не написали, фидбек не отправлен 🤔", reply_markup=types.ReplyKeyboardRemove())
            del user_feedback[message.chat.id]
            return

        user_link = f"@{message.from_user.username}" if message.from_user.username else f"tg://user?id={message.chat.id}"
        await bot.send_message(ADMIN_ID, f"<b>Пришел фидбек от {user_link}</b> [id: <code>{message.chat.id}</code>]", parse_mode="HTML")

        for item in user_feedback[message.chat.id]:
            caption = item.caption or ""
            ct = item.content_type
            if ct == 'text':
                await bot.send_message(ADMIN_ID, item.text)
            elif ct == 'photo':
                await bot.send_photo(ADMIN_ID, item.photo[-1].file_id, caption=caption)
            elif ct == 'document':
                await bot.send_document(ADMIN_ID, item.document.file_id, caption=caption)
            elif ct == 'audio':
                await bot.send_audio(ADMIN_ID, item.audio.file_id, caption=caption)
            elif ct == 'video':
                await bot.send_video(ADMIN_ID, item.video.file_id, caption=caption)
            elif ct == 'voice':
                await bot.send_voice(ADMIN_ID, item.voice.file_id, caption=caption)
            elif ct == 'sticker':
                await bot.send_sticker(ADMIN_ID, item.sticker.file_id)
            elif ct == 'location':
                await bot.send_location(ADMIN_ID, latitude=item.location.latitude, longitude=item.location.longitude)
            elif ct == 'contact':
                await bot.send_contact(ADMIN_ID, phone_number=item.contact.phone_number, first_name=item.contact.first_name)

        await bot.send_message(message.chat.id, "✅ Сообщение отправлено! Спасибо за обратную связь 💜", reply_markup=types.ReplyKeyboardRemove())
        del user_feedback[message.chat.id]

    @bot.message_handler(commands=['settings'])
    async def user_settings_cmd(message):
        await _settings_flow(bot, message.chat.id, export_kwargs={})

    @bot.callback_query_handler(func=lambda c: c.data.startswith("set_dur:"))
    async def handle_set_duration(call):
        await bot.answer_callback_query(call.id)
        await _settings_flow(bot, call.message.chat.id, call=call)

    @bot.callback_query_handler(func=lambda c: c.data.startswith("set_num:"))
    async def handle_set_numbering(call):
        await bot.answer_callback_query(call.id)
        chat_id = call.message.chat.id
        kwargs = await _settings_flow(bot, chat_id, call=call)
        if kwargs:
            await _reporting_export_errors(chat_id, kwargs, lambda: export_playlist(bot, chat_id, **kwargs))

    async def _ensure_settings_then_export(chat_id: int, **export_kwargs):
        settings = await db.get_user_settings(chat_id)
        if settings["need_duration"] is None or settings["need_numbering"] is None:
            await _settings_flow(bot, chat_id, export_kwargs=export_kwargs)
            return
        await export_playlist(bot, chat_id, **export_kwargs)

    # Every way an export starts (link, search result, right after the first
    # settings) goes through here, so a failure always reaches the user.
    async def _reporting_export_errors(chat_id: int, export_kwargs: dict, run):
        message = export_kwargs.get("message")
        source = f"message: {message.text}" if message else f"kind: {export_kwargs.get('kind')}\nowner_uid: {export_kwargs.get('owner_uid')}"
        try:
            await run()
        except NotFoundError:
            log.warning(f"playlist not found [{chat_id}] {source}")
            if message:
                await bot.reply_to(message, "⚠️ Плейлист не найден. Проверьте ссылку или убедитесь, что плейлист не удалён")
            else:
                await bot.send_message(chat_id, "⚠️ Плейлист не найден")
        except Exception as e:
            print_error(e, chat_id)
            logged_in = bool(await db.get_ym_token(chat_id))
            error_id = await db.save_error(chat_id, str(e), f"{source}\nlogged_in: {logged_in}")
            if message:
                await _send_export_error(bot, message, e, "Проверьте правильность ссылки и попробуйте ещё раз.", _error_id=error_id)
                return
            service_error = _service_error_text(e)
            if service_error:
                await bot.send_message(chat_id, service_error, parse_mode="HTML", link_preview_options=types.LinkPreviewOptions(is_disabled=True))
            else:
                await bot.send_message(chat_id, f"❌ Ошибка экспорта. Код: <code>{error_id}</code>", parse_mode="HTML")

    # ── Login ─────────────────────────────────────────────────────────────────

    @bot.message_handler(commands=['login'])
    async def login(message):
        await _start_login(message.chat.id)

    @bot.callback_query_handler(func=lambda c: c.data == "relogin")
    async def relogin(call):
        await bot.answer_callback_query(call.id)
        await _start_login(call.message.chat.id)

    async def _start_login(chat_id: int):
        await bot.send_message(chat_id,
            "🔐 <b>Авторизация в Яндекс Музыке</b>\n\n"
            "Сейчас придёт ссылка и код — откройте ссылку, войдите в аккаунт и введите код. "
            "Если на этом устройстве вы ещё не вошли в Яндекс, сначала войдите в аккаунт.\n\n"
            "⚠️ Яндекс покажет длинный список разрешений — это нормально. Бот авторизуется "
            "через официальное приложение Яндекс.Музыки, которое имеет широкий набор прав. "
            "Используется только чтение плейлистов. Исходный код этого бота в <a href=\"https://github.com/YMusicExport/yme_classic_bot\">GitHub-репозитории</a>.\n\n"
            "Токен хранится в базе бота. Отозвать доступ можно в любой момент через /logout",
            parse_mode="HTML",
            link_preview_options=types.LinkPreviewOptions(is_disabled=True)
        )

        started = time.monotonic()

        async def on_code(code):
            log.info(f"ym login start [{chat_id}]")
            await bot.send_message(
                chat_id,
                f"🔗 Откройте {code.verification_url} и введите код <code>{code.user_code}</code>\n\n"
                f"Код действует {code.expires_in // 60} минут.",
                parse_mode="HTML",
            )

        try:
            token = await _device_login(on_code)
            await db.set_ym_token(chat_id, token)
            await bot.send_message(chat_id,
                "✅ <b>Авторизация успешна</b>\n\n"
                "Теперь все плейлисты будут экспортироваться напрямую через ваш аккаунт. Выход из аккаунта /logout",
                parse_mode="HTML"
            )
            log.info(f"ym login success [{chat_id}] in {time.monotonic() - started:.0f}s")
        except LoginCodeExpired:
            log.warning(f"ym login expired [{chat_id}] after {time.monotonic() - started:.0f}s")
            markup = types.InlineKeyboardMarkup()
            markup.add(types.InlineKeyboardButton("Получить новый код", callback_data="relogin"))
            await bot.send_message(
                chat_id,
                "⏱ Код истёк — он действует 5 минут. Получите новый код и попробуйте ещё раз.",
                reply_markup=markup,
            )
        except Exception as e:
            log.error(f"ym login error [{chat_id}] after {time.monotonic() - started:.0f}s: {e}")
            error_id = await db.save_error(chat_id, str(e))
            await bot.send_message(chat_id, f"❌ Ошибка авторизации. Код: <code>{error_id}</code>", parse_mode="HTML")

    @bot.message_handler(commands=['logout'])
    async def logout(message):
        chat_id = message.chat.id
        token = await db.get_ym_token(chat_id)
        if not token:
            await bot.send_message(chat_id, "Вы не авторизованы. Для авторизации /login")
            return
        await db.clear_ym_token(chat_id)
        log.info(f"ym logout [{chat_id}]")
        await bot.send_message(chat_id, "✅ Вы вышли из аккаунта Яндекс Музыки. Экспорт будет работать без авторизации")

    # ── Search ────────────────────────────────────────────────────────────────

    async def _do_search(chat_id: int, query: str):
        token = await db.get_ym_token(chat_id)
        if not token:
            await bot.send_message(chat_id,
                "🔍 Поиск по плейлистам доступен после авторизации. Используйте /login для входа в аккаунт Яндекс Музыки."
            )
            return

        client = await ClientAsync(token).init()

        q = query.lower().strip()
        if any(kw in q for kw in LIKES_KEYWORDS):
            markup = types.InlineKeyboardMarkup(row_width=1)
            markup.add(types.InlineKeyboardButton(
                "Мне нравится",
                callback_data=f"pl:{LIKES_PLAYLIST_KIND}:{client.me.account.uid}"
            ))
            await bot.send_message(chat_id, "🔍 Найдено плейлистов: 1", reply_markup=markup)
            return

        playlists = await client.users_playlists_list()
        matches = [p for p in (playlists or []) if q in (p.title or '').lower()]

        if not matches:
            await bot.send_message(chat_id, f"🔍 Плейлисты по запросу «{query}» не найдены")
            return

        markup = types.InlineKeyboardMarkup(row_width=1)
        for p in matches[:10]:
            markup.add(types.InlineKeyboardButton(
                f"{p.title} (треков: {p.track_count})",
                callback_data=f"pl:{p.kind}:{p.owner.uid}"
            ))

        await bot.send_message(chat_id,
            f"🔍 Найдено плейлистов: {len(matches)}" + (" (показаны первые 10)" if len(matches) > 10 else ""),
            reply_markup=markup
        )

    @bot.callback_query_handler(func=lambda c: c.data.startswith("pl:"))
    async def handle_playlist_callback(call):
        await bot.answer_callback_query(call.id)
        _, kind, owner_uid = call.data.split(":")
        chat_id = call.message.chat.id
        kwargs = {"kind": int(kind), "owner_uid": int(owner_uid)}
        await _reporting_export_errors(chat_id, kwargs, lambda: _ensure_settings_then_export(chat_id, **kwargs))

    # ── Export ────────────────────────────────────────────────────────────────

    @bot.message_handler(func=lambda m: True)
    async def handle_url(message):
        text = message.text or ""
        is_url = RE_UUID_PLAYLIST.search(text) or RE_OLD_PLAYLIST_URL.match(text)

        if not is_url:
            # Yandex errors here (451 for an unsupported account/region) must
            # reach the user too, not just the log.
            try:
                await _do_search(message.chat.id, text)
            except Exception as e:
                print_error(e, message.chat.id)
                error_id = await db.save_error(message.chat.id, str(e), f"search: {text[:200]}")
                await bot.send_message(
                    message.chat.id,
                    _service_error_text(e) or f"⚠️ Не удалось выполнить поиск. Попробуйте ещё раз.\n\nКод ошибки: <code>{error_id}</code>",
                    parse_mode="HTML",
                    link_preview_options=types.LinkPreviewOptions(is_disabled=True),
                )
            return

        await _reporting_export_errors(
            message.chat.id, {"message": message}, lambda: _ensure_settings_then_export(message.chat.id, message=message)
        )
