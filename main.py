# bot.py — Telegram VPN бот (3x-ui, HAP, ЮKassa, вебхуки)
import asyncio, logging, uuid, json
from datetime import datetime, timedelta
import aiosqlite
from aiohttp import web
from aiogram import Bot, Dispatcher, types
from aiogram.filters import Command
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.webhook.aiohttp_server import SimpleRequestHandler
from yookassa import Configuration, Payment
from yookassa.domain.notification import WebhookNotification

# ========== ЗАПОЛНИТЕ СВОИ ДАННЫЕ ==========
BOT_TOKEN = "ТОКЕН_БОТА"
PANEL_URL = "https://ваш_домен:порт"         # например https://1.2.3.4:54321
PANEL_USER = "admin"
PANEL_PASS = "пароль_панели"
SHOP_ID = "ваш_shopId_из_ЮKassa"
SECRET_KEY = "live_секретный_ключ"
INBOUND_ID = 1                              # ID inbound из панели
# ===========================================

SUBSCRIPTION_PRICE = 299
SUBSCRIPTION_DAYS = 30
DB_PATH = "vpn_bot.db"
WEBHOOK_HOST = ""                           # заполнится из аргументов
PORT = 8080

Configuration.account_id = SHOP_ID
Configuration.secret_key = SECRET_KEY

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

# ---------------------- БАЗА ДАННЫХ ----------------------
async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                full_name TEXT,
                registered_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                subscription_expiry TIMESTAMP,
                panel_uuid TEXT,
                is_active BOOLEAN DEFAULT 0)""")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS payments (
                payment_id TEXT PRIMARY KEY,
                user_id INTEGER,
                amount REAL,
                status TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                paid_at TIMESTAMP)""")
        await db.commit()

# ---------------------- 3X-UI API ----------------------
class XUIPanel:
    def __init__(self):
        self.base_url = PANEL_URL.rstrip("/")
        self.session = None

    async def login(self):
        import aiohttp
        self.session = aiohttp.ClientSession()
        async with self.session.post(f"{self.base_url}/login",
                json={"username": PANEL_USER, "password": PANEL_PASS}) as resp:
            if resp.status != 200:
                raise Exception("Не удалось войти в панель 3x-ui")
            self.session.cookie_jar.update_cookies(resp.cookies)

    async def add_client(self, email, uuid_str, days):
        expiry = datetime.now() + timedelta(days=days)
        payload = {
            "id": INBOUND_ID,
            "settings": json.dumps({
                "clients": [{
                    "email": email,
                    "id": uuid_str,
                    "alterId": 0,
                    "totalGB": 0,
                    "expiryTime": int(expiry.timestamp() * 1000),
                    "enable": True,
                    "tgId": "",
                    "subId": ""
                }]
            })
        }
        async with self.session.post(f"{self.base_url}/panel/api/inbounds/addClient", json=payload) as resp:
            data = await resp.json()
            if data.get("success"):
                return data["obj"]
            raise Exception(f"Ошибка добавления: {data.get('msg')}")

    async def get_subscription_url(self, uuid_str):
        return f"{self.base_url}/sub/{uuid_str}"

    async def close(self):
        if self.session:
            await self.session.close()

# ---------------------- ТУТОРИАЛ ----------------------
TUTORIAL = """
🎉 <b>VPN готов!</b>

<b>📲 Установите HAP:</b>
• <a href='https://apps.apple.com/app/hap/id...'>iOS</a> | <a href='https://play.google.com/store/apps/details?id=...'>Android</a>
• Скачать APK с сайта: https://hap.app

<b>⚙️ Подключение:</b>
1. Откройте HAP → «Добавить подписку» или «Импорт».
2. Вставьте эту ссылку:
<code>{subscription_url}</code>
3. Нажмите «Сохранить» и «Подключиться».

⏳ Доступна до <b>{expiry_date}</b>.
Поддержка: @YourSupportUsername
"""

# ---------------------- КОМАНДЫ ----------------------
@dp.message(Command("start"))
async def start(msg: types.Message):
    uid = msg.from_user.id
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT subscription_expiry, is_active FROM users WHERE user_id=?", (uid,))
        row = await cur.fetchone()
        if row and row[1] and row[0] and datetime.fromisoformat(row[0]) > datetime.now():
            await msg.answer("✅ У вас уже есть активная подписка.\nПродлить — /buy")
            return
    await msg.answer(f"👋 Привет! VPN за {SUBSCRIPTION_PRICE}₽/мес.\nОплата через СБП (без карт).\nЖми /buy")

@dp.message(Command("buy"))
async def buy(msg: types.Message):
    uid = msg.from_user.id
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT payment_id FROM payments WHERE user_id=? AND status='pending'", (uid,))
        if await cur.fetchone():
            await msg.answer("⏳ У вас уже есть неоплаченный счёт. Дождитесь или проверьте /buy позже.")
            return

    payment = Payment.create({
        "amount": {"value": f"{SUBSCRIPTION_PRICE}.00", "currency": "RUB"},
        "confirmation": {"type": "embedded"},
        "capture": True,
        "description": f"VPN подписка {SUBSCRIPTION_DAYS} дней",
        "metadata": {"user_id": uid},
        "payment_method_data": {"type": "sbp"}
    })

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT OR REPLACE INTO payments VALUES (?,?,?,?,CURRENT_TIMESTAMP,NULL)",
                         (payment.id, uid, SUBSCRIPTION_PRICE, "pending"))
        await db.commit()

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💳 Оплатить через СБП", url=payment.confirmation.confirmation_url)],
        [InlineKeyboardButton(text="🔄 Проверить оплату", callback_data=f"check_{payment.id}")]
    ])
    await msg.answer(f"💸 Счёт на {SUBSCRIPTION_PRICE}₽.\nНажмите кнопку для оплаты через СБП.", reply_markup=kb)

@dp.callback_query(lambda c: c.data.startswith("check_"))
async def check_payment(call: types.CallbackQuery):
    pid = call.data.split("_")[1]
    payment = Payment.find_one(pid)
    if payment.status == "succeeded":
        await activate(int(payment.metadata["user_id"]), pid)
        await call.message.edit_text("✅ Оплата прошла! Подписка активирована.")
    elif payment.status == "pending":
        await call.answer("Платёж ещё в обработке.", show_alert=True)
    else:
        await call.message.edit_text("❌ Платёж не удался. Попробуйте /buy ещё раз.")

async def activate(user_id, payment_id):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE payments SET status='succeeded', paid_at=CURRENT_TIMESTAMP WHERE payment_id=?", (payment_id,))
        cur = await db.execute("SELECT panel_uuid FROM users WHERE user_id=?", (user_id,))
        row = await cur.fetchone()
        if row and row[0]:
            uid = row[0]
        else:
            uid = str(uuid.uuid4())
            await db.execute("INSERT OR REPLACE INTO users (user_id, panel_uuid, is_active) VALUES (?,?,1)", (user_id, uid))
        expiry = datetime.now() + timedelta(days=SUBSCRIPTION_DAYS)
        await db.execute("UPDATE users SET subscription_expiry=?, is_active=1 WHERE user_id=?", (expiry.isoformat(), user_id))
        await db.commit()

    panel = XUIPanel()
    try:
        await panel.login()
        await panel.add_client(f"user_{user_id}", uid, SUBSCRIPTION_DAYS)
        sub_url = await panel.get_subscription_url(uid)
    finally:
        await panel.close()

    await bot.send_message(user_id, TUTORIAL.format(subscription_url=sub_url, expiry_date=expiry.strftime("%d.%m.%Y %H:%M")))

# ---------------------- ВЕБХУК ЮKASSA ----------------------
async def yookassa_handler(request):
    if request.method == 'POST':
        body = await request.json()
        try:
            notif = WebhookNotification(body)
            if notif.object.status == 'succeeded':
                await activate(int(notif.object.metadata["user_id"]), notif.object.id)
        except Exception as e:
            logging.error(f"YooKassa webhook error: {e}")
        return web.Response(status=200)
    return web.Response(status=405)

# ---------------------- ЗАПУСК ----------------------
async def main():
    global WEBHOOK_HOST
    import sys
    if len(sys.argv) > 1:
        WEBHOOK_HOST = sys.argv[1]
    else:
        print("❌ Укажите вебхук URL аргументом: python bot.py https://your-ngrok-or-domain.app")
        return

    await init_db()
    logging.basicConfig(level=logging.INFO)

    app = web.Application()
    # Telegram webhook
    tg_path = "/webhook"
    SimpleRequestHandler(dispatcher=dp, bot=bot).register(app, path=tg_path)
    full_tg = f"{WEBHOOK_HOST}{tg_path}"
    await bot.set_webhook(full_tg)
    logging.info(f"Telegram webhook: {full_tg}")

    # YooKassa webhook
    yk_path = "/yookassa"
    app.router.add_post(yk_path, yookassa_handler)
    logging.info(f"YooKassa webhook: {WEBHOOK_HOST}{yk_path}")

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '0.0.0.0', PORT)
    await site.start()
    logging.info(f"Сервер на порту {PORT}")

    await asyncio.Event().wait()

if __name__ == "__main__":
    asyncio.run(main())