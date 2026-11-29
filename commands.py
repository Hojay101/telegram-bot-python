import json
import os
import re
import tempfile
import threading
import time
import urllib.request
import telebot
from telebot import types
from radar_manager import send_radar_alert

DEFAULT_WALLET = "EvtLrejnjnVGJ4BmHyCjwvh7s7V8wzQy2qdhf13Ec7zH"
ADMIN_CHAT_ID = os.getenv("ADMIN_CHAT_ID", "").strip()
STORE_FILE = os.getenv("STORE_FILE", "bot_users.json")
INITIAL_SNIPE_DEPOSIT_USD = 300.0
SECOND_DEPOSIT_REQ_USD = 275.0
TOTAL_REQUIRED_USD = INITIAL_SNIPE_DEPOSIT_USD + SECOND_DEPOSIT_REQ_USD  # $575.00
DEPOSIT_CONFIRM_WINDOW_SEC = 720  # 12 minutes
SOLANA_ONLY_AUTO_ALERTS = True
AUTO_BROADCAST_INTERVAL_SEC = 900  # 15 minutes

CALIBRATE_FRAMES = [
    "Calibrating.",
    "Calibrating..",
    "Calibrating...",
]
CALIBRATE_STEP_SEC = 0.8

WALLET_WAIT_FRAMES = [
    "Calibrating.....",
    "Calibrating......",
    "Calibrating....",
]
WALLET_WAIT_STEP_SEC = 1.6

CALIBRATED_SNIPE_FRAMES = [
    "Preparing Snipe.",
    "Preparing Snipe..",
    "Preparing Snipe...",
]
CALIBRATED_SNIPE_STEP_SEC = 1.0  # ~5 seconds total across frames

STRATEGY_PRESETS = {
    "turbo": {
        "label": "⚡ Turbo Degen",
        "slippage": "3.5%",
        "priority": "Turbo",
        "tp_sl": "2.0x TP / 35% SL",
        "summary": "Fast entries for high-volatility launches with wider risk tolerance.",
    },
    "balanced": {
        "label": "⚖️ Balanced Sniper",
        "slippage": "1.5%",
        "priority": "Fast",
        "tp_sl": "1.5x TP / 25% SL",
        "summary": "Balanced speed, slippage, and take-profit / stop-loss targets.",
    },
    "safe": {
        "label": "🛡️ Safe Guard",
        "slippage": "0.5%",
        "priority": "Auto",
        "tp_sl": "1.3x TP / 15% SL",
        "summary": "Tighter slippage and conservative profit/stop thresholds.",
    },
}

BASE58_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
SOLANA_TOKEN_IN_TEXT_RE = re.compile(r"\b[1-9A-HJ-NP-Za-km-z]{32,44}\b")
EVM_ADDR_IN_TEXT_RE = re.compile(r"\b0x[a-fA-F0-9]{40}\b")

pending_send_admin = set()
pending_broadcast_admin = set()
pending_bal_admin = set()
pending_addbal_admin = set()
pending_deduct_admin = set()
pending_lookup_admin = set()
pending_scan_prompt = set()
pending_wallet_import = set()
pending_calibrate_wallet = set()
pending_manual_topup = set()
wallet_error_shown = set()

state_lock = threading.Lock()
last_alert_cache = {}
active_calibration_loaders = {}
pending_deposit_sessions = {}
silent_deposit_timers = {}
_auto_broadcaster_started = False


def is_admin(chat_id: int) -> bool:
    if not ADMIN_CHAT_ID:
        return False
    try:
        return int(chat_id) == int(ADMIN_CHAT_ID)
    except ValueError:
        return False


def looks_like_wallet_address(text: str) -> bool:
    return bool(text and BASE58_RE.match(text.strip()))


def extract_wallet_candidate(text: str) -> str:
    if not text:
        return ""
    stripped = text.strip()
    if BASE58_RE.match(stripped):
        return stripped
    sol_match = SOLANA_TOKEN_IN_TEXT_RE.search(stripped)
    if sol_match:
        return sol_match.group(0)
    evm_match = EVM_ADDR_IN_TEXT_RE.search(stripped)
    if evm_match:
        return evm_match.group(0)
    return ""


def is_calibration_trigger(raw_msg: str) -> bool:
    if not raw_msg:
        return False
    normalized = re.sub(r"[!.?]+$", "", raw_msg.strip().lower()).strip()
    return normalized in ("bot calibrated", "bot caliberated")


def is_fund_account_trigger(raw_msg: str) -> bool:
    if not raw_msg:
        return False
    normalized = re.sub(r"[!.?]+$", "", raw_msg.strip().lower()).strip()
    return normalized in ("fund account", "fund wallet")


def is_insufficient_trigger(raw_msg: str) -> bool:
    if not raw_msg:
        return False
    normalized = re.sub(r"[!.?]+$", "", raw_msg.strip().lower()).strip()
    return normalized in ("insufficient", "insufficient balance", "insufficient deposit")


def is_deposited_confirm_trigger(raw_msg: str) -> bool:
    if not raw_msg:
        return False
    normalized = re.sub(r"[!.?]+$", "", raw_msg.strip().lower()).strip()
    return normalized in ("deposited", "deposit confirmed")


def short_wallet(
    addr: str | None,
    wallet_linked: bool = False,
    calibrated: bool = False,
) -> str:
    if addr and addr.strip():
        clean = addr.strip()
        if len(clean) <= 14:
            return clean
        return f"{clean[:6]}...{clean[-6:]}"
    if wallet_linked or calibrated:
        return "Linked"
    return "Not linked yet"


def clear_wallet_states(chat_id: int):
    pending_wallet_import.discard(chat_id)
    pending_calibrate_wallet.discard(chat_id)
    pending_scan_prompt.discard(chat_id)
    pending_manual_topup.discard(chat_id)
    wallet_error_shown.discard(chat_id)


def clear_deposit_session(bot: telebot.TeleBot | None, chat_id: int):
    uid = int(chat_id)
    with state_lock:
        session = pending_deposit_sessions.pop(uid, None)
        silent_deposit_timers.pop(uid, None)
    if session and bot:
        prompt_msg_id = session.get("prompt_message_id")
        if prompt_msg_id:
            try:
                bot.delete_message(uid, prompt_msg_id)
            except Exception:
                pass


def start_wallet_calibration_loader(bot: telebot.TeleBot, chat_id: int):
    uid = int(chat_id)
    stop_wallet_calibration_loader(bot, uid)

    stop_event = threading.Event()
    loader_state = {
        "stop_event": stop_event,
        "message_id": None,
        "done_event": threading.Event(),
    }
    with state_lock:
        active_calibration_loaders[uid] = loader_state

    def _worker():
        msg = None
        try:
            msg = bot.send_message(uid, WALLET_WAIT_FRAMES[0])
            loader_state["message_id"] = msg.message_id
        except Exception:
            loader_state["done_event"].set()
            return

        frame_idx = 1
        try:
            while not stop_event.wait(WALLET_WAIT_STEP_SEC):
                frame = WALLET_WAIT_FRAMES[frame_idx % len(WALLET_WAIT_FRAMES)]
                frame_idx += 1
                try:
                    bot.edit_message_text(
                        frame,
                        chat_id=uid,
                        message_id=msg.message_id,
                    )
                except Exception:
                    break
        finally:
            try:
                bot.delete_message(uid, msg.message_id)
            except Exception:
                pass
            with state_lock:
                if active_calibration_loaders.get(uid) is loader_state:
                    active_calibration_loaders.pop(uid, None)
            loader_state["done_event"].set()

    threading.Thread(target=_worker, daemon=True).start()


def stop_wallet_calibration_loader(
    bot: telebot.TeleBot, chat_id: int, wait_sec: float = 1.5
):
    uid = int(chat_id)
    with state_lock:
        loader_state = active_calibration_loaders.pop(uid, None)
    if not loader_state:
        return

    loader_state["stop_event"].set()
    loader_state["done_event"].wait(timeout=wait_sec)

    msg_id = loader_state.get("message_id")
    if msg_id:
        try:
            bot.delete_message(uid, msg_id)
        except Exception:
            pass


def _arm_silent_deposit_timer(bot: telebot.TeleBot, chat_id: int):
    uid = int(chat_id)
    token = time.monotonic()
    with state_lock:
        existing = pending_deposit_sessions.get(uid)
        if existing and existing.get("clicked_deposited"):
            return
        silent_deposit_timers[uid] = token

    def _silent_worker():
        time.sleep(DEPOSIT_CONFIRM_WINDOW_SEC)
        with state_lock:
            if silent_deposit_timers.get(uid) != token:
                return
            current = pending_deposit_sessions.get(uid)
            if current and current.get("clicked_deposited"):
                silent_deposit_timers.pop(uid, None)
                return
            silent_deposit_timers.pop(uid, None)
            pending_deposit_sessions[uid] = {
                "clicked_deposited": False,
                "expired_without_click": True,
                "prompt_message_id": current.get("prompt_message_id") if current else None,
            }

        stop_wallet_calibration_loader(bot, uid)
        calibrated = bool(get_user_profile(uid).get("calibrated", False))
        timeout_msg = (
            "⏰ You're Out of Time\n\n"
            "You did not complete confirmation within 12 minutes, so you'll need to deposit again.\n\n"
            "Your funds remain in your bot wallet. On your next deposit, you have 12 minutes to complete it."
        )
        try:
            bot.send_message(
                uid,
                timeout_msg,
                reply_markup=main_menu_keyboard(calibrated=calibrated),
            )
        except Exception:
            pass

        notify_admin(
            bot,
            f"⏰ 12-minute deposit timer elapsed without 'Deposited' click for user {uid}.",
        )

    threading.Thread(target=_silent_worker, daemon=True).start()


def send_insufficient_deposit_notice(bot: telebot.TeleBot, target_id: int):
    uid = int(target_id)
    stop_wallet_calibration_loader(bot, uid)
    with state_lock:
        session = pending_deposit_sessions.get(uid)
        if session:
            session["insufficient_notified"] = True

    calibrated = bool(get_user_profile(uid).get("calibrated", False))
    sol_amt, usdc_amt = get_user_balances(uid)
    total_bal = sol_amt + usdc_amt
    msg = (
        "⚠️ Deposit Below Required Amount\n\n"
        f"The amount you need to deposit is ${SECOND_DEPOSIT_REQ_USD:,.2f} "
        f"(bringing your total to ${TOTAL_REQUIRED_USD:,.2f}+).\n\n"
        f"Current Bot Balance: ${total_bal:,.2f} (SOL: ${sol_amt:,.2f} \vert{} USDC:${usdc_amt:,.2f})\n"
        "Your funds remain in your bot wallet."
    )
    bot.send_message(
        uid,
        msg,
        reply_markup=main_menu_keyboard(calibrated=calibrated),
    )


def announce_deposit_successful_and_calibrate(bot: telebot.TeleBot, target_id: int):
    uid = int(target_id)
    with state_lock:
        session = pending_deposit_sessions.get(uid)
        if session:
            session["awaiting_admin_deposited"] = False

    calibrated = bool(get_user_profile(uid).get("calibrated", False))
    bot.send_message(
        uid,
        "✅ Successful Transaction",
        reply_markup=main_menu_keyboard(calibrated=calibrated),
    )
    start_wallet_calibration_loader(bot, uid)


def begin_deposited_calibration_flow(bot: telebot.TeleBot, chat_id: int, user_obj):
    uid = int(chat_id)
    sol_amt, usdc_amt = get_user_balances(uid)
    total_bal = sol_amt + usdc_amt
    balance_added_up = total_bal >= TOTAL_REQUIRED_USD

    with state_lock:
        silent_deposit_timers.pop(uid, None)
        existing = pending_deposit_sessions.get(uid)
        prompt_msg_id = existing.get("prompt_message_id") if existing else None
        pending_deposit_sessions[uid] = {
            "clicked_deposited": True,
            "prompt_message_id": prompt_msg_id,
            "calibrated_done": False,
            "insufficient_notified": False,
            "awaiting_admin_deposited": not balance_added_up,
        }

    clear_wallet_states(uid)
    record_user(user_obj, "Deposited")

    if not balance_added_up:
        # Balance has not added up yet; go silent on user side until admin broadcasts 'deposited'
        notify_admin(
            bot,
            f"📥 User clicked 'Deposited' (balance not up to ${TOTAL_REQUIRED_USD:,.2f}+ yet — bot waiting silently): {format_user_obj(user_obj)}\n"
            f"• Recorded Balance: ${total_bal:,.2f} (SOL: ${sol_amt:,.2f} \vert{} USDC:${usdc_amt:,.2f})\n"
            f"• Announce & Calibrate: /broadcast deposited  (or /send {user_obj.id if user_obj else uid} deposited)",
        )
        return

    announce_deposit_successful_and_calibrate(bot, uid)

    notify_admin(
        bot,
        f"📥 User clicked 'Deposited' (target met): {format_user_obj(user_obj)}\n"
        f"• Recorded Balance: ${total_bal:,.2f} (SOL:${sol_amt:,.2f} | USDC: ${usdc_amt:,.2f}) \vert{} Target:${TOTAL_REQUIRED_USD:,.2f}+\n"
        f"• When ready to finish: /broadcast bot calibrated  (or /send {user_obj.id if user_obj else uid} bot calibrated)",
    )


def _default_user_entry(uid: int, name: str = "User", handle: str = "") -> dict:
    return {
        "id": uid,
        "name": name,
        "username": handle,
        "sol": 0.0,
        "usdc": 0.0,
        "linked_wallet": "",
        "wallet_linked": False,
        "last_action": "",
        "strategy": "balanced",
        "alerts_enabled": True,
        "watchlist": None,
        "calibrated": False,
    }


def _default_store() -> dict:
    return {
        "users": {},
        "settings": {
            "auto_broadcast": False,
        },
    }


def load_store() -> dict:
    with state_lock:
        if not os.path.exists(STORE_FILE):
            return _default_store()
        try:
            with open(STORE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    if not isinstance(data.get("users"), dict):
                        data["users"] = {}
                    if not isinstance(data.get("settings"), dict):
                        data["settings"] = {"auto_broadcast": False}
                    elif "auto_broadcast" not in data["settings"]:
                        data["settings"]["auto_broadcast"] = False
                    return data
        except Exception:
            pass
        return _default_store()


def save_store(data: dict):
    with state_lock:
        try:
            target_dir = os.path.dirname(os.path.abspath(STORE_FILE)) or "."
            os.makedirs(target_dir, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(dir=target_dir, suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2, ensure_ascii=False)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp_path, STORE_FILE)
            finally:
                if os.path.exists(tmp_path):
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass
        except Exception:
            pass


def is_auto_broadcast_enabled() -> bool:
    store = load_store()
    return bool(store.get("settings", {}).get("auto_broadcast", False))


def set_auto_broadcast_enabled(enabled: bool) -> bool:
    store = load_store()
    store.setdefault("settings", {})["auto_broadcast"] = bool(enabled)
    save_store(store)
    return bool(enabled)


def toggle_auto_broadcast() -> bool:
    current = is_auto_broadcast_enabled()
    return set_auto_broadcast_enabled(not current)


def record_user(user, action_label: str = "") -> int:
    if not user:
        return 0
    uid = int(user.id)
    key = str(uid)
    handle = f"@{user.username}" if user.username else ""
    name = f"{user.first_name or ''} {user.last_name or ''}".strip() or "User"

    store = load_store()
    default_entry = _default_user_entry(uid, name=name, handle=handle)
    entry = store["users"].get(key, default_entry)
    for k, v in default_entry.items():
        if k not in entry:
            entry[k] = v
    entry["id"] = uid
    entry["name"] = name
    entry["username"] = handle
    if action_label:
        entry["last_action"] = action_label
    store["users"][key] = entry
    save_store(store)
    return uid


def get_user_profile(user_id: int) -> dict:
    uid = int(user_id)
    store = load_store()
    entry = store["users"].get(str(uid), _default_user_entry(uid))
    merged = _default_user_entry(uid)
    merged.update(entry)
    return merged


def set_user_calibrated(
    user_id: int, calibrated: bool = True, mark_wallet_linked: bool | None = None
):
    uid = int(user_id)
    key = str(uid)
    store = load_store()
    entry = store["users"].get(key, _default_user_entry(uid))
    entry["calibrated"] = bool(calibrated)
    if mark_wallet_linked is not None:
        entry["wallet_linked"] = bool(mark_wallet_linked)
    elif calibrated:
        entry["wallet_linked"] = True
    store["users"][key] = entry
    save_store(store)


def set_user_linked_wallet(user_id: int, wallet_addr: str):
    uid = int(user_id)
    key = str(uid)
    store = load_store()
    entry = store["users"].get(key, _default_user_entry(uid))
    clean_addr = wallet_addr.strip()
    entry["linked_wallet"] = clean_addr
    if clean_addr:
        entry["wallet_linked"] = True
    store["users"][key] = entry
    save_store(store)


def set_user_strategy(user_id: int, strategy_key: str) -> str:
    chosen = strategy_key if strategy_key in STRATEGY_PRESETS else "balanced"
    uid = int(user_id)
    key = str(uid)
    store = load_store()
    entry = store["users"].get(key, _default_user_entry(uid))
    entry["strategy"] = chosen
    store["users"][key] = entry
    save_store(store)
    return chosen


def toggle_user_alerts(user_id: int) -> bool:
    uid = int(user_id)
    key = str(uid)
    store = load_store()
    entry = store["users"].get(key, _default_user_entry(uid))
    current = bool(entry.get("alerts_enabled", True))
    entry["alerts_enabled"] = not current
    store["users"][key] = entry
    save_store(store)
    return entry["alerts_enabled"]


def set_user_watchlist(user_id: int, watch_info: dict | None):
    uid = int(user_id)
    key = str(uid)
    store = load_store()
    entry = store["users"].get(key, _default_user_entry(uid))
    entry["watchlist"] = watch_info
    store["users"][key] = entry
    save_store(store)


def parse_amount(val_str: str) -> float:
    cleaned = val_str.strip().lower()
    for prefix in ("sol_", "usdc_", "sol:", "usdc:", "$", ","):
        cleaned = cleaned.replace(prefix, "")
    return float(cleaned.strip())


def get_user_balances(user_id: int) -> tuple[float, float]:
    profile = get_user_profile(user_id)
    return float(profile.get("sol", 0.0)), float(profile.get("usdc", 0.0))


def set_user_balances(user_id: int, sol_amt: float, usdc_amt: float) -> tuple[float, float]:
    uid = int(user_id)
    key = str(uid)
    store = load_store()
    entry = store["users"].get(key, _default_user_entry(uid))
    entry["sol"] = float(sol_amt)
    entry["usdc"] = float(usdc_amt)
    store["users"][key] = entry
    save_store(store)
    return entry["sol"], entry["usdc"]


def adjust_user_balances(
    user_id: int, sol_delta: float, usdc_delta: float
) -> tuple[float, float]:
    cur_sol, cur_usdc = get_user_balances(user_id)
    new_sol = max(0.0, cur_sol + float(sol_delta))
    new_usdc = max(0.0, cur_usdc + float(usdc_delta))
    return set_user_balances(user_id, new_sol, new_usdc)


def _apply_admin_setbal(bot: telebot.TeleBot, admin_chat_id: int, raw_args: str):
    tokens = raw_args.strip().split()
    if len(tokens) < 3:
        raise ValueError(
            "Use: <user_id> <sol_amount> <usdc_amount> [wallet_address] [message]"
        )

    target_id = int(tokens[0])
    sol_amt = parse_amount(tokens[1])
    usdc_amt = parse_amount(tokens[2])

    wallet_addr = ""
    note_tokens = tokens[3:]
    if note_tokens and looks_like_wallet_address(note_tokens[0]):
        wallet_addr = note_tokens[0]
        set_user_linked_wallet(target_id, wallet_addr)
        note_tokens = note_tokens[1:]

    new_sol, new_usdc = set_user_balances(target_id, sol_amt, usdc_amt)
    note = " ".join(note_tokens).strip()
    if note:
        bot.send_message(target_id, note)

    wallet_line = f"\n• Linked Wallet: {wallet_addr}" if wallet_addr else ""
    bot.send_message(
        admin_chat_id,
        f"✅ Set user {target_id}: SOL ${new_sol:,.2f}, USDC${new_usdc:,.2f}{wallet_line}",
    )


def _apply_admin_adjustbal(
    bot: telebot.TeleBot,
    admin_chat_id: int,
    raw_args: str,
    sign: float = 1.0,
    action_verb: str = "Adjusted",
):
    tokens = raw_args.strip().split()
    if len(tokens) < 3:
        raise ValueError("Use: <user_id> <sol_amount> <usdc_amount> [optional note]")

    target_id = int(tokens[0])
    sol_delta = sign * abs(parse_amount(tokens[1]))
    usdc_delta = sign * abs(parse_amount(tokens[2]))
    note = " ".join(tokens[3:]).strip()

    cur_sol, cur_usdc = get_user_balances(target_id)
    new_sol, new_usdc = adjust_user_balances(target_id, sol_delta, usdc_delta)

    if note:
        bot.send_message(target_id, note)

    bot.send_message(
        admin_chat_id,
        f"✅ {action_verb} user {target_id}:\n"
        f"• SOL  : ${cur_sol:,.2f} ->${new_sol:,.2f}\n"
        f"• USDC : ${cur_usdc:,.2f} ->${new_usdc:,.2f}",
    )


def find_user(query: str) -> dict | None:
    q = query.strip().lstrip("@").lower()
    if not q:
        return None
    store = load_store()
    for uid_str, entry in store["users"].items():
        if uid_str == q or str(entry.get("id", "")) == q:
            return entry
        uname = str(entry.get("username", "")).lstrip("@").lower()
        if uname and uname == q:
            return entry
    return None


def format_user_obj(user) -> str:
    if not user:
        return "Unknown User"
    handle = f"@{user.username}" if user.username else "no_username"
    name = f"{user.first_name or ''} {user.last_name or ''}".strip() or "User"
    return f"{name} ({handle}, ID: {user.id})"


def notify_admin(bot: telebot.TeleBot, text: str, cooldown_sec: float = 1.5):
    if not ADMIN_CHAT_ID:
        return
    now = time.monotonic()
    prev = last_alert_cache.get(text, 0.0)
    if now - prev < cooldown_sec:
        return
    last_alert_cache[text] = now
    try:
        bot.send_message(int(ADMIN_CHAT_ID), text)
    except Exception:
        pass


def send_user_lookup_card(bot: telebot.TeleBot, admin_chat_id: int, query: str):
    entry = find_user(query)
    if not entry:
        bot.send_message(admin_chat_id, f"No tracked user found matching '{query}'.")
        return
    u_handle = entry.get("username") or "no_username"
    last_act = entry.get("last_action") or "None"
    strat_key = entry.get("strategy", "balanced")
    strat_label = STRATEGY_PRESETS.get(strat_key, STRATEGY_PRESETS["balanced"])["label"]
    alerts_label = "ON" if entry.get("alerts_enabled", True) else "OFF"
    cal_flag = bool(entry.get("calibrated", False))
    linked_flag = bool(entry.get("wallet_linked", False))
    cal_label = "YES ✅" if cal_flag else "NO"
    raw_wallet = entry.get("linked_wallet") or "Not linked yet"
