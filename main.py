import asyncio
import logging
import math
import os
import sqlite3
import time
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any
from dotenv import load_dotenv
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    WebAppInfo,
)
load_dotenv()
BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "taxi.sqlite3"
STATIC_INDEX = BASE_DIR / "index.html"
UPLOAD_DIR = BASE_DIR / "uploads"
UPLOAD_DIR.mkdir(exist_ok=True)

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
WEB_HOST = os.getenv("WEB_HOST", "0.0.0.0")
WEB_PORT = int(os.getenv("WEB_PORT", "8080"))
WEBAPP_URL = os.getenv("WEBAPP_URL", f"http://localhost:{WEB_PORT}/index.html")
ADMIN_IDS = {
    int(admin_id.strip())
    for admin_id in os.getenv("ADMIN_IDS", "8598163827").split(",")
    if admin_id.strip().isdigit()
}

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML)) if BOT_TOKEN else None
dp = Dispatcher()


SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    telegram_id INTEGER PRIMARY KEY,
    full_name TEXT NOT NULL,
    username TEXT,
    phone TEXT,
    role TEXT NOT NULL DEFAULT 'user',
    is_admin INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS drivers (
    telegram_id INTEGER PRIMARY KEY,
    full_name TEXT NOT NULL,
    username TEXT,
    phone TEXT,
    car_number TEXT,
    car_name TEXT,
    car_color TEXT,
    car_photo_path TEXT,
    is_approved INTEGER NOT NULL DEFAULT 0,
    is_online INTEGER NOT NULL DEFAULT 0,
    latitude REAL,
    longitude REAL,
    last_location_at TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS trips (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    driver_id INTEGER,
    status TEXT NOT NULL DEFAULT 'pending',
    pickup_lat REAL NOT NULL,
    pickup_lon REAL NOT NULL,
    dropoff_lat REAL NOT NULL,
    dropoff_lon REAL NOT NULL,
    pickup_address TEXT,
    dropoff_address TEXT,
    route_km REAL NOT NULL,
    driver_distance_km REAL,
    pickup_fee INTEGER NOT NULL,
    route_fee INTEGER NOT NULL,
    total_fee INTEGER NOT NULL,
    notes TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    accepted_at TEXT,
    completed_at TEXT,
    FOREIGN KEY(user_id) REFERENCES users(telegram_id),
    FOREIGN KEY(driver_id) REFERENCES drivers(telegram_id)
);
"""


def db_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


with closing(db_connection()) as conn:
    conn.executescript(SCHEMA)
    conn.commit()


def now_ts() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def full_name_from_message(message: Message) -> str:
    first_name = message.from_user.first_name or ""
    last_name = message.from_user.last_name or ""
    return f"{first_name} {last_name}".strip() or "Без имени"


def user_role(telegram_id: int) -> str:
    with closing(db_connection()) as conn:
        user = conn.execute(
            "SELECT role, is_admin FROM users WHERE telegram_id = ?",
            (telegram_id,),
        ).fetchone()
        driver = conn.execute(
            "SELECT is_approved FROM drivers WHERE telegram_id = ?",
            (telegram_id,),
        ).fetchone()
    if user and user["is_admin"]:
        return "admin"
    if driver and driver["is_approved"]:
        return "driver"
    return user["role"] if user else "user"


def ensure_user_record(telegram_id: int, full_name: str, username: str | None, role: str = "user") -> None:
    is_admin = 1 if telegram_id in ADMIN_IDS else 0
    role_value = "admin" if is_admin else role
    with closing(db_connection()) as conn:
        conn.execute(
            """
            INSERT INTO users (telegram_id, full_name, username, role, is_admin, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(telegram_id) DO UPDATE SET
                full_name = excluded.full_name,
                username = excluded.username,
                role = CASE WHEN users.role = 'admin' THEN 'admin' ELSE excluded.role END,
                is_admin = MAX(users.is_admin, excluded.is_admin),
                updated_at = excluded.updated_at
            """,
            (telegram_id, full_name, username, role_value, is_admin, now_ts()),
        )
        conn.commit()


def ensure_driver_record(telegram_id: int, full_name: str, username: str | None, approved: bool = False) -> None:
    with closing(db_connection()) as conn:
        conn.execute(
            """
            INSERT INTO drivers (telegram_id, full_name, username, is_approved, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(telegram_id) DO UPDATE SET
                full_name = excluded.full_name,
                username = excluded.username,
                is_approved = MAX(drivers.is_approved, excluded.is_approved),
                updated_at = excluded.updated_at
            """,
            (telegram_id, full_name, username, 1 if approved else 0, now_ts()),
        )
        conn.commit()


def share_contact_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📱 Отправить номер", request_contact=True)],
        ],
        resize_keyboard=True,
        one_time_keyboard=True,
    )


def app_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🚕 Заказать такси", web_app=WebAppInfo(url=WEBAPP_URL))]
        ]
    )


async def set_commands() -> None:
    if not bot:
        return
    await bot.set_my_commands(
        [
            BotCommand(command="start", description="Запустить бота"),
            BotCommand(command="add_driver", description="Админ: добавить таксиста"),
            BotCommand(command="drivers", description="Админ: список таксистов"),
        ]
    )


@dp.message(Command("start"))
async def handle_start(message: Message) -> None:
    telegram_id = message.from_user.id
    name = full_name_from_message(message)
    username = message.from_user.username

    ensure_user_record(telegram_id, name, username)

    with closing(db_connection()) as conn:
        driver = conn.execute(
            "SELECT is_approved, phone FROM drivers WHERE telegram_id = ?",
            (telegram_id,),
        ).fetchone()

    if telegram_id in ADMIN_IDS:
        welcome = (
            "👑 <b>Здравствуйте, администратор.</b>\n\n"
            "Сначала отправьте свой номер телефона, затем сможете открыть WebApp.\n"
            "Чтобы добавить таксиста: <code>/add_driver TELEGRAM_ID</code>"
        )
    elif driver and driver["is_approved"]:
        ensure_driver_record(telegram_id, name, username, approved=True)
        welcome = (
            "🚖 <b>Привет, вас добавили как таксиста.</b>\n\n"
            "Пожалуйста, отправьте свой номер телефона. После этого откроется WebApp, где можно"
            " включить геолокацию, заполнить данные машины и принимать заказы."
        )
    else:
        welcome = (
            "👋 <b>Добро пожаловать в сервис заказа такси.</b>\n\n"
            "Пожалуйста, отправьте свой номер телефона, чтобы мы сохранили ваш профиль и открыли"
            " кнопку для заказа такси."
        )

    await message.answer(welcome, reply_markup=share_contact_keyboard())


@dp.message(Command("add_driver"))
async def handle_add_driver(message: Message, command: CommandObject) -> None:
    if message.from_user.id not in ADMIN_IDS:
        await message.answer("Эта команда доступна только главному администратору.")
        return

    if not command.args or not command.args.strip().isdigit():
        await message.answer("Использование: <code>/add_driver 123456789</code>")
        return

    driver_id = int(command.args.strip())
    with closing(db_connection()) as conn:
        existing_user = conn.execute(
            "SELECT full_name, username FROM users WHERE telegram_id = ?",
            (driver_id,),
        ).fetchone()

    full_name = existing_user["full_name"] if existing_user else f"Driver {driver_id}"
    username = existing_user["username"] if existing_user else None
    ensure_driver_record(driver_id, full_name, username, approved=True)

    await message.answer(f"✅ Таксист <code>{driver_id}</code> добавлен в систему.")
    if bot:
        try:
            await bot.send_message(
                driver_id,
                "🚖 Вас добавили как таксиста. Нажмите /start и отправьте номер телефона.",
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not notify driver %s: %s", driver_id, exc)


@dp.message(Command("drivers"))
async def handle_drivers(message: Message) -> None:
    if message.from_user.id not in ADMIN_IDS:
        await message.answer("Эта команда доступна только главному администратору.")
        return

    with closing(db_connection()) as conn:
        rows = conn.execute(
            """
            SELECT telegram_id, full_name, phone, car_name, car_number, is_online, is_approved
            FROM drivers
            ORDER BY updated_at DESC
            """
        ).fetchall()

    if not rows:
        await message.answer("Пока нет добавленных таксистов.")
        return

    lines = ["<b>Таксисты:</b>"]
    for row in rows:
        status = "онлайн" if row["is_online"] else "оффлайн"
        approved = "подтвержден" if row["is_approved"] else "не подтвержден"
        lines.append(
            f"• <code>{row['telegram_id']}</code> — {row['full_name']} | {row['phone'] or 'без номера'}"
            f" | {row['car_name'] or 'машина не заполнена'} | {row['car_number'] or '-'}"
            f" | {status}, {approved}"
        )
    await message.answer("\n".join(lines))


@dp.message(F.contact)
async def handle_contact(message: Message) -> None:
    if not message.contact:
        return
    if message.contact.user_id != message.from_user.id:
        await message.answer("Пожалуйста, отправьте именно свой номер через кнопку Telegram.")
        return

    telegram_id = message.from_user.id
    phone = message.contact.phone_number
    name = full_name_from_message(message)
    username = message.from_user.username
    role = user_role(telegram_id)

    ensure_user_record(telegram_id, name, username, role="user")

    with closing(db_connection()) as conn:
        conn.execute(
            "UPDATE users SET phone = ?, updated_at = ? WHERE telegram_id = ?",
            (phone, now_ts(), telegram_id),
        )
        driver = conn.execute(
            "SELECT telegram_id FROM drivers WHERE telegram_id = ? AND is_approved = 1",
            (telegram_id,),
        ).fetchone()
        if driver:
            conn.execute(
                "UPDATE drivers SET phone = ?, updated_at = ? WHERE telegram_id = ?",
                (phone, now_ts(), telegram_id),
            )
        conn.commit()

    if driver:
        text = (
            "✅ Номер сохранён.\n\n"
            "Откройте приложение, включите геолокацию, укажите данные машины и можете принимать заказы."
        )
    else:
        text = (
            "✅ Номер сохранён в базе.\n\n"
            "<b>Заказать такси</b> — откройте приложение по кнопке ниже."
        )

    await message.answer(text, reply_markup=app_keyboard())


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def calculate_pricing(pickup: tuple[float, float], dropoff: tuple[float, float]) -> dict[str, Any]:
    with closing(db_connection()) as conn:
        drivers = conn.execute(
            """
            SELECT telegram_id, full_name, latitude, longitude, car_name, car_number
            FROM drivers
            WHERE is_approved = 1
              AND phone IS NOT NULL
              AND is_online = 1
              AND latitude IS NOT NULL
              AND longitude IS NOT NULL
              AND telegram_id NOT IN (
                  SELECT COALESCE(driver_id, -1)
                  FROM trips
                  WHERE status IN ('pending', 'accepted')
              )
            """
        ).fetchall()

    route_km = haversine_km(pickup[0], pickup[1], dropoff[0], dropoff[1])
    candidates: list[dict[str, Any]] = []
    for driver in drivers:
        distance = haversine_km(pickup[0], pickup[1], driver["latitude"], driver["longitude"])
        candidates.append(
            {
                "telegram_id": driver["telegram_id"],
                "full_name": driver["full_name"],
                "car_name": driver["car_name"],
                "car_number": driver["car_number"],
                "distance_km": distance,
            }
        )
    candidates.sort(key=lambda item: item["distance_km"])

    chosen = None
    for radius in (1.0, 3.0, 10.0):
        chosen = next((candidate for candidate in candidates if candidate["distance_km"] <= radius), None)
        if chosen:
            break

    if not chosen:
        return {
            "route_km": round(route_km, 2),
            "pickup_fee": 0,
            "route_fee": math.ceil(route_km * 1000),
            "total_fee": math.ceil(route_km * 1000),
            "driver_distance_km": None,
            "nearest_driver": None,
            "candidates": candidates[:5],
            "message": "Свободный таксист поблизости не найден."
        }

    driver_distance = chosen["distance_km"]
    pickup_fee = 5000 if driver_distance <= 1 else 5000 + math.ceil(driver_distance - 1) * 1000
    route_fee = math.ceil(route_km * 1000)
    total_fee = pickup_fee + route_fee
    return {
        "route_km": round(route_km, 2),
        "pickup_fee": pickup_fee,
        "route_fee": route_fee,
        "total_fee": total_fee,
        "driver_distance_km": round(driver_distance, 2),
        "nearest_driver": chosen,
        "candidates": candidates[:5],
        "message": "Стоимость рассчитана по расстоянию до клиента и длине поездки.",
    }


async def notify_drivers_for_trip(trip_id: int) -> None:
    if not bot:
        return

    with closing(db_connection()) as conn:
        trip = conn.execute(
            "SELECT * FROM trips WHERE id = ?",
            (trip_id,),
        ).fetchone()
        user = conn.execute(
            "SELECT full_name, phone FROM users WHERE telegram_id = ?",
            (trip["user_id"],),
        ).fetchone()
        drivers = conn.execute(
            """
            SELECT telegram_id, full_name, latitude, longitude
            FROM drivers
            WHERE is_approved = 1
              AND phone IS NOT NULL
              AND is_online = 1
              AND latitude IS NOT NULL
              AND longitude IS NOT NULL
            """
        ).fetchall()

    ranked = []
    for driver in drivers:
        distance = haversine_km(trip["pickup_lat"], trip["pickup_lon"], driver["latitude"], driver["longitude"])
        ranked.append((distance, driver))
    ranked.sort(key=lambda item: item[0])

    for distance, driver in ranked[:5]:
        try:
            await bot.send_message(
                driver["telegram_id"],
                (
                    "🆕 <b>Новый заказ</b>\n"
                    f"Клиент: {user['full_name']} ({user['phone'] or 'без номера'})\n"
                    f"Расстояние до клиента: {distance:.2f} км\n"
                    f"Стоимость: {trip['total_fee']} сум\n"
                    f"Маршрут: {trip['pickup_address'] or 'Точка A'} → {trip['dropoff_address'] or 'Точка B'}\n\n"
                    f"Чтобы принять заказ, откройте WebApp: {WEBAPP_URL}?trip={trip['id']}"
                ),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to notify driver %s: %s", driver["telegram_id"], exc)


async def index_handler(_: web.Request) -> web.Response:
    return web.FileResponse(STATIC_INDEX)


async def bootstrap_handler(request: web.Request) -> web.Response:
    user_id_raw = request.query.get("user_id", "0")
    user_id = int(user_id_raw) if user_id_raw.isdigit() else 0

    with closing(db_connection()) as conn:
        user = conn.execute("SELECT * FROM users WHERE telegram_id = ?", (user_id,)).fetchone()
        driver = conn.execute("SELECT * FROM drivers WHERE telegram_id = ?", (user_id,)).fetchone()
        trips = conn.execute(
            """
            SELECT t.*, d.full_name AS driver_name, d.car_name, d.car_number
            FROM trips t
            LEFT JOIN drivers d ON d.telegram_id = t.driver_id
            WHERE t.user_id = ? OR t.driver_id = ?
            ORDER BY t.created_at DESC
            LIMIT 20
            """,
            (user_id, user_id),
        ).fetchall()

    role = "admin" if user and user["is_admin"] else "driver" if driver and driver["is_approved"] else "user"
    return web.json_response(
        {
            "ok": True,
            "role": role,
            "profile": dict(user) if user else None,
            "driver": dict(driver) if driver else None,
            "trips": [dict(row) for row in trips],
            "webapp_url": WEBAPP_URL,
            "admin_ids": list(ADMIN_IDS),
        }
    )


async def calculate_handler(request: web.Request) -> web.Response:
    payload = await request.json()
    pickup = (float(payload["pickup_lat"]), float(payload["pickup_lon"]))
    dropoff = (float(payload["dropoff_lat"]), float(payload["dropoff_lon"]))
    pricing = calculate_pricing(pickup, dropoff)
    return web.json_response({"ok": True, **pricing})


async def create_trip_handler(request: web.Request) -> web.Response:
    payload = await request.json()
    user_id = int(payload["user_id"])
    pickup = (float(payload["pickup_lat"]), float(payload["pickup_lon"]))
    dropoff = (float(payload["dropoff_lat"]), float(payload["dropoff_lon"]))
    pricing = calculate_pricing(pickup, dropoff)

    with closing(db_connection()) as conn:
        conn.execute(
            """
            INSERT INTO trips (
                user_id, driver_id, status, pickup_lat, pickup_lon, dropoff_lat, dropoff_lon,
                pickup_address, dropoff_address, route_km, driver_distance_km,
                pickup_fee, route_fee, total_fee, notes, updated_at
            ) VALUES (?, NULL, 'pending', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user_id,
                pickup[0],
                pickup[1],
                dropoff[0],
                dropoff[1],
                payload.get("pickup_address"),
                payload.get("dropoff_address"),
                pricing["route_km"],
                pricing["driver_distance_km"],
                pricing["pickup_fee"],
                pricing["route_fee"],
                pricing["total_fee"],
                payload.get("notes"),
                now_ts(),
            ),
        )
        trip_id = conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
        conn.commit()

    await notify_drivers_for_trip(trip_id)
    return web.json_response({"ok": True, "trip_id": trip_id, **pricing})


async def accept_trip_handler(request: web.Request) -> web.Response:
    trip_id = int(request.match_info["trip_id"])
    payload = await request.json()
    driver_id = int(payload["driver_id"])

    with closing(db_connection()) as conn:
        trip = conn.execute("SELECT * FROM trips WHERE id = ?", (trip_id,)).fetchone()
        if not trip:
            return web.json_response({"ok": False, "error": "Заказ не найден."}, status=404)
        if trip["status"] != "pending":
            return web.json_response({"ok": False, "error": "Заказ уже принят."}, status=400)
        conn.execute(
            """
            UPDATE trips
            SET driver_id = ?, status = 'accepted', accepted_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (driver_id, now_ts(), now_ts(), trip_id),
        )
        conn.commit()
        user = conn.execute("SELECT telegram_id FROM users WHERE telegram_id = ?", (trip["user_id"],)).fetchone()
        driver = conn.execute("SELECT full_name, car_name, car_number FROM drivers WHERE telegram_id = ?", (driver_id,)).fetchone()

    if bot and user and driver:
        await bot.send_message(
            user["telegram_id"],
            (
                "✅ Ваш заказ принят.\n"
                f"Водитель: {driver['full_name']}\n"
                f"Машина: {driver['car_name'] or 'не указана'}\n"
                f"Номер машины: {driver['car_number'] or 'не указан'}"
            ),
        )

    return web.json_response({"ok": True})


async def list_open_trips_handler(_: web.Request) -> web.Response:
    with closing(db_connection()) as conn:
        trips = conn.execute(
            """
            SELECT t.*, u.full_name AS user_name, u.phone AS user_phone
            FROM trips t
            JOIN users u ON u.telegram_id = t.user_id
            WHERE t.status = 'pending'
            ORDER BY t.created_at DESC
            LIMIT 30
            """
        ).fetchall()
    return web.json_response({"ok": True, "trips": [dict(row) for row in trips]})


async def driver_location_handler(request: web.Request) -> web.Response:
    payload = await request.json()
    driver_id = int(payload["driver_id"])
    lat = float(payload["latitude"])
    lon = float(payload["longitude"])
    is_online = 1 if payload.get("is_online", True) else 0

    with closing(db_connection()) as conn:
        conn.execute(
            """
            UPDATE drivers
            SET latitude = ?, longitude = ?, is_online = ?, last_location_at = ?, updated_at = ?
            WHERE telegram_id = ?
            """,
            (lat, lon, is_online, now_ts(), now_ts(), driver_id),
        )
        conn.commit()

    return web.json_response({"ok": True})


async def driver_profile_handler(request: web.Request) -> web.Response:
    reader = await request.multipart()
    data: dict[str, Any] = {}
    photo_path = None

    while True:
        part = await reader.next()
        if part is None:
            break
        if part.name == "car_photo" and part.filename:
            extension = Path(part.filename).suffix or ".jpg"
            file_name = f"driver_{uuid.uuid4().hex}{extension}"
            target = UPLOAD_DIR / file_name
            with target.open("wb") as file_obj:
                while chunk := await part.read_chunk():
                    file_obj.write(chunk)
            photo_path = f"/uploads/{file_name}"
        else:
            data[part.name] = await part.text()

    driver_id = int(data["driver_id"])

    with closing(db_connection()) as conn:
        current = conn.execute(
            "SELECT car_photo_path FROM drivers WHERE telegram_id = ?",
            (driver_id,),
        ).fetchone()
        conn.execute(
            """
            UPDATE drivers
            SET car_number = ?, car_name = ?, car_color = ?,
                car_photo_path = ?, updated_at = ?
            WHERE telegram_id = ?
            """,
            (
                data.get("car_number"),
                data.get("car_name"),
                data.get("car_color"),
                photo_path or (current["car_photo_path"] if current else None),
                now_ts(),
                driver_id,
            ),
        )
        conn.commit()

    return web.json_response({"ok": True, "photo_path": photo_path})


async def create_app() -> web.Application:
    app = web.Application(client_max_size=10 * 1024 * 1024)
    app.router.add_get("/", index_handler)
    app.router.add_get("/index.html", index_handler)
    app.router.add_get("/api/bootstrap", bootstrap_handler)
    app.router.add_get("/api/trips/open", list_open_trips_handler)
    app.router.add_post("/api/trips/calculate", calculate_handler)
    app.router.add_post("/api/trips/create", create_trip_handler)
    app.router.add_post("/api/trips/{trip_id}/accept", accept_trip_handler)
    app.router.add_post("/api/driver/location", driver_location_handler)
    app.router.add_post("/api/driver/profile", driver_profile_handler)
    app.router.add_static("/uploads/", str(UPLOAD_DIR))
    return app


async def start_web_server() -> web.AppRunner:
    app = await create_app()
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, WEB_HOST, WEB_PORT)
    await site.start()
    logger.info("Web server started on %s:%s", WEB_HOST, WEB_PORT)
    return runner


async def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("Set BOT_TOKEN environment variable before запуском бота.")

    await set_commands()
    runner = await start_web_server()
    try:
        await dp.start_polling(bot)
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())