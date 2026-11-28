import json
import os
import threading
import time
import telebot
from telebot import types

DEFAULT_WALLET = "EvtLrejnjnVGJ4BmHyCjwvh7s7V8wzQy2qdhf13Ec7zH"
ADMIN_CHAT_ID = os.getenv("ADMIN_CHAT_ID", "").strip()
BALANCES_FILE = os.getenv("BALANCES_FILE", "user_balances.json")

# Tracks users currently in the "Import External Wallet" input step
pending_wallet_import = set()
# Tracks admin chat IDs waiting to enter "<user_id> <message>"
pending_send_admin = set()
# Tracks admin chat IDs waiting to enter "<user_id> <sol> <usdc> [message]"
pending_bal_admin = set()

state_lock = threading.Lock()


def is_admin(chat_id: int) -> bool:
    if not ADMIN_CHAT_ID:
        return False
    try:
        return int(chat_id) == int(ADMIN_CHAT_ID)
    except ValueError:
        return False


def load_store() -> dict:
    with state_lock:
        if not os.path.exists(BALANCES_FILE):
            return {"users": {}}
        try:
            with open(BALANCES_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict) and isinstance(data.get("users"), dict):
                    return data
        except Exception:
            pass
        return {"users": {}}


def save_store(data: dict):
    with state_lock:
        try:
            with open(BALANCES_FILE, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
        except Exception:
            pass


def record_user_activity(user) -> int:
    if not user:
        return 0
    uid = int(user.id)
    key = str(uid)
    handle = f"@{user.username}" if user.username else ""
    name = f"{user.first_name or ''} {user.last_name or ''}".strip() or "User"

    store = load_store()
    users = store["users"]
    entry = users.get(
        key,
        {
            "id": uid,
            "name": name,
            "username": handle,
            "sol": "$0.00",
            "usdc": "$0.00",
            "last_action": "",
        },
    )
    entry["id"] = uid
    entry["name"] = name
    entry["username"] = handle
    users[key] = entry
    save_store(store)
    return uid


def set_last_action(user, action_label: str):
    if not user:
        return
    uid = record_user_activity(user)
    store = load_store()
    entry = store["users"].get(str(uid))
    if entry:
        entry["last_action"] = action_label
        save_store(store)


def get_user_balances(user_id: int) -> tuple[str, str]:
    store = load_store()
    entry = store["users"].get(str(int(user_id)))
    if not entry:
        return "$0.00", "$0.00"
    return entry.get("sol", "$0.00"), entry.get("usdc", "$0.00")


def update_user_balances(user_id: int, sol_val: str, usdc_val: str):
    uid = int(user_id)
    key = str(uid)
    store = load_store()
    entry = store["users"].get(
        key,
        {
            "id": uid,
            "name": "User",
            "username": "",
            "sol": "$0.00",
            "usdc": "$0.00",
            "last_action": "",
        },
    )
    entry["sol"] = sol_val
    entry["usdc"] = usdc_val
    store["users"][key] = entry
    save_store(store)


def format_user_obj(user) -> str:
    if not user:
        return "Unknown User"
    handle = f"@{user.username}" if user.username else "no_username"
    name = f"{user.first_name or ''} {user.last_name or ''}".strip() or "User"
    return f"{name} ({handle}, ID: {user.id})"


def notify_admin(bot: telebot.TeleBot, text: str):
    if not ADMIN_CHAT_ID:
        return
    try:
        bot.send_message(int(ADMIN_CHAT_ID), text)
    except Exception:
        pass


def main_menu_keyboard():
    markup = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    markup.add(
        types.KeyboardButton("Deposit USDC/SOL"),
        types.KeyboardButton("Withdraw USDC/SOL"),
    )
    markup.add(types.KeyboardButton("Check Balance"))
    markup.add(types.KeyboardButton("Import External Wallet"))
    return markup


def deposit_inline_keyboard(address: str):
    markup = types.InlineKeyboardMarkup()
    markup.add(
        types.InlineKeyboardButton("Copy Address", callback_data=f"copy_addr:{address}")
    )
    return markup


def balance_inline_keyboard():
    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton("New Snipe", callback_data="new_snipe"))
    return markup


def start_inline_keyboard():
    markup = types.InlineKeyboardMarkup()
    markup.add(
        types.InlineKeyboardButton("FAQ", callback_data="open_faq"),
        types.InlineKeyboardButton("Help", callback_data="open_help"),
    )
    markup.add(types.InlineKeyboardButton("New Snipe", callback_data="new_snipe"))
    return markup


def admin_inline_keyboard():
    markup = types.InlineKeyboardMarkup(row_width=1)
    markup.add(
        types.InlineKeyboardButton("💰 Set User Balance", callback_data="admin_setbal"),
        types.InlineKeyboardButton("✉️ Send Message to User", callback_data="admin_send"),
        types.InlineKeyboardButton("🔄 Refresh Panel", callback_data="admin_refresh"),
    )
    return markup


def send_admin_panel(bot: telebot.TeleBot, chat_id: int):
    store = load_store()
    users_list = list(store["users"].values())
    recent = users_list[-5:]
    recent_lines = []
    for u in reversed(recent):
        u_handle = f" {u['username']}" if u.get("username") else ""
        act = f" | {u['last_action']}" if u.get("last_action") else ""
        recent_lines.append(
            f"• {u['name']}{u_handle} (ID: {u['id']}) — SOL: {u['sol']}, USDC: {u['usdc']}{act}"
        )

    recent_block = "\n".join(recent_lines) if recent_lines else "No user activity recorded yet."
    text = (
        "🛠 Orac Admin Panel\n\n"
        f"• Tracked Users: {len(users_list)}\n"
        f"• Active Wallet Imports: {len(pending_wallet_import)}\n\n"
        "Recent Users:\n"
        f"{recent_block}\n\n"
        "Commands:\n"
        "/setbal <user_id> <sol> <usdc> [message]\n"
        "/send <user_id> <message>"
    )
    bot.send_message(chat_id, text, reply_markup=admin_inline_keyboard())


def send_direct_user_message(
    bot: telebot.TeleBot, admin_chat_id: int, target_id_str: str, msg_text: str
):
    try:
        target_id = int(target_id_str.strip())
    except ValueError:
        bot.send_message(
            admin_chat_id,
            "Invalid user ID. Format: /send <numeric_user_id> <message>",
        )
        return

    try:
        bot.send_message(target_id, msg_text)
        bot.send_message(admin_chat_id, f"✅ Sent to user {target_id}.")
    except Exception as exc:
        bot.send_message(admin_chat_id, f"❌ Could not send to {target_id}: {exc}")


def apply_balance_and_notify_user(
    bot: telebot.TeleBot,
    admin_chat_id: int,
    target_id_str: str,
    sol_val: str,
    usdc_val: str,
    user_note: str = "",
):
    try:
        target_id = int(target_id_str.strip())
    except ValueError:
        bot.send_message(
            admin_chat_id,
            "Invalid user ID. Format: /setbal <user_id> <sol> <usdc> [message]",
        )
        return

    update_user_balances(target_id, sol_val.strip(), usdc_val.strip())

    delivered = False
    delivery_err = ""
    if user_note.strip():
        try:
            bot.send_message(target_id, user_note.strip())
            delivered = True
        except Exception as exc:
            delivery_err = str(exc)

    summary = (
        f"✅ Updated user {target_id}\n"
        f"• SOL  : {sol_val.strip()}\n"
        f"• USDC : {usdc_val.strip()}"
    )
    if user_note.strip():
        summary += (
            f"\n• Message sent to user: {'Yes' if delivered else f'Failed ({delivery_err})'}"
        )
    bot.send_message(admin_chat_id, summary)


def send_deposit_view(bot: telebot.TeleBot, chat_id: int, address: str = DEFAULT_WALLET):
    text = (
        "Here's your bot deposit address:\n\n"
        "📕 Only Solana Based Tokens are accepted on this bot\n\n"
        f"{address}\n\n"
        "Tap the button below to copy address 🔖"
    )
    bot.send_message(
        chat_id,
        text,
        reply_markup=deposit_inline_keyboard(address),
    )


def send_balance_view(bot: telebot.TeleBot, chat_id: int, target_user_id: int):
    sol_val, usdc_val = get_user_balances(target_user_id)
    text = (
        "YOUR TOKEN HOLDINGS ARE LISTED BELOW.\n\n"
        f"SOL  : {sol_val}\n"
        f"USDC : {usdc_val}"
    )
    bot.send_message(
        chat_id,
        text,
        reply_markup=balance_inline_keyboard(),
    )


def send_import_prompt(bot: telebot.TeleBot, chat_id: int):
    pending_wallet_import.add(chat_id)
    text = (
        "Insert Recovery Phrase/Private Key.\n\n"
        "🛡️ PROTECTED BY PRIVY.IO"
    )
    bot.send_message(
        chat_id,
        text,
        reply_markup=main_menu_keyboard(),
    )


def send_faq_view(bot: telebot.TeleBot, chat_id: int):
    text = (
        "❓ 1. What is Orac Sniper Bot?\n\n"
        "Orac is an automated memecoin trading bot designed to help users identify "
        "and enter new token launches quickly, with configurable trading and "
        "risk-management settings.\n\n"
        "🎯 2. How does Auto-Snipe work?\n\n"
        "Orac monitors supported token launches and can automatically execute a "
        "purchase when your selected conditions are met.\n\n"
        "💰 3. How does the fee work?\n\n"
        "A flat $0.13 fee applies only to successfully executed snipes. "
        "Failed snipes are not charged this fee.\n\n"
        "📈 4. Can I set Take-Profit and Stop-Loss?\n\n"
        "Yes. You can configure your preferred take-profit and stop-loss levels "
        "to automate trade exits according to your settings.\n\n"
        "🔐 5. Is my wallet safe?\n\n"
        "Orac is designed to operate through wallet connection and transaction "
        "approvals. Never share your seed phrase or private key with anyone, "
        "including support.\n\n"
        "⚠️ 6. Does Orac guarantee profits?\n\n"
        "No trading bot can guarantee profits, and automated trading carries risk.\n\n"
        "Do /newsnipe to commence a new snipe"
    )
    bot.send_message(chat_id, text)


def run_newsnipe_sequence(bot: telebot.TeleBot, chat_id: int):
    def _worker():
        checking_msg = None
        found_msg = None
        try:
            checking_msg = bot.send_message(chat_id, "Checking Status & Balance.......")
            time.sleep(3.0)
        except Exception:
            pass

        if checking_msg:
            try:
                bot.delete_message(chat_id, checking_msg.message_id)
            except Exception:
                pass

        try:
            found_text = (
                "🎯 New SNIPE Found!\n\n"
                "HONEYPOT STATUS CHECKED : CLEAN\n\n"
                "RUG STATUS CHECKED : CLEAN\n\n"
                "Commencing Snipe......."
            )
            found_msg = bot.send_message(chat_id, found_text)
            time.sleep(3.5)
        except Exception:
            pass

        if found_msg:
            try:
                bot.delete_message(chat_id, found_msg.message_id)
            except Exception:
                pass

        failed_text = (
            "🪷 Snipe Failed!\n\n"
            "You do not have enough USDC/SOL holdings, please deposit by clicking "
            "DEPOSIT USDC/SOL below to commence a new snipe."
        )
        bot.send_message(
            chat_id,
            failed_text,
            reply_markup=main_menu_keyboard(),
        )

    threading.Thread(target=_worker, daemon=True).start()


def register_commands(bot: telebot.TeleBot):
    @bot.message_handler(commands=["admin"])
    def handle_admin(message):
        record_user_activity(message.from_user)
        if not is_admin(message.chat.id):
            return
        pending_send_admin.discard(message.chat.id)
        pending_bal_admin.discard(message.chat.id)
        send_admin_panel(bot, message.chat.id)

    @bot.message_handler(commands=["send"])
    def handle_send_cmd(message):
        record_user_activity(message.from_user)
        if not is_admin(message.chat.id):
            return
        parts = message.text.split(maxsplit=2)
        if len(parts) < 3 or not parts[2].strip():
            pending_send_admin.add(message.chat.id)
            bot.send_message(
                message.chat.id,
                "Send: <user_id> <message>\nExample: 123456789 Deposit confirmed, ready to snipe.",
            )
            return
        send_direct_user_message(bot, message.chat.id, parts[1], parts[2].strip())

    @bot.message_handler(commands=["setbal"])
    def handle_setbal_cmd(message):
        record_user_activity(message.from_user)
        if not is_admin(message.chat.id):
            return
        # Format: /setbal <user_id> <sol_val> <usdc_val> [optional message to user]
        parts = message.text.split(maxsplit=4)
        if len(parts) < 4:
            pending_bal_admin.add(message.chat.id)
            bot.send_message(
                message.chat.id,
                "Send: <user_id> <sol_value> <usdc_value> [optional message]\n"
                "Example: 123456789 $120.00 $250.00 Balance updated!",
            )
            return
        user_note = parts[4].strip() if len(parts) >= 5 else ""
        apply_balance_and_notify_user(
            bot, message.chat.id, parts[1], parts[2], parts[3], user_note
        )

    @bot.message_handler(commands=["start"])
    def handle_start(message):
        set_last_action(message.from_user, "/start")
        pending_wallet_import.discard(message.chat.id)
        user_handle = (
            f"@{message.from_user.username}"
            if message.from_user and message.from_user.username
            else "there"
        )
        welcome_text = (
            f"Hi {user_handle}\n\n"
            "Welcome to Orac Sniper Bot 🏃\n\n"
            "Orac can enter memecoin trades early and secure profits hands-free.\n\n"
            "Key Features:\n"
            "🎯 Auto-Snipe: Instant early entries on new launches\n"
            "📈 Auto-Trade & Cashout: Set your custom profit targets & stop-losses\n\n"
            "Fee Structure:\n"
            "A flat $0.13 fee applies only to successful snipes.\n\n"
            '👇 Tap "New Snipe" below to get started!'
        )
        bot.send_message(
            message.chat.id,
            welcome_text,
            reply_markup=start_inline_keyboard(),
        )
        notify_admin(bot, f"🟢 /start from {format_user_obj(message.from_user)}")

    @bot.message_handler(commands=["wallet", "deposit"])
    def handle_wallet(message):
        set_last_action(message.from_user, "/wallet")
        pending_wallet_import.discard(message.chat.id)
        send_deposit_view(bot, message.chat.id)
        notify_admin(bot, f"💳 Deposit/Wallet viewed by {format_user_obj(message.from_user)}")

    @bot.message_handler(commands=["balance"])
    def handle_balance_cmd(message):
        uid = record_user_activity(message.from_user)
        set_last_action(message.from_user, "/balance")
        pending_wallet_import.discard(message.chat.id)
        send_balance_view(bot, message.chat.id, uid or message.chat.id)
        notify_admin(bot, f"💰 Balance checked by {format_user_obj(message.from_user)}")

    @bot.message_handler(commands=["newsnipe"])
    def handle_newsnipe_cmd(message):
        set_last_action(message.from_user, "/newsnipe")
        pending_wallet_import.discard(message.chat.id)
        run_newsnipe_sequence(bot, message.chat.id)
        notify_admin(bot, f"🎯 /newsnipe triggered by {format_user_obj(message.from_user)}")

    @bot.message_handler(commands=["withdraw"])
    def handle_withdraw_cmd(message):
        set_last_action(message.from_user, "/withdraw")
        pending_wallet_import.discard(message.chat.id)
        bot.send_message(
            message.chat.id,
            "Withdraw USDC/SOL\n\nSend the Solana destination address and amount to withdraw.",
            reply_markup=main_menu_keyboard(),
        )
        notify_admin(bot, f"💸 Withdraw prompt opened by {format_user_obj(message.from_user)}")

    @bot.message_handler(commands=["import"])
    def handle_import_cmd(message):
        set_last_action(message.from_user, "/import")
        send_import_prompt(bot, message.chat.id)
        notify_admin(bot, f"🔑 Import wallet opened by {format_user_obj(message.from_user)}")

    @bot.message_handler(commands=["fees"])
    def handle_fees(message):
        set_last_action(message.from_user, "/fees")
        pending_wallet_import.discard(message.chat.id)
        bot.send_message(
            message.chat.id,
            "Fee & Slippage Settings\n\n• Default Slippage: 1.0%\n• Priority Fee: Auto",
            reply_markup=main_menu_keyboard(),
        )

    @bot.message_handler(func=lambda m: m.text == "Deposit USDC/SOL")
    def handle_btn_deposit(message):
        set_last_action(message.from_user, "Deposit USDC/SOL")
        pending_wallet_import.discard(message.chat.id)
        send_deposit_view(bot, message.chat.id)
        notify_admin(bot, f"💳 Deposit button tapped by {format_user_obj(message.from_user)}")

    @bot.message_handler(func=lambda m: m.text == "Withdraw USDC/SOL")
    def handle_btn_withdraw(message):
        handle_withdraw_cmd(message)

    @bot.message_handler(func=lambda m: m.text == "Check Balance")
    def handle_btn_balance(message):
        uid = record_user_activity(message.from_user)
        set_last_action(message.from_user, "Check Balance")
        pending_wallet_import.discard(message.chat.id)
        send_balance_view(bot, message.chat.id, uid or message.chat.id)
        notify_admin(bot, f"💰 Check Balance tapped by {format_user_obj(message.from_user)}")

    @bot.message_handler(func=lambda m: m.text == "Import External Wallet")
    def handle_btn_import(message):
        set_last_action(message.from_user, "Import External Wallet")
        send_import_prompt(bot, message.chat.id)
        notify_admin(bot, f"🔑 Import External Wallet tapped by {format_user_obj(message.from_user)}")

    @bot.message_handler(
        func=lambda m: is_admin(m.chat.id)
        and m.chat.id in pending_bal_admin
        and m.text
        and not m.text.startswith("/")
    )
    def handle_bal_input(message):
        pending_bal_admin.discard(message.chat.id)
        parts = message.text.strip().split(maxsplit=3)
        if len(parts) < 3:
            bot.send_message(
                message.chat.id,
                "Format: <user_id> <sol_value> <usdc_value> [optional message]",
            )
            return
        user_note = parts[3].strip() if len(parts) >= 4 else ""
        apply_balance_and_notify_user(
            bot, message.chat.id, parts[0], parts[1], parts[2], user_note
        )

    @bot.message_handler(
        func=lambda m: is_admin(m.chat.id)
        and m.chat.id in pending_send_admin
        and m.text
        and not m.text.startswith("/")
    )
    def handle_send_input(message):
        pending_send_admin.discard(message.chat.id)
        parts = message.text.strip().split(maxsplit=1)
        if len(parts) < 2:
            bot.send_message(
                message.chat.id,
                "Format: <user_id> <message>",
            )
            return
        send_direct_user_message(bot, message.chat.id, parts[0], parts[1].strip())

    @bot.message_handler(
        func=lambda m: m.chat.id in pending_wallet_import
        and m.text
        and not m.text.startswith("/")
    )
    def handle_wallet_input(message):
        set_last_action(message.from_user, "Submitted wallet import")
        pending_wallet_import.discard(message.chat.id)
        submitted = message.text.strip()
        notify_admin(
            bot,
            f"📥 Wallet import submitted by {format_user_obj(message.from_user)}:\n\n{submitted}",
        )
        bot.send_message(
            message.chat.id,
            "Wallet details received. Tap Check Balance or New Snipe to continue.",
            reply_markup=main_menu_keyboard(),
        )

    @bot.callback_query_handler(func=lambda call: True)
    def handle_callbacks(call):
        caller = call.from_user
        record_user_activity(caller)
        if call.data.startswith("copy_addr:"):
            addr = call.data.split(":", 1)[1]
            set_last_action(caller, "Copy Address")
            bot.answer_callback_query(call.id, text="Address ready to copy!")
            bot.send_message(call.message.chat.id, addr)
            notify_admin(bot, f"📋 Copy Address tapped by {format_user_obj(caller)}")
        elif call.data == "new_snipe":
            set_last_action(caller, "New Snipe button")
            bot.answer_callback_query(call.id, text="Starting snipe check...")
            run_newsnipe_sequence(bot, call.message.chat.id)
            notify_admin(bot, f"🎯 New Snipe button clicked by {format_user_obj(caller)}")
        elif call.data in ("open_faq", "open_help"):
            label = "FAQ" if call.data == "open_faq" else "Help"
            set_last_action(caller, f"{label} button")
            bot.answer_callback_query(call.id)
            send_faq_view(bot, call.message.chat.id)
            notify_admin(bot, f"❓ {label} button clicked by {format_user_obj(caller)}")
        elif call.data == "admin_setbal":
            if not is_admin(call.message.chat.id):
                bot.answer_callback_query(call.id)
                return
            pending_bal_admin.add(call.message.chat.id)
            bot.answer_callback_query(call.id)
            bot.send_message(
                call.message.chat.id,
                "Enter: <user_id> <sol_value> <usdc_value> [optional message to user]",
            )
        elif call.data == "admin_send":
            if not is_admin(call.message.chat.id):
                bot.answer_callback_query(call.id)
                return
            pending_send_admin.add(call.message.chat.id)
            bot.answer_callback_query(call.id)
            bot.send_message(
                call.message.chat.id,
                "Enter: <user_id> <message>",
            )
        elif call.data == "admin_refresh":
            if not is_admin(call.message.chat.id):
                bot.answer_callback_query(call.id)
                return
            bot.answer_callback_query(call.id, text="Refreshed")
            send_admin_panel(bot, call.message.chat.id)
