import os
import time
import sqlite3
import secrets
import string
import re
import logging
from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, types
from aiogram.utils import executor
from aiogram.types import ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove, InlineKeyboardMarkup, \
    InlineKeyboardButton
from mcrcon import MCRcon

# Настройка логирования
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

# Проверка наличия Pillow
try:
    from PIL import Image

    PIL_AVAILABLE = True
except Exception:
    PIL_AVAILABLE = False
    logger.warning("PIL not available. Image size validation will be skipped.")

load_dotenv()

# --- КОНФИГУРАЦИЯ ---
BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
RCON_IP = os.getenv("RCON_IP")
RCON_PORT = int(os.getenv("RCON_PORT", "25575"))
RCON_PASS = os.getenv("RCON_PASS")
SUPPORT_USER = os.getenv("SUPPORT_USER", "admin")
SKIN_HOST = os.getenv("SKIN_HOST", "skins.pancakemc.ru")
FILE_SERVER_PORT = int(os.getenv("FILE_SERVER_PORT", "8080"))
FILE_SERVER_BASE = f"http://{SKIN_HOST}:{FILE_SERVER_PORT}/"
SKINS_ROOT = os.getenv("SKINS_ROOT", "skins")
RULES_URL = os.getenv("RULES_URL", "https://example.com")  # Ссылка на правила

# Инициализация бота
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(bot)
DB_PATH = 'pancake_bot.db'
BANNED_PASSWORDS = {'123456', 'password', 'qwerty', '12345', '54321', '123456789', 'help', '123', '1234', '1234567',
                    '12345678'}


# --- БАЗА ДАННЫХ ---
def init_db():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    # Таблица пользователей
    cur.execute('''
    CREATE TABLE IF NOT EXISTS users (
        tg_id INTEGER PRIMARY KEY,
        message_id INTEGER,
        accepted_agreement INTEGER DEFAULT 0,
        nick TEXT,
        password TEXT,
        admin_confirm_status TEXT DEFAULT 'NO',
        last_request INTEGER DEFAULT 0,
        pending_message_id INTEGER,
        interface_message_id INTEGER,
        state TEXT,
        pm_target TEXT,
        skin_page INTEGER DEFAULT 1,
        skin_state TEXT,
        skin_tmp_name TEXT,
        last_bot_msg_id INTEGER
    )
    ''')
    # Таблица скинов
    cur.execute('''
    CREATE TABLE IF NOT EXISTS skins (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        tg_id INTEGER,
        name TEXT,
        file_id TEXT,
        created_at INTEGER
    )
    ''')
    # Миграции
    columns = [
        ("skin_page", "INTEGER DEFAULT 1"),
        ("skin_state", "TEXT"),
        ("skin_tmp_name", "TEXT"),
        ("pm_target", "TEXT"),
        ("last_bot_msg_id", "INTEGER")  # Для очистки истории
    ]
    for col_name, col_type in columns:
        try:
            cur.execute(f"ALTER TABLE users ADD COLUMN {col_name} {col_type}")
        except Exception as e:
            logger.debug(f"Column {col_name} already exists or error: {e}")
            pass
    conn.commit()
    conn.close()


def get_user(tg_id):
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute('SELECT * FROM users WHERE tg_id=?', (tg_id,))
    row = cur.fetchone()
    conn.close()
    return dict(row) if row else None


def ensure_user_row(tg_id):
    if not get_user(tg_id):
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute('INSERT INTO users (tg_id) VALUES (?)', (tg_id,))
        conn.commit()
        conn.close()


def update_user(tg_id, **kwargs):
    if not kwargs:
        return
    keys = ','.join([f"{k}=?" for k in kwargs.keys()])
    vals = list(kwargs.values())
    vals.append(tg_id)
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(f'UPDATE users SET {keys} WHERE tg_id=?', vals)
    conn.commit()
    conn.close()


# --- ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ---
def get_header():
    return f"🥞 <b>Pancake Project</b> | 🤖 <b>Syrup</b>\n"


def get_footer():
    return f"\n📞 ПОДДЕРЖКА: @{SUPPORT_USER}"


def sanitize_filename(name: str) -> str:
    keep = "-_.() abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    return "".join(c for c in name if c in keep).strip().replace(" ", "_")


def valid_skin_name(name: str) -> bool:
    return bool(re.fullmatch(r'[A-Za-z0-9]{1,32}', name))


def generate_password():
    length = secrets.choice(range(9, 15))
    alphabet = string.ascii_letters + string.digits + string.punctuation
    while True:
        pwd = ''.join(secrets.choice(alphabet) for _ in range(length))
        if (any(c.isalpha() for c in pwd) and any(c.isdigit() for c in pwd)
                and any(c in string.punctuation for c in pwd)
                and not any(banned in pwd.lower() for banned in BANNED_PASSWORDS)):
            return pwd


async def delete_message_safe(chat_id, message_id):
    """Безопасное удаление сообщения (игнорирует ошибки, если сообщения уже нет)"""
    if not message_id:
        return
    try:
        await bot.delete_message(chat_id, message_id)
    except Exception as e:
        logger.debug(f"Failed to delete message {message_id}: {e}")


async def clean_chat_history(tg_id, user_message=None):
    """
    Удаляет сообщение пользователя и последнее сообщение бота,
    записанное в last_bot_msg_id.
    """
    # 1. Удаляем сообщение юзера
    if user_message:
        await delete_message_safe(tg_id, user_message.message_id)

    # 2. Удаляем предыдущее сообщение бота (вопрос, приветствие и т.д.)
    user = get_user(tg_id)
    if user and user.get('last_bot_msg_id'):
        await delete_message_safe(tg_id, user['last_bot_msg_id'])
        update_user(tg_id, last_bot_msg_id=None)


# --- RCON ---
async def rcon_commands(commands, wait_between=0.2):
    try:
        responses = []
        with MCRcon(RCON_IP, RCON_PASS, port=RCON_PORT) as mcr:
            for cmd in commands:
                logger.debug(f"Executing RCON command: {cmd}")
                resp = mcr.command(cmd)
                responses.append(resp or "")
                if wait_between:
                    time.sleep(wait_between)
        return True, responses
    except Exception as e:
        logger.error(f"RCON error: {e}")
        return False, str(e)


def get_online_players_list():
    """Надежная функция для получения списка онлайн игроков"""
    try:
        with MCRcon(RCON_IP, RCON_PASS, port=RCON_PORT) as mcr:
            resp = mcr.command("list")
            logger.debug(f"RCON list response: {resp}")

            if not resp:
                logger.warning("Empty response from list command")
                return []

            # Удаляем цветовые коды (начинаются с §)
            clean_resp = re.sub(r'§[0-9a-fk-or]', '', resp)
            logger.debug(f"Cleaned response: {clean_resp}")

            # Ищем часть после двоеточия или после фразы "players online"
            players_part = ""
            if ':' in clean_resp:
                players_part = clean_resp.split(':', 1)[1].strip()
            elif 'online' in clean_resp.lower():
                # Разделяем по слову "online"
                parts = re.split(r'online', clean_resp, flags=re.IGNORECASE)
                if len(parts) > 1:
                    players_part = parts[1].strip()

            logger.debug(f"Players part: {players_part}")

            if not players_part:
                # Попробуем другой подход - ищем все возможные ники
                logger.debug("Trying fallback parsing method")
                # Ищем все слова, которые могут быть никами (3-16 символов, буквы, цифры, подчеркивание)
                potential_names = re.findall(r'\b[A-Za-z0-9_]{3,16}\b', clean_resp)
                logger.debug(f"Potential names found: {potential_names}")

                # Фильтруем служебные слова
                ignore_words = {'there', 'are', 'of', 'max', 'and', 'online', 'players', 'player'}
                filtered_names = [name for name in potential_names
                                  if name.lower() not in ignore_words
                                  and not name.isdigit()]
                logger.debug(f"Filtered names: {filtered_names}")
                return filtered_names

            # Разделяем по запятым или пробелам
            players = []
            if ',' in players_part:
                players = [p.strip() for p in players_part.split(',') if p.strip()]
            else:
                # Попробуем разделить по пробелам, но только для коротких строк
                parts = players_part.split()
                for part in parts:
                    if re.match(r'^[A-Za-z0-9_]{3,16}$', part):
                        players.append(part)

            logger.debug(f"Parsed players: {players}")

            # Дополнительная фильтрация
            valid_players = []
            for player in players:
                # Удаляем возможные скобки и другие символы
                clean_player = re.sub(r'[^\w]', '', player)
                if re.match(r'^[A-Za-z0-9_]{3,16}$', clean_player):
                    valid_players.append(clean_player)

            logger.debug(f"Valid players: {valid_players}")
            return valid_players

    except Exception as e:
        logger.error(f"Error getting online players: {e}", exc_info=True)
        return []


def is_player_online(nick: str):
    """Проверяет, находится ли игрок онлайн с учетом регистра"""
    players = get_online_players_list()
    # Ищем точное совпадение с учетом регистра
    result = any(p == nick for p in players)
    logger.debug(f"Checking if '{nick}' is online. Players list: {players}. Result: {result}")
    return result


# --- УПРАВЛЕНИЕ ИНТЕРФЕЙСОМ ---
async def refresh_interface(tg_id, text, reply_markup=None):
    """
    Создает или обновляет единое сообщение интерфейса.
    """
    user = get_user(tg_id)
    if not user:
        return

    current_msg_id = user.get('interface_message_id')
    full_text = get_header() + "\n" + text + get_footer()

    if current_msg_id:
        try:
            await bot.edit_message_text(
                text=full_text,
                chat_id=tg_id,
                message_id=current_msg_id,
                reply_markup=reply_markup,
                parse_mode='HTML'
            )
            return
        except Exception as e:
            logger.debug(f"Failed to edit interface message: {e}")
            # Если не удалось отредактировать, удаляем старое сообщение
            await delete_message_safe(tg_id, current_msg_id)

    # Отправляем новое сообщение
    try:
        sent_msg = await bot.send_message(
            chat_id=tg_id,
            text=full_text,
            reply_markup=reply_markup,
            parse_mode='HTML'
        )
        update_user(tg_id, interface_message_id=sent_msg.message_id)
    except Exception as e:
        logger.error(f"Failed to send interface: {e}")


# --- КЛАВИАТУРЫ ---
def start_kb():
    kb = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    kb.add(KeyboardButton('Да'))
    return kb


def repeat_kb():
    kb = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    kb.add(KeyboardButton('Повтор'))
    return kb


def main_menu_kb():
    kb = InlineKeyboardMarkup(row_width=2)
    kb.add(InlineKeyboardButton('🔐 Мои данные', callback_data='iface:data'))
    kb.add(InlineKeyboardButton('🎭 Скин', callback_data='iface:skin'))
    kb.add(InlineKeyboardButton('✉️ Написать игроку', callback_data='iface:pm'))
    kb.add(InlineKeyboardButton('👥 Онлайн', callback_data='iface:online'))
    return kb


def mydata_kb():
    kb = InlineKeyboardMarkup()
    kb.add(InlineKeyboardButton('🔄 Сменить пароль', callback_data='iface:change_pw'))
    kb.add(InlineKeyboardButton('⬅️ Назад', callback_data='iface:main'))
    return kb


def skin_menu_kb():
    kb = InlineKeyboardMarkup(row_width=1)
    kb.add(
        InlineKeyboardButton('📥 Загрузить скин', callback_data='skin:upload'),
        InlineKeyboardButton('👗 Гардероб', callback_data='skin:wardrobe:1'),
        InlineKeyboardButton('⬅️ Назад', callback_data='iface:main')
    )
    return kb


def skin_cancel_kb():
    kb = InlineKeyboardMarkup()
    kb.add(InlineKeyboardButton('⬅️ Отмена', callback_data='skin:cancel'))
    return kb


def back_kb(callback_data='iface:main'):
    kb = InlineKeyboardMarkup()
    kb.add(InlineKeyboardButton('⬅️ Назад', callback_data=callback_data))
    return kb


def wardrobe_kb(page: int, pages: int, subset):
    kb = InlineKeyboardMarkup(row_width=2)
    for s in subset:
        kb.add(InlineKeyboardButton(f"👁 {s[1]}", callback_data=f"skin:view:{s[0]}"))
    nav = []
    if page > 1:
        nav.append(InlineKeyboardButton('⬅️ Туда', callback_data=f'skin:wardrobe:{page - 1}'))
    if page < pages:
        nav.append(InlineKeyboardButton('Сюда ➡️', callback_data=f'skin:wardrobe:{page + 1}'))
    if nav:
        kb.row(*nav)
    kb.add(InlineKeyboardButton('⬅️ Назад', callback_data='iface:skin'))
    return kb


def skin_view_kb(skin_id, page):
    kb = InlineKeyboardMarkup(row_width=1)
    kb.add(InlineKeyboardButton('❌ Удалить', callback_data=f'skin:delete:{skin_id}:{page}'))
    kb.add(InlineKeyboardButton('⬅️ К списку', callback_data=f'skin:wardrobe:{page}'))
    return kb


def admin_inline(tg_id, nick):
    kb = InlineKeyboardMarkup()
    kb.add(InlineKeyboardButton('✅ ПРИНЯТЬ', callback_data=f'admin:{tg_id}:accept'),
           InlineKeyboardButton('❌ ОТКЛОНИТЬ', callback_data=f'admin:{tg_id}:reject'))
    return kb


# --- ХЕНДЛЕРЫ ---
@dp.message_handler(commands=['start'])
async def cmd_start(message: types.Message):
    tg_id = message.from_user.id
    ensure_user_row(tg_id)
    update_user(tg_id, state=None)
    # Чистим сообщение пользователя и старые ботовские
    await clean_chat_history(tg_id, message)
    user = get_user(tg_id)
    if user.get('admin_confirm_status') == 'YES':
        await refresh_interface(tg_id, "Рады видеть вас снова! Используйте меню ниже:", main_menu_kb())
        return
    text = f'Привет, {message.from_user.first_name}!\n\nХочешь к нам на проект? Нажимая кнопку "Да", ты соглашаешься с <a href="{RULES_URL}">правилами</a>.'
    msg = await message.answer(text, reply_markup=start_kb(), parse_mode='HTML')
    # Запоминаем это сообщение, чтобы удалить при нажатии "Да"
    update_user(tg_id, last_bot_msg_id=msg.message_id)


@dp.message_handler(lambda m: m.text == 'Да')
async def agree_handler(message: types.Message):
    tg_id = message.from_user.id
    ensure_user_row(tg_id)
    # Чистим "Да" и предыдущее приветствие
    await clean_chat_history(tg_id, message)
    update_user(tg_id, accepted_agreement=1, state='await_nick')
    msg = await message.answer('Отлично! Введи свой желаемый <b>игровой никнейм</b> (3-16 символов, буквы, цифры, _):',
                               parse_mode='HTML',
                               reply_markup=ReplyKeyboardRemove())
    # Запоминаем вопрос про ник
    update_user(tg_id, last_bot_msg_id=msg.message_id)


@dp.message_handler(lambda m: m.text == 'Повтор')
async def repeat_handler(message: types.Message):
    tg_id = message.from_user.id
    await clean_chat_history(tg_id, message)
    user = get_user(tg_id)
    if not user:
        await cmd_start(message)
        return

    # Сбрасываем состояние при нажатии "Повтор"
    update_user(tg_id, state=None)

    last_request = user.get('last_request') or 0
    now = int(time.time())

    # Проверка 24 часов (86400 секунд) - только если last_request != 0
    if last_request != 0 and now - last_request < 86400:
        # ВАЖНО: Добавляем repeat_kb() сюда, чтобы кнопка не исчезала!
        msg = await message.answer(
            '⏳ Нельзя отправлять заявку чаще раза в сутки. Попробуйте позже.',
            reply_markup=repeat_kb()
        )
        update_user(tg_id, last_bot_msg_id=msg.message_id)
        return

    # Если лимит прошел или сброшен
    update_user(tg_id, state='await_nick')
    msg = await message.answer(
        'Введи свой никнейм:',
        reply_markup=ReplyKeyboardRemove()
    )
    update_user(tg_id, last_bot_msg_id=msg.message_id)


@dp.message_handler(commands=['reset_limit'])
async def cmd_reset_limit(message: types.Message):
    if message.from_user.id != ADMIN_ID:
        return
    args = message.get_args()
    if not args:
        await message.reply("⚠️ Укажите ID пользователя.")
        return
    try:
        target_id = int(args.strip())
    except ValueError:
        await message.reply("❌ ID должен быть числом.")
        return

    # Полный сброс в БД
    update_user(target_id, last_request=0, admin_confirm_status='NO', state=None)

    # Удаляем старые сообщения у пользователя
    user = get_user(target_id)
    if user:
        if user.get('last_bot_msg_id'):
            await delete_message_safe(target_id, user.get('last_bot_msg_id'))
        if user.get('pending_message_id'):
            await delete_message_safe(target_id, user.get('pending_message_id'))

    # Отправляем пользователю кнопку "Повтор", чтобы он мог продолжить
    try:
        msg = await bot.send_message(
            target_id,
            "🔄 Лимиты сброшены администратором. Вы можете отправить заявку снова.",
            reply_markup=repeat_kb()
        )
        # Записываем ID сообщения, чтобы Syrup мог его удалить, когда нажмут "Повтор"
        update_user(target_id, last_bot_msg_id=msg.message_id)
        await message.reply(f"✅ Лимиты для {target_id} сброшены. Уведомление отправлено.")
    except Exception as e:
        logger.error(f"Не удалось отправить уведомление при сбросе: {e}")
        await message.reply(f"✅ Лимиты для {target_id} сброшены, но не удалось отправить уведомление.")


# --- ОБРАБОТКА ТЕКСТА ---
@dp.message_handler(content_types=['text'])
async def text_input_handler(message: types.Message):
    tg_id = message.from_user.id
    user = get_user(tg_id)
    if not user:
        return

    state = user.get('state')

    # 1. Регистрация (Ожидание ника)
    if state == 'await_nick':
        # Сначала чистим сообщение юзера с ником и вопрос бота
        await clean_chat_history(tg_id, message)
        nick = message.text.strip()

        # Более строгая валидация ника
        if not re.match(r'^[a-zA-Z0-9_]{3,16}$', nick):
            msg = await message.answer(
                "❌ Никнейм должен состоять из букв, цифр или _, длина 3-16 символов. Попробуй еще раз:")
            update_user(tg_id, last_bot_msg_id=msg.message_id)
            return

        now = int(time.time())
        if user.get('admin_confirm_status') == 'YES':
            return

        last_req = user.get('last_request') or 0
        if last_req != 0 and now - last_req < 86400:
            msg = await message.answer("Вы уже отправляли заявку сегодня. Попробуйте завтра.")
            update_user(tg_id, last_bot_msg_id=msg.message_id, state=None)
            return

        update_user(tg_id, nick=nick, last_request=now, state=None)

        # Сообщение ожидания. Оно будет висеть до решения админа.
        msg = await message.answer('✅ Твоя заявка отправлена администрации. Жди решения!')
        update_user(tg_id, pending_message_id=msg.message_id, last_bot_msg_id=None)

        # Уведомление админа
        admin_text = f'🔔 <b>Новая заявка</b>\n\nTG: {message.from_user.full_name} (ID: {tg_id})\nНик: <code>{nick}</code>'
        await bot.send_message(ADMIN_ID, admin_text, parse_mode='HTML', reply_markup=admin_inline(tg_id, nick))
        return

    # Если мы уже внутри интерфейса (юзер одобрен), сообщение удаляем просто так
    if user.get('admin_confirm_status') == 'YES':
        await delete_message_safe(tg_id, message.message_id)

    # 2. Отправка ЛС игроку
    if state == 'pm_write':
        target = user.get('pm_target')
        sender = user.get('nick')
        text = message.text.strip()

        if not text:
            await refresh_interface(tg_id, "⚠️ Пустое сообщение. Повторите.", back_kb('iface:main'))
            return

        # Очищаем состояние
        update_user(tg_id, state=None, pm_target=None)

        # Безопасное форматирование текста для RCON
        safe_text = text.replace('"', '\\"').replace('\\', '\\\\')

        # Используем правильную команду с sudo
        cmd = f'sudo {sender} msg {target} "{safe_text}"'
        logger.debug(f"Sending PM command: {cmd}")
        ok, resp = await rcon_commands([cmd])

        if ok:
            await refresh_interface(tg_id, f"✅ Сообщение отправлено игроку <b>{target}</b>:\n<i>{text}</i>",
                                    main_menu_kb())
        else:
            error_text = str(resp[0]) if isinstance(resp, list) else str(resp)
            logger.error(f"PM sending error: {error_text}")
            await refresh_interface(tg_id, f"❌ Ошибка отправки: {error_text}\n\nПопробуйте позже.",
                                    main_menu_kb())
        return

    # 3. Смена пароля
    if state == 'await_new_password':
        await delete_message_safe(tg_id, message.message_id)  # Удаляем сообщение с паролем

        new_pw = message.text.strip()
        if (len(new_pw) < 8 or new_pw.lower() in BANNED_PASSWORDS or ' ' in new_pw
                or not any(c.isalpha() for c in new_pw)
                or not any(c.isdigit() for c in new_pw)
                or not any(c in string.punctuation for c in new_pw)):
            await refresh_interface(tg_id,
                                    "⚠️ Пароль слишком простой. Должен содержать:\n- Минимум 8 символов\n- Буквы, цифры и спецсимволы\n- Не должен содержать пробелов\n\nПридумайте другой:",
                                    mydata_kb())
            return

        nick = user.get('nick')
        # КРИТИЧЕСКИ ВАЖНО: Проверяем онлайн статус перед сменой пароля
        if is_player_online(nick):
            update_user(tg_id, state=None)
            await refresh_interface(tg_id,
                                    "❌ Нельзя менять пароль, пока вы в игре. Выйдите из игры и попробуйте снова.",
                                    mydata_kb())
            return

        ok, err = await rcon_commands([f'authme changepassword {nick} {new_pw}'])
        update_user(tg_id, state=None)  # Сбрасываем состояние перед ответом

        if ok:
            update_user(tg_id, password=new_pw)
            await refresh_interface(tg_id, f"✅ Пароль успешно изменен!\n\nНовый пароль: <code>{new_pw}</code>",
                                    mydata_kb())
        else:
            # Пытаемся зарегистрировать заново
            ok2, err2 = await rcon_commands([
                f'authme unregister {nick}',
                f'authme register {nick} {new_pw}'
            ])
            if ok2:
                update_user(tg_id, password=new_pw)
                await refresh_interface(tg_id,
                                        f"✅ Пароль успешно изменен (перерегистрация)!\n\nНовый пароль: <code>{new_pw}</code>",
                                        mydata_kb())
            else:
                error_text = str(err2[0]) if isinstance(err2, list) else str(err2)
                await refresh_interface(tg_id, f"❌ Ошибка смены пароля: {error_text}", mydata_kb())
        return

    # 4. Название скина
    if state == 'skin_upload_name':
        name = message.text.strip()
        if not valid_skin_name(name):
            await refresh_interface(tg_id, "⚠️ Недопустимое название. Только латиница и цифры, длина 1-32 символа.",
                                    skin_cancel_kb())
            return

        # Проверяем, нет ли уже скина с таким именем у этого пользователя
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute('SELECT COUNT(*) FROM skins WHERE tg_id=? AND name=?', (tg_id, name))
        count = cur.fetchone()[0]
        conn.close()

        if count > 0:
            await refresh_interface(tg_id, f"❌ Скин с названием '{name}' уже существует. Придумайте другое название:",
                                    skin_cancel_kb())
            return

        update_user(tg_id, skin_tmp_name=name, state='skin_upload_file')
        await refresh_interface(tg_id,
                                f"Название: <b>{name}</b> принято.\n\nТеперь отправьте файл скина <b>как документ</b> (.png, 64x64).",
                                skin_cancel_kb())
        return


# --- ОБРАБОТКА ФАЙЛОВ ---
@dp.message_handler(content_types=['document'])
async def doc_handler(message: types.Message):
    tg_id = message.from_user.id
    # Сразу удаляем сообщение с файлом, чтобы не засорять чат
    await delete_message_safe(tg_id, message.message_id)

    user = get_user(tg_id)
    if not user or user.get('state') != 'skin_upload_file':
        return

    name = user.get('skin_tmp_name')
    if not name:
        update_user(tg_id, state=None)
        await refresh_interface(tg_id, "❌ Ошибка состояния. Попробуйте загрузить скин заново.", skin_menu_kb())
        return

    if not message.document.file_name.lower().endswith('.png'):
        await refresh_interface(tg_id, "❌ Это не PNG файл. Отправьте файл с расширением .png.", skin_cancel_kb())
        return

    nick = user.get('nick')
    safe_nick = sanitize_filename(nick)
    player_dir = os.path.join(SKINS_ROOT, safe_nick)
    os.makedirs(player_dir, exist_ok=True)

    # Проверяем, нет ли уже файла с таким именем
    filename = f"{safe_nick}_{name}.png"
    filepath = os.path.join(player_dir, filename)

    # Если файл существует, добавляем timestamp
    if os.path.exists(filepath):
        filename = f"{safe_nick}_{name}_{int(time.time())}.png"
        filepath = os.path.join(player_dir, filename)

    try:
        await message.document.download(destination_file=filepath)
        logger.info(f"File downloaded to: {filepath}")
    except Exception as e:
        logger.error(f"Error downloading file: {e}")
        await refresh_interface(tg_id, "❌ Ошибка скачивания файла. Попробуйте снова.", skin_cancel_kb())
        return

    # Проверка размера изображения
    if PIL_AVAILABLE:
        try:
            with Image.open(filepath) as img:
                if img.size != (64, 64):
                    os.remove(filepath)
                    await refresh_interface(tg_id,
                                            f"❌ Неверный размер изображения: {img.size}. Требуется 64x64 пикселей.",
                                            skin_cancel_kb())
                    return
        except Exception as e:
            logger.error(f"Error validating image: {e}")
            os.remove(filepath)
            await refresh_interface(tg_id, "❌ Файл поврежден или не является корректным PNG изображением.",
                                    skin_cancel_kb())
            return

    url = f"{FILE_SERVER_BASE}/{safe_nick}/{filename}"
    sr_name = f"{safe_nick}_{name}_{int(time.time())}"

    # Выполняем команду на сервере
    ok, resp = await rcon_commands([f'sr createcustom {sr_name} "{url}"'])

    # Сохраняем в базу данных
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute('INSERT INTO skins (tg_id, name, file_id, created_at) VALUES (?, ?, ?, ?)',
                (tg_id, name, filename, int(time.time())))
    conn.commit()
    conn.close()

    # Сбрасываем состояние
    update_user(tg_id, state=None, skin_tmp_name=None)

    if ok:
        success_text = f"✅ Скин <b>{name}</b> успешно загружен!\n\n⚙️ <b>Команда для установки:</b>\n<code>/skin set {url}</code>"
    else:
        error_text = str(resp[0]) if isinstance(resp, list) else str(resp)
        success_text = f"⚠️ Скин сохранен локально, но возникла ошибка при регистрации на сервере:\n{error_text}\n\n⚙️ <b>Команда для ручной установки:</b>\n<code>/skin set {url}</code>"

    await refresh_interface(tg_id, success_text, skin_menu_kb())


# --- CALLBACK ХЕНДЛЕРЫ ---
@dp.callback_query_handler(lambda c: c.data.startswith('iface:'))
async def interface_nav(call: types.CallbackQuery):
    action = call.data.split(':')[1]
    tg_id = call.from_user.id
    user = get_user(tg_id)

    if not user or user.get('admin_confirm_status') != 'YES':
        await call.answer('❗ Интерфейс доступен только после подтверждения заявки', show_alert=True)
        return

    if action == 'main':
        update_user(tg_id, state=None)
        await refresh_interface(tg_id, "🏠 <b>Главное меню</b>", main_menu_kb())
    elif action == 'data':
        nick = user.get('nick', 'Неизвестно')
        pwd = user.get('password', 'Не установлен')
        text = f"🔐 <b>Ваши данные</b>\n\n👤 Никнейм: <code>{nick}</code>\n🔑 Пароль: <code>{pwd}</code>"
        await refresh_interface(tg_id, text, mydata_kb())
    elif action == 'change_pw':
        update_user(tg_id, state='await_new_password')
        await refresh_interface(tg_id,
                                "🔑 <b>Смена пароля</b>\n\nВведите новый пароль (минимум 8 символов, буквы, цифры и спецсимволы):",
                                back_kb('iface:data'))
    elif action == 'skin':
        await refresh_interface(tg_id, "🎭 <b>Управление скинами</b>", skin_menu_kb())
    elif action == 'online':
        players = get_online_players_list()
        count = len(players)

        if count == 0:
            p_list = "📭 Никого нет онлайн"
        else:
            p_list = "\n".join([f"• <code>{p}</code>" for p in players])

        text = f"👥 <b>Онлайн</b>: {count} чел.\n\n{p_list}"
        kb = InlineKeyboardMarkup()
        kb.add(InlineKeyboardButton("🔄 Обновить", callback_data="iface:online"))
        kb.add(InlineKeyboardButton("⬅️ Назад", callback_data="iface:main"))
        await refresh_interface(tg_id, text, kb)
    elif action == 'pm':
        players = get_online_players_list()
        logger.debug(f"Players for PM selection: {players}")
        sender_nick = user.get('nick')

        # Фильтруем список, исключая самого отправителя
        players_filtered = [p for p in players if p != sender_nick]
        logger.debug(f"Filtered players (excluding self): {players_filtered}")

        if not players_filtered:
            if not players:
                text = "📭 Никого нет онлайн"
            else:
                text = "📭 Нет других игроков онлайн (вы не можете написать самому себе)"
            await refresh_interface(tg_id, text, back_kb('iface:main'))
            return

        kb = InlineKeyboardMarkup(row_width=2)
        for p in players_filtered:
            kb.insert(InlineKeyboardButton(p, callback_data=f'pm_select:{p}'))
        kb.add(InlineKeyboardButton("⬅️ Отмена", callback_data="iface:main"))
        await refresh_interface(tg_id, "✉️ <b>Написать игроку</b>\n\nВыберите получателя:", kb)

    await call.answer()


@dp.callback_query_handler(lambda c: c.data.startswith('pm_select:'))
async def pm_select_target(call: types.CallbackQuery):
    target = call.data.split(':')[1]
    tg_id = call.from_user.id
    user = get_user(tg_id)

    if not user or user.get('nick') == target:
        await call.answer('❌ Нельзя отправить сообщение самому себе', show_alert=True)
        return

    update_user(tg_id, state='pm_write', pm_target=target)
    await refresh_interface(call.from_user.id,
                            f"📝 <b>Отправка сообщения</b>\n\nПолучатель: <b>{target}</b>\n\nВведите ваше сообщение:",
                            back_kb('iface:pm'))
    await call.answer()


@dp.callback_query_handler(lambda c: c.data.startswith('skin:'))
async def skin_actions(call: types.CallbackQuery):
    parts = call.data.split(':')
    action = parts[1]
    tg_id = call.from_user.id
    user = get_user(tg_id)

    if not user or user.get('admin_confirm_status') != 'YES':
        await call.answer('❗ Доступно только после подтверждения заявки', show_alert=True)
        return

    if action == 'upload':
        update_user(tg_id, state='skin_upload_name')
        await refresh_interface(tg_id,
                                "🎨 <b>Загрузка скина</b>\n\nВведите название скина (только латиница и цифры, 1-32 символа):",
                                skin_cancel_kb())
    elif action == 'cancel':
        update_user(tg_id, state=None, skin_tmp_name=None)
        await refresh_interface(tg_id, "❌ Действие отменено.", skin_menu_kb())
    elif action == 'wardrobe':
        page = int(parts[2]) if len(parts) > 2 else 1
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute('SELECT id, name, file_id FROM skins WHERE tg_id=? ORDER BY id DESC', (tg_id,))
        skins = cur.fetchall()
        conn.close()

        if not skins:
            await refresh_interface(tg_id, "📭 <b>Ваш гардероб пуст</b>\n\nЗагрузите свой первый скин!", skin_menu_kb())
            return

        PER_PAGE = 5
        total_pages = max(1, (len(skins) + PER_PAGE - 1) // PER_PAGE)
        page = max(1, min(page, total_pages))
        subset = skins[(page - 1) * PER_PAGE: page * PER_PAGE]

        text = f"👗 <b>Гардероб (Стр. {page}/{total_pages})</b>\n\n"
        for i, skin in enumerate(subset, 1):
            text += f"{i}. {skin[1]}\n"

        await refresh_interface(tg_id, text, wardrobe_kb(page, total_pages, subset))
    elif action == 'view':
        skin_id = int(parts[2])
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute('SELECT name, file_id FROM skins WHERE id=? AND tg_id=?', (skin_id, tg_id))
        row = cur.fetchone()
        conn.close()

        if not row:
            await call.answer('❌ Скин не найден', show_alert=True)
            return

        name, file_id = row
        nick = user.get('nick')
        safe_nick = sanitize_filename(nick)
        url = f"{FILE_SERVER_BASE}/{safe_nick}/{file_id}"

        text = f"🧥 <b>Скин: {name}</b>\n\n" \
               f"⚙️ <b>Команда для установки:</b>\n<code>/skin set {url}</code>"

        await refresh_interface(tg_id, text, skin_view_kb(skin_id, 1))
    elif action == 'delete':
        skin_id = int(parts[2])
        page = int(parts[3]) if len(parts) > 3 else 1

        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute('SELECT file_id, name FROM skins WHERE id=? AND tg_id=?', (skin_id, tg_id))
        row = cur.fetchone()

        if row:
            file_id, name = row
            cur.execute('DELETE FROM skins WHERE id=?', (skin_id,))
            conn.commit()

            # Удаляем файл с диска
            try:
                nick = user.get('nick')
                safe_nick = sanitize_filename(nick)
                filepath = os.path.join(SKINS_ROOT, safe_nick, file_id)
                if os.path.exists(filepath):
                    os.remove(filepath)
                    logger.info(f"Deleted skin file: {filepath}")
            except Exception as e:
                logger.error(f"Error deleting skin file: {e}")

        conn.close()

        await call.answer(f'✅ Скин "{name}" удален')

        # Обновляем гардероб на текущей странице
        call.data = f"skin:wardrobe:{page}"
        await skin_actions(call)

    await call.answer()


@dp.callback_query_handler(lambda c: c.data.startswith('admin:'))
async def admin_action_handler(call: types.CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        await call.answer('🔒 Только для администраторов', show_alert=True)
        return

    parts = call.data.split(':')
    target_id = int(parts[1])
    action = parts[2]

    user = get_user(target_id)
    if not user:
        await call.answer('❌ Пользователь не найден', show_alert=True)
        return

    nick = user.get('nick')
    if not nick:
        await call.answer('❌ Никнейм не указан', show_alert=True)
        return

    if action == 'reject':
        update_user(target_id, admin_confirm_status='NO', state=None)

        # Обновляем сообщение админа
        await bot.edit_message_text(
            f"{call.message.text}\n\n❌ <b>ОТКЛОНЕНО</b>",
            chat_id=ADMIN_ID,
            message_id=call.message.message_id,
            parse_mode='HTML'
        )

        # Удаляем сообщение "на рассмотрении" у юзера
        if user.get('pending_message_id'):
            await delete_message_safe(target_id, user.get('pending_message_id'))

        # Отправляем уведомление пользователю
        try:
            msg = await bot.send_message(
                target_id,
                "😔 Ваша заявка отклонена администрацией.\n\nПопробуйте подать заявку снова завтра.",
                reply_markup=repeat_kb()
            )
            update_user(target_id, last_bot_msg_id=msg.message_id)
        except Exception as e:
            logger.error(f"Failed to send rejection message: {e}")

        await call.answer('✅ Заявка отклонена')

    elif action == 'accept':
        pwd = generate_password()
        commands = [f'whitelist add {nick}', f'authme register {nick} {pwd}', f'lp user {nick} parent add default']
        ok, resp = await rcon_commands(commands)

        if not ok:
            error_text = str(resp[0]) if isinstance(resp, list) else str(resp)
            await call.answer(f"❌ Ошибка RCON: {error_text}", show_alert=True)
            return

        # Обновляем статус пользователя
        update_user(target_id, admin_confirm_status='YES', password=pwd, state=None)

        # Обновляем сообщение админа
        await bot.edit_message_text(
            f"{call.message.text}\n\n✅ <b>ПРИНЯТО</b>\nПароль: <code>{pwd}</code>",
            chat_id=ADMIN_ID,
            message_id=call.message.message_id,
            parse_mode='HTML'
        )

        # Удаляем сообщение "на рассмотрении" у юзера
        if user.get('pending_message_id'):
            await delete_message_safe(target_id, user.get('pending_message_id'))

        # Отправляем приветственное сообщение и интерфейс
        welcome_text = f"🎉 <b>Добро пожаловать в Pancake Project!</b>\n\n" \
                       f"👤 Ваш ник: <code>{nick}</code>\n" \
                       f"🔑 Ваш пароль: <code>{pwd}</code>\n\n" \
                       f"🎮 Чтобы войти в игру, используйте эти данные.\n" \
                       f"💡 Пароль можно изменить в интерфейсе бота."

        await refresh_interface(target_id, welcome_text, main_menu_kb())

        await call.answer('✅ Заявка принята')


if __name__ == '__main__':
    logger.info("=== Pancake Bot Starting ===")
    logger.info(f"RCON Connection: {RCON_IP}:{RCON_PORT}")
    logger.info(f"File Server Base: {FILE_SERVER_BASE}")
    logger.info(f"Skins Root: {os.path.abspath(SKINS_ROOT)}")

    # Создаем директорию для скинов
    os.makedirs(SKINS_ROOT, exist_ok=True)
    logger.info(f"Skins directory created/verified")

    # Инициализация БД
    init_db()
    logger.info("Database initialized")

    logger.info("Bot is running. Press Ctrl+C to stop.")
    executor.start_polling(dp, skip_updates=True)
