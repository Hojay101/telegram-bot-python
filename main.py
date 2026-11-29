import os
import time
import telebot
from dotenv import load_dotenv
from commands import register_commands

load_dotenv()

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
if not TOKEN:
    raise RuntimeError("Missing TELEGRAM_BOT_TOKEN environment variable.")

bot = telebot.TeleBot(TOKEN)
register_commands(bot)

try:
    bot.delete_webhook(drop_pending_updates=True)
except Exception:
    pass

while True:
    try:
        bot.infinity_polling(
            skip_pending=False,
            timeout=20,
            long_polling_timeout=20,
        )
    except Exception as exc:
        print(f"[polling error] {exc}", flush=True)
        time.sleep(3)
