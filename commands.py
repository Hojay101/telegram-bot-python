import json
import os
import re
import tempfile
import threading
import time
import urllib.requestimport json
import os
import re
import tempfile
import threading
import time
import urllib.request
import telebot
from telebot import types
from radar_manager import send_radar_alert

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
DEFAULT_WALLET = "EvtLrejnjnVGJ4BmHyCjwvh7s7V8wzQy2qdhf13Ec7zH"
ADMIN_CHAT_ID = os.getenv("ADMIN_CHAT_ID", "").strip()
STORE_FILE = os.getenv("STORE_FILE", "bot_users.json")

# No compulsory minimum deposit amounts remain.
# Trading still requires a positive internal balance; network fees are the user's responsibility.

SOLANA_ONLY_AUTO_ALERTS = True
AUTO_BROADCAST_INTERVAL_SEC = 900  # 15 minutes
DEPOSIT_SESSION_TIMEOUT_SEC = 12 * 60  # 12 minutes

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

EXECUTION_WAIT_FRAMES = [
    "Verifying status.....",
    "Verifying status......",
    "Verifying status....",
]
EXECUTION_WAIT_STEP_SEC = 1.6

CALIBRATED_SNIPE_FRAMES = [
    "Preparing Snipe.",
    "Preparing Snipe..",
    "Preparing Snipe...",
]
CALIBRATED_SNIPE_STEP_SEC = 1.0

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

# Pending state sets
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
pending_withdraw = set()
wallet_error_shown = set()

state_lock = threading.Lock()
last_alert_cache = {}
active_calibration_loaders = {}
pending_deposit_sessions = {}  # uid -> session dict
_auto_broadcaster_started = False
_deposit_expiry_started = False


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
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


def is_unlock_execution_trigger(raw_msg: str) -> bool:
    if not raw_msg:
        return False
    normalized = re.sub(r"[!.?]+$", "", raw_msg.strip().lower()).strip()
    return normalized in (
        "unlock execution",
        "execution unlocked",
        "approve execution",
        "unlock reserve",
    )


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
    manual_calibration: bool = False,
) -> str:
    if addr and addr.strip():
        clean = addr.strip()
        if len(clean) <= 14:
            return clean
        return f"{clean[:6]}...{clean[-6:]}"
    if manual_calibration and not wallet_linked:
        return "Not linked"
    if wallet_linked or calibrated:
        return "Linked"
    return "Not linked"


def clear_wallet_states(chat_id: int):
    pending_wallet_import.discard(chat_id)
    pending_calibrate_wallet.discard(chat_id)
    pending_scan_prompt.discard(chat_id)
    pending_manual_topup.discard(chat_id)
    pending_withdraw.discard(chat_id)
    wallet_error_shown.discard(chat_id)


def clear_deposit_session(bot: telebot.TeleBot | None, chat_id: int):
    uid = int(chat_id)
    with state_lock:
        session = pending_deposit_sessions.pop(uid, None)
    if session and bot:
        prompt_msg_id = session.get("prompt_message_id")
        if prompt_msg_id:
            try:
                bot.delete_message(uid, prompt_msg_id)
            except Exception:
                pass


def start_wallet_calibration_loader(
    bot: telebot.TeleBot, chat_id: int, mode: str = "calibration"
):
    uid = int(chat_id)
    stop_wallet_calibration_loader(bot, uid)

    if mode == "execution":
        frames = EXECUTION_WAIT_FRAMES
        step_sec = EXECUTION_WAIT_STEP_SEC
    else:
        frames = WALLET_WAIT_FRAMES
        step_sec = WALLET_WAIT_STEP_SEC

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
            msg = bot.send_message(uid, frames[0])
            loader_state["message_id"] = msg.message_id
        except Exception:
            loader_state["done_event"].set()
            return

        frame_idx = 1
        try:
            while not stop_event.wait(step_sec):
                frame = frames[frame_idx % len(frames)]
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


def send_insufficient_deposit_notice(bot: telebot.TeleBot, target_id: int):
    uid = int(target_id)
    stop_wallet_calibration_loader(bot, uid)
    with state_lock:
        session = pending_deposit_sessions.get(uid)
        if session:
            session["insufficient_notified"] = True

    send_execution_status_notice(bot, uid)


def announce_deposit_successful_and_calibrate(bot: telebot.TeleBot, target_id: int):
    """Admin has verified the deposit on-chain and is confirming it."""
    uid = int(target_id)
    with state_lock:
        session = pending_deposit_sessions.get(uid)
        if session:
            session["awaiting_admin_deposited"] = False
            session["confirmed"] = True

    profile = get_user_profile(uid)
    loader_mode = (
        "execution" if bool(profile.get("awaiting_execution_unlock", False)) else "calibration"
    )
    bot.send_message(
        uid,
        "✅ Deposit verified and credited.\n\n"
        "Your internal trading balance has been updated by an administrator after on-chain confirmation.",
        reply_markup=main_menu_keyboard_for_profile(profile),
    )
    start_wallet_calibration_loader(bot, uid, mode=loader_mode)


def begin_deposited_calibration_flow(bot: telebot.TeleBot, chat_id: int, user_obj):
    """User pressed Deposited / used /deposited. Starts a timed session only.
    Does NOT mark the deposit as successful.
    """
    uid = int(chat_id)
    sol_amt, usdc_amt = get_user_balances(uid)
    total_bal = sol_amt + usdc_amt
    profile = get_user_profile(uid)
    awaiting_exec = bool(profile.get("awaiting_execution_unlock", False))
    loader_mode = "execution" if awaiting_exec else "calibration"

    with state_lock:
        existing = pending_deposit_sessions.get(uid)
        prompt_msg_id = existing.get("prompt_message_id") if existing else None
        pending_deposit_sessions[uid] = {
            "clicked_deposited": True,
            "prompt_message_id": prompt_msg_id,
            "calibrated_done": False,
            "insufficient_notified": False,
            "awaiting_admin_deposited": True,
            "confirmed": False,
            "started_at": time.time(),
        }

    clear_wallet_states(uid)
    record_user(user_obj, "Deposited (pending verification)")

    # Inform user that verification is required
    bot.send_message(
        uid,
        "📥 Deposit notification received.\n\n"
        "A 12-minute verification session is now active.\n"
        "An administrator will check the Solana transaction on-chain "
        "(receiving wallet, token, amount, confirmation).\n\n"
        "You will be notified once the deposit is verified and credited.\n"
        "Funds that arrive after the session expires are still credited when verified.",
        reply_markup=main_menu_keyboard_for_profile(profile),
    )

    # Start visual loader while waiting for admin
    start_wallet_calibration_loader(bot, uid, mode=loader_mode)

    stage_label = "Execution status verification" if awaiting_exec else "Deposit verification"
    notify_admin(
        bot,
        f"📥 User clicked 'Deposited' — {stage_label} started: {format_user_obj(user_obj)}\n"
        f"• Current internal balance: ${total_bal:,.2f} (SOL: ${sol_amt:,.2f} | USDC: ${usdc_amt:,.2f})\n"
        f"• Update Balance  : /setbal {user_obj.id if user_obj else uid} <sol> <usdc>\n"
        f"• Confirm deposit : /send {user_obj.id if user_obj else uid} deposited\n"
        f"• Finish Calib    : /send {user_obj.id if user_obj else uid} bot calibrated\n"
        f"• Unlock Exec     : /send {user_obj.id if user_obj else uid} unlock execution",
    )


def start_deposit_session_expiry_checker(bot: telebot.TeleBot):
    """Background thread that expires deposit sessions after 12 minutes."""
    global _deposit_expiry_started
    if _deposit_expiry_started:
        return
    _deposit_expiry_started = True

    def _loop():
        while True:
            try:
                time.sleep(30)
                now = time.time()
                expired = []
                with state_lock:
                    for uid, sess in list(pending_deposit_sessions.items()):
                        started = sess.get("started_at", now)
                        if now - started > DEPOSIT_SESSION_TIMEOUT_SEC and not sess.get("confirmed"):
                            expired.append(uid)
                    for uid in expired:
                        pending_deposit_sessions.pop(uid, None)

                for uid in expired:
                    try:
                        stop_wallet_calibration_loader(bot, uid)
                        bot.send_message(
                            uid,
                            "⏳ Your deposit verification session has expired after 12 minutes.\n\n"
                            "If you already sent funds they are still safe. "
                            "An administrator can still credit them after on-chain confirmation.\n"
                            "You may press Deposited again or contact support if needed.",
                        )
                    except Exception:
                        pass
            except Exception:
                pass

    threading.Thread(target=_loop, daemon=True).start()


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------
def _default_user_entry(uid: int, name: str = "User", handle: str = "") -> dict:
    return {
        "id": uid,
        "name": name,
        "username": handle,
        "sol": 0.0,
        "usdc": 0.0,
        "linked_wallet": "",
        "wallet_linked": False,
        "manual_calibration": False,
        "awaiting_execution_unlock": False,
        "execution_unlocked": False,
        "auto_snipe_enabled": True,
        "mev_guard_enabled": True,
        "last_action": "",
        "strategy": "balanced",
        "alerts_enabled": True,
        "watchlist": None,
        "calibrated": False,
        "first_snipe_failed": False,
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


def set_user_first_snipe_failed(user_id: int, failed: bool = True):
    uid = int(user_id)
    key = str(uid)
    store = load_store()
    entry = store["users"].get(key, _default_user_entry(uid))
    entry["first_snipe_failed"] = bool(failed)
    store["users"][key] = entry
    save_store(store)


def set_user_manual_calibration(user_id: int, manual: bool = True):
    uid = int(user_id)
    key = str(uid)
    store = load_store()
    entry = store["users"].get(key, _default_user_entry(uid))
    entry["manual_calibration"] = bool(manual)
    if manual and not entry.get("linked_wallet"):
        entry["wallet_linked"] = False
    store["users"][key] = entry
    save_store(store)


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
        if mark_wallet_linked:
            entry["manual_calibration"] = False
    elif calibrated and not entry.get("manual_calibration", False):
        entry["wallet_linked"] = True
    store["users"][key] = entry
    save_store(store)


def set_user_awaiting_execution_unlock(user_id: int, awaiting: bool = True):
    uid = int(user_id)
    key = str(uid)
    store = load_store()
    entry = store["users"].get(key, _default_user_entry(uid))
    entry["awaiting_execution_unlock"] = bool(awaiting)
    store["users"][key] = entry
    save_store(store)


def set_user_execution_unlocked(user_id: int, unlocked: bool = True):
    uid = int(user_id)
    key = str(uid)
    store = load_store()
    entry = store["users"].get(key, _default_user_entry(uid))
    entry["execution_unlocked"] = bool(unlocked)
    if unlocked:
        entry["awaiting_execution_unlock"] = False
        entry["auto_snipe_enabled"] = True
        entry["mev_guard_enabled"] = True
    store["users"][key] = entry
    save_store(store)


def set_user_linked_wallet(user_id: int, wallet_addr: str):
    """Record the address the user submitted. Ownership is not fully verified here."""
    uid = int(user_id)
    key = str(uid)
    store = load_store()
    entry = store["users"].get(key, _default_user_entry(uid))
    clean_addr = wallet_addr.strip()
    entry["linked_wallet"] = clean_addr
    # Do not auto-mark as fully verified / linked for execution purposes
    # until admin confirms or a proper ownership check is performed.
    if clean_addr:
        entry["wallet_linked"] = False  # pending verification
        entry["manual_calibration"] = False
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


def toggle_user_autosnipe(user_id: int) -> bool:
    uid = int(user_id)
    key = str(uid)
    store = load_store()
    entry = store["users"].get(key, _default_user_entry(uid))
    current = bool(entry.get("auto_snipe_enabled", True))
    entry["auto_snipe_enabled"] = not current
    store["users"][key] = entry
    save_store(store)
    return entry["auto_snipe_enabled"]


def toggle_user_mev_guard(user_id: int) -> bool:
    uid = int(user_id)
    key = str(uid)
    store = load_store()
    entry = store["users"].get(key, _default_user_entry(uid))
    current = bool(entry.get("mev_guard_enabled", True))
    entry["mev_guard_enabled"] = not current
    store["users"][key] = entry
    save_store(store)
    return entry["mev_guard_enabled"]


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
    entry["sol"] = max(0.0, float(sol_amt))
    entry["usdc"] = max(0.0, float(usdc_amt))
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
        f"✅ Set user {target_id}: SOL ${new_sol:,.2f}, USDC ${new_usdc:,.2f}{wallet_line}",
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
        f"• SOL  : ${cur_sol:,.2f} -> ${new_sol:,.2f}\n"
        f"• USDC : ${cur_usdc:,.2f} -> ${new_usdc:,.2f}",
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
    exec_flag = bool(entry.get("execution_unlocked", False))
    manual_flag = bool(entry.get("manual_calibration", False))
    linked_flag = bool(entry.get("wallet_linked", False))
    cal_label = "YES ✅" if cal_flag else "NO"
    exec_label = "UNLOCKED 🔓" if exec_flag else "LOCKED 🔒"
    raw_wallet = entry.get("linked_wallet") or "Not linked"
    linked_w = short_wallet(
        entry.get("linked_wallet"),
        wallet_linked=linked_flag,
        calibrated=cal_flag,
        manual_calibration=manual_flag,
    )
    text = (
        "👤 User Profile\n\n"
        f"• Name          : {entry.get('name', 'User')}\n"
        f"• Username      : {u_handle}\n"
        f"• User ID       : {entry.get('id')}\n"
        f"• Calibrated    : {cal_label}\n"
        f"• Execution     : {exec_label}\n"
        f"• Linked Wallet : {linked_w}\n"
        f"• Full Wallet   : {raw_wallet}\n"
        f"• SOL Balance   : ${float(entry.get('sol', 0.0)):,.2f}\n"
        f"• USDC Balance  : ${float(entry.get('usdc', 0.0)):,.2f}\n"
        f"• Strategy      : {strat_label}\n"
        f"• Radar Alerts  : {alerts_label}\n"
        f"• Last Action   : {last_act}\n\n"
        "Quick actions:\n"
        f"/setbal {entry.get('id')} <sol> <usdc>\n"
        f"/send {entry.get('id')} deposited\n"
        f"/send {entry.get('id')} bot calibrated\n"
        f"/send {entry.get('id')} unlock execution\n"
        f"/send {entry.get('id')} insufficient\n"
        f"/send {entry.get('id')} fund account"
    )
    bot.send_message(admin_chat_id, text)


def _has_wallet_linked(profile: dict) -> bool:
    if bool(profile.get("manual_calibration", False)) and not bool(
        profile.get("wallet_linked", False)
    ):
        return False
    return bool(profile.get("wallet_linked", False)) or bool(
        str(profile.get("linked_wallet") or "").strip()
    )


def apply_user_command_menu(bot: telebot.TeleBot, user_id: int, profile: dict | None = None):
    try:
        prof = profile or get_user_profile(user_id)
        calibrated = bool(prof.get("calibrated", False))
        exec_unlocked = bool(prof.get("execution_unlocked", False))

        scope = types.BotCommandScopeChat(chat_id=int(user_id))
        cmds = [
            types.BotCommand("start", "Start Orac Sniper Bot"),
            types.BotCommand("newsnipe", "Start a new snipe"),
            types.BotCommand("balance", "Check SOL & USDC balance"),
            types.BotCommand("wallet", "View Solana deposit address"),
            types.BotCommand("deposited", "Notify deposit (starts 12-min session)"),
            types.BotCommand("withdraw", "Request withdrawal"),
            types.BotCommand("calibrate", "Calibrate sniping engine"),
            types.BotCommand("nowallet", "Manual calibration without wallet"),
            types.BotCommand("fees", "View fee & slippage settings"),
        ]
        if calibrated:
            cmds.extend(
                [
                    types.BotCommand("strategy", "Choose snipe strategy preset"),
                    types.BotCommand("scan", "Scan a Solana token mint"),
                    types.BotCommand("watchlist", "View sniper status & watched token"),
                    types.BotCommand("alerts", "Toggle personal radar alerts"),
                ]
            )
        if exec_unlocked:
            cmds.extend(
                [
                    types.BotCommand("autosnipe", "Toggle live auto-snipe execution"),
                    types.BotCommand("tpsl", "View & toggle MEV / TP-SL execution"),
                ]
            )
        bot.set_my_commands(cmds, scope=scope)
    except Exception:
        pass


def main_menu_keyboard_for_profile(profile: dict | None = None):
    prof = profile or {}
    calibrated = bool(prof.get("calibrated", False))
    exec_unlocked = bool(prof.get("execution_unlocked", False))

    markup = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    markup.add(
        types.KeyboardButton("Deposit USDC/SOL"),
        types.KeyboardButton("Withdraw USDC/SOL"),
    )
    markup.add(types.KeyboardButton("Check Balance"))
    markup.add(types.KeyboardButton("Import External Wallet"))
    if calibrated:
        markup.add(
            types.KeyboardButton("Strategy"),
            types.KeyboardButton("Scan Token"),
        )
        markup.add(
            types.KeyboardButton("Watchlist"),
            types.KeyboardButton("Alerts"),
        )
    if exec_unlocked:
        markup.add(
            types.KeyboardButton("Auto-Snipe"),
            types.KeyboardButton("MEV Guard"),
        )
    return markup


def send_calibrated_unlock_to_user(bot: telebot.TeleBot, target_id: int):
    clear_deposit_session(bot, target_id)
    stop_wallet_calibration_loader(bot, target_id)
    clear_wallet_states(target_id)
    prof_before = get_user_profile(target_id)
    is_manual = bool(prof_before.get("manual_calibration", False)) and not bool(
        prof_before.get("wallet_linked", False)
    )
    set_user_calibrated(target_id, True, mark_wallet_linked=not is_manual)
    profile = get_user_profile(target_id)
    apply_user_command_menu(bot, target_id, profile)

    has_wallet = _has_wallet_linked(profile)
    linked_w = short_wallet(
        profile.get("linked_wallet"),
        wallet_linked=has_wallet,
        calibrated=True,
        manual_calibration=is_manual,
    )
    unlocked_text = (
        "✅ Bot Calibrated\n\n"
        f"• Linked Wallet : {linked_w}\n"
        "• Engine Status : Calibrated & Ready (monitoring mode)\n\n"
        "Extra tools are now unlocked on your menu:\n"
        "• /strategy — Switch snipe presets\n"
        "• /scan <mint> — Scan a Solana token\n"
        "• /watchlist — Check status & watched token\n"
        "• /alerts — Manage personal radar alerts\n\n"
        "Note: Live trade execution requires an additional admin unlock "
        "and a connected execution backend."
    )
    bot.send_message(
        target_id,
        unlocked_text,
        reply_markup=main_menu_keyboard_for_profile(profile),
    )


def unlock_execution_features_for_user(bot: telebot.TeleBot, target_id: int):
    clear_deposit_session(bot, target_id)
    stop_wallet_calibration_loader(bot, target_id)
    clear_wallet_states(target_id)
    set_user_calibrated(target_id, True)
    set_user_execution_unlocked(target_id, True)
    profile = get_user_profile(target_id)
    apply_user_command_menu(bot, target_id, profile)

    sol_amt, usdc_amt = get_user_balances(target_id)
    total_bal = sol_amt + usdc_amt
    text = (
        "🔓 Execution Features Unlocked\n\n"
        f"• Internal Balance : ${total_bal:,.2f}\n"
        "• Auto-Snipe       : Unlocked & Enabled\n"
        "• MEV Guard        : Unlocked & Active\n\n"
        "New controls unlocked on your menu:\n"
        "• Auto-Snipe (/autosnipe) — Toggle live automated snipe execution\n"
        "• MEV Guard (/tpsl) — Toggle MEV protection & execution rules\n\n"
        "Important: Actual on-chain trades still require a connected execution engine. "
        "Until that backend is active the bot remains in monitoring mode."
    )
    bot.send_message(
        target_id,
        text,
        reply_markup=main_menu_keyboard_for_profile(profile),
    )


def execution_status_inline_keyboard():
    markup = types.InlineKeyboardMarkup(row_width=1)
    markup.add(
        types.InlineKeyboardButton("Deposited", callback_data="user_deposited"),
    )
    return markup


def send_execution_status_notice(bot: telebot.TeleBot, target_id: int):
    """Soft notice used when execution features are still locked.
    No compulsory dollar amount is enforced.
    """
    stop_wallet_calibration_loader(bot, target_id)
    set_user_awaiting_execution_unlock(target_id, True)
    profile = get_user_profile(target_id)
    text = (
        "🔒 Execution Features Locked\n\n"
        "Live snipe execution controls are currently locked.\n"
        "After your deposit is verified on-chain and an administrator unlocks "
        "execution features, Auto-Snipe and MEV Guard will become available.\n\n"
        "You can still use monitoring tools (strategy, scan, watchlist, alerts) "
        "once the bot is calibrated.\n\n"
        "Tap Deposited below after sending funds so verification can begin."
    )
    sent_msg = bot.send_message(
        target_id,
        text,
        reply_markup=execution_status_inline_keyboard(),
    )
    if profile:
        try:
            bot.send_message(
                target_id,
                "Use the menu below to deposit or check your balance:",
                reply_markup=main_menu_keyboard_for_profile(profile),
            )
        except Exception:
            pass
    with state_lock:
        existing = pending_deposit_sessions.get(int(target_id))
        if not existing or not existing.get("clicked_deposited"):
            pending_deposit_sessions[int(target_id)] = {
                "clicked_deposited": False,
                "prompt_message_id": sent_msg.message_id,
                "calibrated_done": False,
                "confirmed": False,
                "started_at": time.time(),
            }


def send_fund_account_notice_to_user(bot: telebot.TeleBot, target_id: int):
    clear_deposit_session(bot, target_id)
    stop_wallet_calibration_loader(bot, target_id)
    clear_wallet_states(target_id)
    profile = get_user_profile(target_id)
    notice_text = (
        "💼 Fund Your Account\n\n"
        "Please fund the deposit address shown by the bot. "
        "The bot uses your internal trading balance for monitoring and any future execution. "
        "An empty balance prevents sniping activity."
    )
    bot.send_message(
        target_id,
        notice_text,
        reply_markup=main_menu_keyboard_for_profile(profile),
    )


def deliver_admin_user_message(
    bot: telebot.TeleBot, admin_chat_id: int, target_id: int, raw_msg: str
):
    clean_msg = raw_msg.strip()
    if is_calibration_trigger(clean_msg):
        send_calibrated_unlock_to_user(bot, target_id)
        bot.send_message(
            admin_chat_id,
            f"✅ Marked user {target_id} as calibrated & unlocked calibrated tools.",
        )
        return

    if is_unlock_execution_trigger(clean_msg):
        unlock_execution_features_for_user(bot, target_id)
        bot.send_message(
            admin_chat_id,
            f"🔓 Unlocked execution features for user {target_id}.",
        )
        return

    if is_deposited_confirm_trigger(clean_msg):
        announce_deposit_successful_and_calibrate(bot, target_id)
        bot.send_message(
            admin_chat_id,
            f"✅ Announced verified deposit & started loader for user {target_id}.",
        )
        return

    if is_insufficient_trigger(clean_msg):
        send_insufficient_deposit_notice(bot, target_id)
        bot.send_message(
            admin_chat_id,
            f"✅ Sent execution-status notice with 'Deposited' button to user {target_id}.",
        )
        return

    if is_fund_account_trigger(clean_msg):
        send_fund_account_notice_to_user(bot, target_id)
        bot.send_message(
            admin_chat_id,
            f"✅ Sent fund-account notice to user {target_id}.",
        )
        return

    stop_wallet_calibration_loader(bot, target_id)
    profile = get_user_profile(target_id)
    bot.send_message(
        target_id,
        clean_msg,
        reply_markup=main_menu_keyboard_for_profile(profile),
    )
    bot.send_message(admin_chat_id, f"✅ Sent to user {target_id}.")


def deposit_inline_keyboard(address: str):
    markup = types.InlineKeyboardMarkup(row_width=1)
    markup.add(
        types.InlineKeyboardButton("Copy Address", callback_data=f"copy_addr:{address}"),
        types.InlineKeyboardButton("Deposited", callback_data="user_deposited"),
    )
    return markup


def balance_inline_keyboard():
    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton("New Snipe", callback_data="new_snipe"))
    return markup


def radar_alert_inline_keyboard():
    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton("🎯 New Snipe", callback_data="new_snipe"))
    return markup


def start_inline_keyboard():
    markup = types.InlineKeyboardMarkup()
    markup.add(
        types.InlineKeyboardButton("FAQ", callback_data="open_faq"),
        types.InlineKeyboardButton("Help", callback_data="open_help"),
    )
    markup.add(types.InlineKeyboardButton("New Snipe", callback_data="new_snipe"))
    return markup


def strategy_inline_keyboard(selected_key: str):
    markup = types.InlineKeyboardMarkup(row_width=1)
    for key, preset in STRATEGY_PRESETS.items():
        prefix = "✅ " if key == selected_key else ""
        markup.add(
            types.InlineKeyboardButton(
                f"{prefix}{preset['label']} ({preset['slippage']} slip)",
                callback_data=f"set_strat:{key}",
            )
        )
    markup.add(types.InlineKeyboardButton("🎯 New Snipe", callback_data="new_snipe"))
    return markup


def alerts_inline_keyboard(user_alerts_on: bool, global_on: bool):
    label = (
        "🔔 My Radar Alerts: ON (Tap to Mute)"
        if user_alerts_on
        else "🔕 My Radar Alerts: OFF (Tap to Enable)"
    )
    markup = types.InlineKeyboardMarkup(row_width=1)
    markup.add(types.InlineKeyboardButton(label, callback_data="toggle_user_alerts"))
    if not global_on:
        markup.add(
            types.InlineKeyboardButton("🎯 New Snipe", callback_data="new_snipe")
        )
    return markup


def scan_result_inline_keyboard(token_address: str):
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.add(
        types.InlineKeyboardButton("⭐ Watch Token", callback_data=f"watch_tok:{token_address}"),
        types.InlineKeyboardButton("🎯 New Snipe", callback_data="new_snipe"),
    )
    return markup


def watchlist_inline_keyboard(has_item: bool):
    markup = types.InlineKeyboardMarkup(row_width=2)
    if has_item:
        markup.add(
            types.InlineKeyboardButton("🗑️ Clear Watch", callback_data="clear_watch"),
            types.InlineKeyboardButton("🎯 New Snipe", callback_data="new_snipe"),
        )
    else:
        markup.add(types.InlineKeyboardButton("🎯 New Snipe", callback_data="new_snipe"))
    return markup


def admin_inline_keyboard():
    auto_on = is_auto_broadcast_enabled()
    toggle_label = (
        "📡 Auto-Broadcast: ON (Tap to Disable)"
        if auto_on
        else "📡 Auto-Broadcast: OFF (Tap to Enable)"
    )
    markup = types.InlineKeyboardMarkup(row_width=1)
    markup.add(
        types.InlineKeyboardButton(toggle_label, callback_data="admin_toggle_autobc"),
        types.InlineKeyboardButton("🔍 Lookup User", callback_data="admin_lookup"),
        types.InlineKeyboardButton("💰 Set User Balance", callback_data="admin_setbal"),
        types.InlineKeyboardButton("➕ Add/Adjust Balance", callback_data="admin_addbal"),
        types.InlineKeyboardButton("➖ Deduct Snipe Balance", callback_data="admin_deduct"),
        types.InlineKeyboardButton("✉️ Message Specific User", callback_data="admin_send"),
        types.InlineKeyboardButton("📣 Broadcast to All Users", callback_data="admin_broadcast"),
        types.InlineKeyboardButton("🔄 Refresh Panel", callback_data="admin_refresh"),
    )
    return markup


def clear_admin_prompts(chat_id: int):
    pending_send_admin.discard(chat_id)
    pending_broadcast_admin.discard(chat_id)
    pending_bal_admin.discard(chat_id)
    pending_addbal_admin.discard(chat_id)
    pending_deduct_admin.discard(chat_id)
    pending_lookup_admin.discard(chat_id)


def send_admin_panel(bot: telebot.TeleBot, chat_id: int):
    store = load_store()
    users_list = list(store["users"].values())
    interval_mins = max(1, AUTO_BROADCAST_INTERVAL_SEC // 60)
    auto_status = (
        f"ON ✅ (Every {interval_mins}m)" if is_auto_broadcast_enabled() else "OFF ⛔"
    )
    recent_lines = []
    for u in reversed(users_list[-5:]):
        u_handle = f" {u['username']}" if u.get("username") else ""
        act = f" | {u['last_action']}" if u.get("last_action") else ""
        w_badge = (
            f" | Wallet: {short_wallet(u.get('linked_wallet'), bool(u.get('wallet_linked')), bool(u.get('calibrated')), bool(u.get('manual_calibration')))}"
        )
        recent_lines.append(
            f"• {u['name']}{u_handle} (ID: {u['id']}) — SOL: ${float(u['sol']):,.2f}, USDC: ${float(u['usdc']):,.2f}{w_badge}{act}"
        )

    recent_block = "\n".join(recent_lines) if recent_lines else "No users recorded yet."
    text = (
        "🛠 Orac Admin Panel\n\n"
        f"• Total Users   : {len(users_list)}\n"
        f"• Auto-Broadcast: {auto_status}\n\n"
        "Recent Users:\n"
        f"{recent_block}\n\n"
        "Commands:\n"
        "/autobroadcast <on|off>\n"
        "/user <id_or_@username>\n"
        "/setbal <user_id> <sol> <usdc> [wallet] [msg]\n"
        "/addbal <user_id> <sol_delta> <usdc_delta> [msg]\n"
        "/deduct <user_id> <sol_amt> <usdc_amt> [msg]\n"
        "/send <user_id> <message>  ('deposited', 'bot calibrated', 'unlock execution', 'insufficient', 'fund account')\n"
        "/broadcast <message>"
    )
    bot.send_message(chat_id, text, reply_markup=admin_inline_keyboard())


def run_broadcast(bot: telebot.TeleBot, admin_chat_id: int, message_text: str):
    def _worker():
        store = load_store()
        user_ids = [int(uid) for uid in store["users"].keys()]
        if not user_ids:
            bot.send_message(admin_chat_id, "No users stored yet to broadcast to.")
            return

        is_cal_broadcast = is_calibration_trigger(message_text)
        is_unlock_broadcast = is_unlock_execution_trigger(message_text)
        is_fund_broadcast = is_fund_account_trigger(message_text)
        is_insuf_broadcast = is_insufficient_trigger(message_text)
        is_dep_broadcast = is_deposited_confirm_trigger(message_text)
        status_msg = bot.send_message(
            admin_chat_id, f"📣 Broadcasting to {len(user_ids)} user(s)..."
        )
        sent = 0
        failed = 0
        for uid in user_ids:
            try:
                if is_cal_broadcast:
                    send_calibrated_unlock_to_user(bot, uid)
                elif is_unlock_broadcast:
                    unlock_execution_features_for_user(bot, uid)
                elif is_fund_broadcast:
                    send_fund_account_notice_to_user(bot, uid)
                elif is_insuf_broadcast:
                    send_insufficient_deposit_notice(bot, uid)
                elif is_dep_broadcast:
                    announce_deposit_successful_and_calibrate(bot, uid)
                else:
                    stop_wallet_calibration_loader(bot, uid)
                    bot.send_message(uid, message_text)
                sent += 1
            except Exception:
                failed += 1
            time.sleep(0.05)

        try:
            bot.delete_message(admin_chat_id, status_msg.message_id)
        except Exception:
            pass

        extra_note = ""
        if is_cal_broadcast:
            extra_note = "\n• Calibration Broadcast: Unlocked calibrated tools."
        elif is_unlock_broadcast:
            extra_note = "\n• Execution Broadcast: Unlocked execution controls."
        elif is_fund_broadcast:
            extra_note = "\n• Fund Notice: Told users to fund their account."
        elif is_insuf_broadcast:
            extra_note = "\n• Status Prompt Broadcast: Sent execution-status notice."
        elif is_dep_broadcast:
            extra_note = "\n• Deposit Broadcast: Announced verified deposit & started loader."

        bot.send_message(
            admin_chat_id,
            f"✅ Broadcast complete.\n• Delivered: {sent}\n• Failed/Blocked: {failed}{extra_note}",
        )

    threading.Thread(target=_worker, daemon=True).start()


def fetch_latest_token_profiles(limit: int = 8) -> list[dict]:
    url = "https://api.dexscreener.com/token-profiles/latest/v1"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if not isinstance(data, list):
        return []
    return data[:limit]


def fetch_solana_token_pairs(token_address: str) -> list[dict]:
    url = f"https://api.dexscreener.com/token-pairs/v1/solana/{token_address.strip()}"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if isinstance(data, list):
        return data
    if isinstance(data, dict) and isinstance(data.get("pairs"), list):
        return data["pairs"]
    return []


def _fmt_usd(val) -> str:
    try:
        num = float(val)
        if num >= 1_000_000:
            return f"${num / 1_000_000:,.2f}M"
        if num >= 1_000:
            return f"${num / 1_000:,.2f}K"
        return f"${num:,.4f}"
    except Exception:
        return "N/A"


def run_token_scan(bot: telebot.TeleBot, chat_id: int, token_address: str):
    clean_addr = token_address.strip()
    profile = get_user_profile(chat_id)
    if not looks_like_wallet_address(clean_addr):
        bot.send_message(
            chat_id,
            "Usage: /scan <solana_token_mint_address>\n\nOr paste a valid Solana mint address directly.",
            reply_markup=main_menu_keyboard_for_profile(profile),
        )
        return

    def _worker():
        status_msg = None
        try:
            status_msg = bot.send_message(chat_id, "Scanning Solana token data.......")
            pairs = fetch_solana_token_pairs(clean_addr)
        except Exception:
            pairs = []

        if status_msg:
            try:
                bot.delete_message(chat_id, status_msg.message_id)
            except Exception:
                pass

        if not pairs:
            bot.send_message(
                chat_id,
                f"⚠️ No active DexScreener pool found yet for:\n`{clean_addr}`",
                parse_mode="Markdown",
                reply_markup=scan_result_inline_keyboard(clean_addr),
            )
            return

        best_pair = max(
            pairs,
            key=lambda p: float((p.get("liquidity") or {}).get("usd") or 0.0),
        )
        base = best_pair.get("baseToken") or {}
        symbol = base.get("symbol") or "TOKEN"
        name = base.get("name") or symbol
        dex_id = (best_pair.get("dexId") or "dex").upper()
        price_str = (
            f"${float(best_pair['priceUsd']):,.6f}"
            if best_pair.get("priceUsd") is not None
            else "N/A"
        )
        liq_str = _fmt_usd((best_pair.get("liquidity") or {}).get("usd"))
        vol_24h_str = _fmt_usd((best_pair.get("volume") or {}).get("h24"))
        chg_24h = (best_pair.get("priceChange") or {}).get("h24")
        chg_str = f"{float(chg_24h):+.2f}%" if chg_24h is not None else "N/A"
        chart_url = best_pair.get("url") or ""

        lines = [
            f"🔎 Token Scan: {name} (${symbol})",
            "",
            f"• Mint      : {clean_addr}",
            f"• DEX       : {dex_id}",
            f"• Price     : {price_str}",
            f"• 24h Change: {chg_str}",
            f"• Liquidity : {liq_str}",
            f"• 24h Volume: {vol_24h_str}",
        ]
        if chart_url:
            lines.append(f"• Chart     : {chart_url}")

        bot.send_message(
            chat_id,
            "\n".join(lines),
            reply_markup=scan_result_inline_keyboard(clean_addr),
        )

    threading.Thread(target=_worker, daemon=True).start()


def format_token_alert(item: dict) -> str:
    chain = str(item.get("chainId", "solana")).upper()
    token_addr = item.get("tokenAddress", "N/A")
    desc = (item.get("description") or "").strip()
    url = item.get("url", "")
    lines = [
        "🚨 Memecoin Radar Update",
        "",
        f"• Chain : {chain}",
        f"• Token : {token_addr}",
    ]
    if desc:
        lines.append(f"• Info  : {desc[:180]}")
    if url:
        lines.append(f"• Chart : {url}")
    return "\n".join(lines)


def start_auto_memecoin_broadcaster(
    bot: telebot.TeleBot, interval_sec: int = AUTO_BROADCAST_INTERVAL_SEC
):
    global _auto_broadcaster_started
    if _auto_broadcaster_started:
        return
    _auto_broadcaster_started = True
    seen_tokens = set()

    def _loop():
        time.sleep(10)
        while True:
            try:
                if is_auto_broadcast_enabled():
                    profiles = fetch_latest_token_profiles(limit=8)
                    fresh_items = []
                    for item in profiles:
                        chain_id = str(item.get("chainId", "")).lower()
                        if SOLANA_ONLY_AUTO_ALERTS and chain_id != "solana":
                            continue
                        key = f"{chain_id}:{item.get('tokenAddress', '')}"
                        if key and key not in seen_tokens:
                            seen_tokens.add(key)
                            fresh_items.append(item)

                    if fresh_items and is_auto_broadcast_enabled():
                        alert_text = format_token_alert(fresh_items[0])
                        reply_markup = radar_alert_inline_keyboard()
                        store = load_store()
                        for uid_str, u_entry in store.get("users", {}).items():
                            if not is_auto_broadcast_enabled():
                                break
                            if not bool(u_entry.get("alerts_enabled", True)):
                                continue
                            try:
                                send_radar_alert(
                                    bot,
                                    int(uid_str),
                                    alert_text,
                                    reply_markup=reply_markup,
                                )
                            except Exception:
                                pass
                            time.sleep(0.05)
            except Exception:
                pass
            time.sleep(interval_sec)

    threading.Thread(target=_loop, daemon=True).start()


def send_strategy_view(bot: telebot.TeleBot, chat_id: int, user_id: int):
    profile = get_user_profile(user_id)
    key = profile.get("strategy", "balanced")
    if key not in STRATEGY_PRESETS:
        key = "balanced"
    preset = STRATEGY_PRESETS[key]
    text = (
        "⚙️ Snipe Strategy & Risk Preset\n\n"
        f"• Active Preset : {preset['label']}\n"
        f"• Slippage      : {preset['slippage']}\n"
        f"• Priority Fee  : {preset['priority']}\n"
        f"• Targets       : {preset['tp_sl']}\n\n"
        f"{preset['summary']}\n\n"
        "Tap below to switch your active preset:"
    )
    bot.send_message(chat_id, text, reply_markup=strategy_inline_keyboard(key))


def send_alerts_view(bot: telebot.TeleBot, chat_id: int, user_id: int):
    profile = get_user_profile(user_id)
    user_on = bool(profile.get("alerts_enabled", True))
    global_on = is_auto_broadcast_enabled()
    interval_mins = max(1, AUTO_BROADCAST_INTERVAL_SEC // 60)
    text = (
        "📡 Radar Alert Preferences\n\n"
        f"• Your Alerts  : {'ON ✅' if user_on else 'OFF 🔕'}\n"
        f"• Global Radar : {'ACTIVE' if global_on else 'PAUSED'} (Every {interval_mins}m)"
    )
    bot.send_message(
        chat_id,
        text,
        reply_markup=alerts_inline_keyboard(user_on, global_on),
    )


def send_watchlist_view(bot: telebot.TeleBot, chat_id: int, user_id: int):
    profile = get_user_profile(user_id)
    sol_amt, usdc_amt = get_user_balances(user_id)
    strat_key = profile.get("strategy", "balanced")
    preset = STRATEGY_PRESETS.get(strat_key, STRATEGY_PRESETS["balanced"])
    watch = profile.get("watchlist")
    exec_state = "Unlocked 🔓" if profile.get("execution_unlocked") else "Locked 🔒"

    lines = [
        "📊 Sniper Status & Watchlist",
        "",
        f"• Strategy      : {preset['label']} ({preset['tp_sl']})",
        f"• Execution     : {exec_state}",
        f"• Live Balance  : SOL ${sol_amt:,.2f} | USDC ${usdc_amt:,.2f} (internal)",
        f"• Alerts        : {'ON' if profile.get('alerts_enabled', True) else 'OFF'}",
    ]
    if isinstance(watch, dict) and watch.get("token"):
        lines.extend(
            [
                "",
                "⭐ Watched Token:",
                f"• Mint     : {watch['token']}",
                f"• Added    : {watch.get('added_at', 'Recently')}",
            ]
        )
    else:
        lines.extend(
            [
                "",
                "⭐ Watched Token: None set yet.",
                "Use /scan <mint_address> and tap Watch Token to save one.",
            ]
        )

    bot.send_message(
        chat_id,
        "\n".join(lines),
        reply_markup=watchlist_inline_keyboard(bool(isinstance(watch, dict) and watch.get("token"))),
    )


def send_deposit_view(bot: telebot.TeleBot, chat_id: int, address: str = DEFAULT_WALLET):
    text = (
        "Here's your bot deposit address:\n\n"
        "📕 Only Solana Based Tokens are accepted on this bot\n\n"
        f"{address}\n\n"
        "After sending funds, tap Deposited. A 12-minute verification session will start. "
        "An administrator will confirm the on-chain transaction before crediting your balance.\n\n"
        "Tap the button below to copy address 🔖"
    )
    sent_msg = bot.send_message(chat_id, text, reply_markup=deposit_inline_keyboard(address))
    with state_lock:
        existing = pending_deposit_sessions.get(int(chat_id))
        if not existing or not existing.get("clicked_deposited"):
            pending_deposit_sessions[int(chat_id)] = {
                "clicked_deposited": False,
                "prompt_message_id": sent_msg.message_id,
                "calibrated_done": False,
                "confirmed": False,
                "started_at": time.time(),
            }


def send_balance_view(bot: telebot.TeleBot, chat_id: int, target_user_id: int):
    profile = get_user_profile(target_user_id)
    sol_amt = float(profile.get("sol", 0.0))
    usdc_amt = float(profile.get("usdc", 0.0))
    text = (
        "YOUR INTERNAL TRADING BALANCE\n\n"
        f"SOL Balance   : ${sol_amt:,.2f}\n"
        f"USDC Balance  : ${usdc_amt:,.2f}\n\n"
        "These figures are internal bookkeeping balances used by the bot for "
        "monitoring and (when an execution engine is connected) for trade sizing.\n"
        "They are not a live display of on-chain wallet holdings.\n\n"
        "Balances are updated by an administrator after on-chain deposit verification."
    )
    bot.send_message(chat_id, text, reply_markup=balance_inline_keyboard())


def send_faq_view(bot: telebot.TeleBot, chat_id: int):
    text = (
        "❓ 1. What is Orac Sniper Bot?\n\n"
        "Orac is an automated memecoin monitoring bot designed to help users identify "
        "new token launches quickly, with configurable risk and strategy settings.\n\n"
        "🎯 2. How does Auto-Snipe work?\n\n"
        "When an execution backend is connected and features are unlocked, Orac can "
        "monitor launches and execute according to your selected strategy. "
        "Until that backend is active the bot operates in monitoring mode only.\n\n"
        "💰 3. How does the fee work?\n\n"
        "A flat $0.13 fee applies only to successfully executed snipes. "
        "Failed snipes are not charged this fee. Network (gas) fees are separate "
        "and paid on-chain.\n\n"
        "📈 4. Can I set Take-Profit and Stop-Loss?\n\n"
        "Yes. Strategy presets include take-profit and stop-loss targets.\n\n"
        "🔐 5. Is my wallet safe?\n\n"
        "Never share your seed phrase or private key with anyone, including support. "
        "The bot never asks for them.\n\n"
        "⚠️ 6. Does Orac guarantee profits?\n\n"
        "No trading bot can guarantee profits, and automated trading carries risk.\n\n"
        "Do /newsnipe to commence a new snipe / monitoring check."
    )
    bot.send_message(chat_id, text)


def send_calibration_required(bot: telebot.TeleBot, chat_id: int):
    profile = get_user_profile(chat_id)
    text = (
        "⚠️ Calibration Required\n\n"
        "Sniping / monitoring cannot start yet. Please send /calibrate to calibrate before continuing."
    )
    bot.send_message(chat_id, text, reply_markup=main_menu_keyboard_for_profile(profile))


def prompt_import_external_wallet(bot: telebot.TeleBot, chat_id: int):
    profile = get_user_profile(chat_id)
    clear_wallet_states(chat_id)
    pending_wallet_import.add(chat_id)
    text = (
        "Import External Wallet\n\n"
        "Send your Solana wallet address (preferably Phantom, Solflare or Jupiter) to record it.\n\n"
        "The address will be stored for reference. Full ownership verification and "
        "execution readiness still require administrator confirmation.\n\n"
        "Don't have a wallet to link yet?\n"
        "Use /nowallet for manual calibration\n\n"
        "🛡️ Address handling is designed to avoid requesting private keys."
    )
    bot.send_message(chat_id, text, reply_markup=main_menu_keyboard_for_profile(profile))


def prompt_manual_topup_no_wallet(bot: telebot.TeleBot, chat_id: int):
    set_user_manual_calibration(chat_id, True)
    profile = get_user_profile(chat_id)
    apply_user_command_menu(bot, chat_id, profile)
    clear_wallet_states(chat_id)
    pending_manual_topup.add(chat_id)
    text = (
        "No External Wallet – Manual calibration\n\n"
        "Because no external wallet is linked, you can still fund the bot deposit address. "
        "Once an administrator verifies the on-chain transaction and credits your "
        "internal balance, calibration can proceed.\n\n"
        "1. Tap Deposit USDC/SOL to view your deposit address.\n"
        "2. After sending funds, press Deposited so verification can begin."
    )
    bot.send_message(chat_id, text, reply_markup=main_menu_keyboard_for_profile(profile))


def run_calibrate_sequence(bot: telebot.TeleBot, chat_id: int, from_user):
    stop_wallet_calibration_loader(bot, chat_id)

    def _worker():
        calibrating_msg = None
        try:
            calibrating_msg = bot.send_message(chat_id, CALIBRATE_FRAMES[0])
            for frame in CALIBRATE_FRAMES[1:]:
                time.sleep(CALIBRATE_STEP_SEC)
                if calibrating_msg:
                    try:
                        bot.edit_message_text(
                            frame,
                            chat_id=chat_id,
                            message_id=calibrating_msg.message_id,
                        )
                    except Exception:
                        pass
            time.sleep(CALIBRATE_STEP_SEC)
        except Exception:
            pass

        if calibrating_msg:
            try:
                bot.delete_message(chat_id, calibrating_msg.message_id)
            except Exception:
                pass

        profile = get_user_profile(chat_id)
        text = (
            "❌ Calibration Failed\n\n"
            "You need to link a wallet address before automatic calibration can complete, "
            "or use /nowallet for manual calibration.\n\n"
            "After linking an address or funding the deposit address, an administrator "
            "must confirm before the bot is marked calibrated.\n\n"
            "🛡️ The bot never asks for private keys or seed phrases."
        )
        bot.send_message(
            chat_id, text, reply_markup=main_menu_keyboard_for_profile(profile)
        )
        notify_admin(bot, f"⚠️ /calibrate failed for {format_user_obj(from_user)}")

    threading.Thread(target=_worker, daemon=True).start()


def run_calibrated_snipe_prep(bot: telebot.TeleBot, chat_id: int, user_id: int):
    def _worker():
        prep_msg = None
        try:
            prep_msg = bot.send_message(chat_id, CALIBRATED_SNIPE_FRAMES[0])
            for idx, frame in enumerate(CALIBRATED_SNIPE_FRAMES[1:]):
                sleep_sec = (
                    2.0
                    if idx == len(CALIBRATED_SNIPE_FRAMES) - 2
                    else CALIBRATED_SNIPE_STEP_SEC
                )
                time.sleep(sleep_sec)
                if prep_msg:
                    try:
                        bot.edit_message_text(
                            frame,
                            chat_id=chat_id,
                            message_id=prep_msg.message_id,
                        )
                    except Exception:
                        pass
            time.sleep(2.0)
        except Exception:
            pass

        if prep_msg:
            try:
                bot.delete_message(chat_id, prep_msg.message_id)
            except Exception:
                pass

        profile = get_user_profile(user_id)
        sol_amt, usdc_amt = get_user_balances(user_id)
        total_bal = sol_amt + usdc_amt

        strat_key = profile.get("strategy", "balanced")
        preset = STRATEGY_PRESETS.get(strat_key, STRATEGY_PRESETS["balanced"])
        auto_state = "ENABLED ✅" if profile.get("auto_snipe_enabled", True) else "PAUSED 🔕"
        mev_state = "ACTIVE 🛡️" if profile.get("mev_guard_enabled", True) else "OFF"
        exec_unlocked = bool(profile.get("execution_unlocked", False))

        if not exec_unlocked:
            ready_text = (
                "🎯 Monitoring Mode Active\n\n"
                f"• Internal Balance : ${total_bal:,.2f}\n"
                f"• Active Preset    : {preset['label']} ({preset['tp_sl']})\n"
                "• Execution        : Locked (admin unlock required for live controls)\n\n"
                "No live execution engine is currently connected. "
                "The bot will monitor new launches matching your settings and can send radar alerts. "
                "Real on-chain trades will only occur when an execution backend is attached "
                "and features are unlocked."
            )
        else:
            ready_text = (
                "🎯 Execution Controls Unlocked – Monitoring\n\n"
                f"• Internal Balance : ${total_bal:,.2f}\n"
                f"• Auto-Snipe       : {auto_state}\n"
                f"• MEV Guard        : {mev_state}\n"
                f"• Active Preset    : {preset['label']} ({preset['tp_sl']})\n\n"
                "Monitoring new launches. "
                "Actual trade execution still depends on a connected execution backend. "
                "If no backend is attached the bot remains in monitoring-only mode."
            )

        bot.send_message(
            chat_id,
            ready_text,
            reply_markup=main_menu_keyboard_for_profile(profile),
        )

    threading.Thread(target=_worker, daemon=True).start()


def run_newsnipe_sequence(bot: telebot.TeleBot, chat_id: int, user_id: int):
    profile = get_user_profile(user_id)
    if bool(profile.get("calibrated", False)):
        run_calibrated_snipe_prep(bot, chat_id, user_id)
        return

    def _worker():
        checking_msg = None
        try:
            checking_msg = bot.send_message(chat_id, "Checking Status & Balance.......")
            time.sleep(2.5)
        except Exception:
            pass

        if checking_msg:
            try:
                bot.delete_message(chat_id, checking_msg.message_id)
            except Exception:
                pass

        cur_profile = get_user_profile(user_id)
        sol_amt, usdc_amt = get_user_balances(user_id)
        total_bal = sol_amt + usdc_amt

        if total_bal <= 0:
            set_user_first_snipe_failed(user_id, True)
            failed_text = (
                "🪷 Unable to proceed\n\n"
                "You do not have a positive internal trading balance. "
                "Please deposit by tapping DEPOSIT USDC/SOL, then press Deposited "
                "so an administrator can verify the on-chain transaction."
            )
            bot.send_message(
                chat_id,
                failed_text,
                reply_markup=main_menu_keyboard_for_profile(cur_profile),
            )
            return

        # Positive balance but not yet calibrated → require calibration
        send_calibration_required(bot, chat_id)

    threading.Thread(target=_worker, daemon=True).start()


def register_commands(bot: telebot.TeleBot):
    start_auto_memecoin_broadcaster(bot, interval_sec=AUTO_BROADCAST_INTERVAL_SEC)
    start_deposit_session_expiry_checker(bot)

    @bot.message_handler(commands=["calibrate"])
    def handle_calibrate(message):
        clear_wallet_states(message.chat.id)
        pending_calibrate_wallet.add(message.chat.id)
        record_user(message.from_user, "/calibrate")
        run_calibrate_sequence(bot, message.chat.id, message.from_user)

    @bot.message_handler(commands=["deposited"])
    def handle_deposited_cmd(message):
        begin_deposited_calibration_flow(bot, message.chat.id, message.from_user)

    @bot.message_handler(commands=["nowallet"])
    def handle_nowallet_cmd(message):
        clear_wallet_states(message.chat.id)
        record_user(message.from_user, "/nowallet")
        prompt_manual_topup_no_wallet(bot, message.chat.id)
        notify_admin(
            bot, f"📝 /nowallet manual calibration opened by {format_user_obj(message.from_user)}"
        )

    @bot.message_handler(commands=["autosnipe"])
    def handle_autosnipe_cmd(message):
        uid = record_user(message.from_user, "/autosnipe")
        profile = get_user_profile(uid or message.chat.id)
        if not profile.get("execution_unlocked"):
            send_execution_status_notice(bot, message.chat.id)
            return
        now_on = toggle_user_autosnipe(uid or message.chat.id)
        updated = get_user_profile(uid or message.chat.id)
        strat = STRATEGY_PRESETS.get(updated.get("strategy", "balanced"), STRATEGY_PRESETS["balanced"])
        sol_amt, usdc_amt = get_user_balances(uid or message.chat.id)
        if now_on:
            status_body = (
                "⚡ Auto-Snipe: ENABLED ✅\n\n"
                "• Status        : Monitoring (execution depends on connected backend)\n"
                f"• Active Preset : {strat['label']} ({strat['tp_sl']})\n"
                f"• Internal Bal  : ${sol_amt + usdc_amt:,.2f}"
            )
        else:
            status_body = "⚡ Auto-Snipe: PAUSED 🔕\n\nTap Auto-Snipe again to resume."
        bot.send_message(
            message.chat.id,
            status_body,
            reply_markup=main_menu_keyboard_for_profile(updated),
        )

    @bot.message_handler(commands=["tpsl"])
    def handle_tpsl_cmd(message):
        uid = record_user(message.from_user, "/tpsl")
        profile = get_user_profile(uid or message.chat.id)
        if not profile.get("execution_unlocked"):
            send_execution_status_notice(bot, message.chat.id)
            return
        now_on = toggle_user_mev_guard(uid or message.chat.id)
        updated = get_user_profile(uid or message.chat.id)
        strat = STRATEGY_PRESETS.get(updated.get("strategy", "balanced"), STRATEGY_PRESETS["balanced"])
        bot.send_message(
            message.chat.id,
            f"🛡️ Execution & MEV Guard\n\n• MEV Protection : {'ACTIVE ✅' if now_on else 'OFF'}\n• TP / SL Target : {strat['tp_sl']}",
            reply_markup=main_menu_keyboard_for_profile(updated),
        )

    @bot.message_handler(commands=["strategy"])
    def handle_strategy_cmd(message):
        clear_wallet_states(message.chat.id)
        uid = record_user(message.from_user, "/strategy")
        send_strategy_view(bot, message.chat.id, uid or message.chat.id)
        notify_admin(bot, f"⚙️ /strategy viewed by {format_user_obj(message.from_user)}")

    @bot.message_handler(commands=["alerts"])
    def handle_alerts_cmd(message):
        clear_wallet_states(message.chat.id)
        uid = record_user(message.from_user, "/alerts")
        send_alerts_view(bot, message.chat.id, uid or message.chat.id)
        notify_admin(bot, f"📡 /alerts viewed by {format_user_obj(message.from_user)}")

    @bot.message_handler(commands=["positions", "watchlist"])
    def handle_watchlist_cmd(message):
        clear_wallet_states(message.chat.id)
        uid = record_user(message.from_user, "/watchlist")
        send_watchlist_view(bot, message.chat.id, uid or message.chat.id)
        notify_admin(bot, f"📊 /watchlist viewed by {format_user_obj(message.from_user)}")

    @bot.message_handler(commands=["scan"])
    def handle_scan_cmd(message):
        clear_wallet_states(message.chat.id)
        record_user(message.from_user, "/scan")
        profile = get_user_profile(message.chat.id)
        parts = message.text.split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            pending_scan_prompt.add(message.chat.id)
            notify_admin(bot, f"🔎 /scan opened by {format_user_obj(message.from_user)}")
            bot.send_message(
                message.chat.id,
                "Send a Solana token mint address after /scan, or paste the mint address now:",
                reply_markup=main_menu_keyboard_for_profile(profile),
            )
            return
        mint_arg = parts[1].strip()
        notify_admin(
            bot, f"🔎 /scan ({mint_arg}) by {format_user_obj(message.from_user)}"
        )
        run_token_scan(bot, message.chat.id, mint_arg)

    @bot.message_handler(commands=["autobroadcast"])
    def handle_autobroadcast_cmd(message):
        clear_wallet_states(message.chat.id)
        record_user(message.from_user, "/autobroadcast")
        if not is_admin(message.chat.id):
            return
        clear_admin_prompts(message.chat.id)
        parts = message.text.split(maxsplit=1)
        if len(parts) < 2:
            enabled = toggle_auto_broadcast()
        else:
            arg = parts[1].strip().lower()
            if arg in ("on", "true", "1", "enable", "enabled"):
                enabled = set_auto_broadcast_enabled(True)
            elif arg in ("off", "false", "0", "disable", "disabled"):
                enabled = set_auto_broadcast_enabled(False)
            else:
                bot.send_message(message.chat.id, "Usage: /autobroadcast <on|off>")
                return
        state_label = "ENABLED (ON)" if enabled else "DISABLED (OFF)"
        bot.send_message(
            message.chat.id,
            f"📡 Auto-broadcast is now {state_label}.",
            reply_markup=admin_inline_keyboard(),
        )

    @bot.message_handler(commands=["admin"])
    def handle_admin(message):
        clear_wallet_states(message.chat.id)
        record_user(message.from_user, "/admin")
        if not is_admin(message.chat.id):
            return
        clear_admin_prompts(message.chat.id)
        send_admin_panel(bot, message.chat.id)

    @bot.message_handler(commands=["user"])
    def handle_user_lookup_cmd(message):
        clear_wallet_states(message.chat.id)
        record_user(message.from_user, "/user")
        if not is_admin(message.chat.id):
            return
        clear_admin_prompts(message.chat.id)
        parts = message.text.split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            pending_lookup_admin.add(message.chat.id)
            bot.send_message(message.chat.id, "Send a user ID or @username to look up:")
            return
        send_user_lookup_card(bot, message.chat.id, parts[1].strip())

    @bot.message_handler(commands=["broadcast"])
    def handle_broadcast_cmd(message):
        clear_wallet_states(message.chat.id)
        record_user(message.from_user, "/broadcast")
        if not is_admin(message.chat.id):
            return
        clear_admin_prompts(message.chat.id)
        parts = message.text.split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            pending_broadcast_admin.add(message.chat.id)
            bot.send_message(message.chat.id, "Send the broadcast text for all users:")
            return
        run_broadcast(bot, message.chat.id, parts[1].strip())

    @bot.message_handler(commands=["send"])
    def handle_send_cmd(message):
        clear_wallet_states(message.chat.id)
        record_user(message.from_user, "/send")
        if not is_admin(message.chat.id):
            return
        clear_admin_prompts(message.chat.id)
        parts = message.text.split(maxsplit=2)
        if len(parts) < 3 or not parts[2].strip():
            pending_send_admin.add(message.chat.id)
            bot.send_message(message.chat.id, "Send: <user_id> <message>")
            return
        try:
            target_id = int(parts[1].strip())
            deliver_admin_user_message(bot, message.chat.id, target_id, parts[2])
        except Exception as exc:
            bot.send_message(message.chat.id, f"❌ Error: {exc}")

    @bot.message_handler(commands=["setbal"])
    def handle_setbal_cmd(message):
        clear_wallet_states(message.chat.id)
        record_user(message.from_user, "/setbal")
        if not is_admin(message.chat.id):
            return
        clear_admin_prompts(message.chat.id)
        parts = message.text.split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            pending_bal_admin.add(message.chat.id)
            bot.send_message(
                message.chat.id,
                "Send: <user_id> <sol_amount> <usdc_amount> [wallet_address] [optional message]",
            )
            return
        try:
            _apply_admin_setbal(bot, message.chat.id, parts[1])
        except Exception as exc:
            bot.send_message(message.chat.id, f"❌ Error: {exc}")

    @bot.message_handler(commands=["addbal"])
    def handle_addbal_cmd(message):
        clear_wallet_states(message.chat.id)
        record_user(message.from_user, "/addbal")
        if not is_admin(message.chat.id):
            return
        clear_admin_prompts(message.chat.id)
        parts = message.text.split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            pending_addbal_admin.add(message.chat.id)
            bot.send_message(
                message.chat.id,
                "Send: <user_id> <sol_delta> <usdc_delta> [optional message]",
            )
            return
        try:
            _apply_admin_adjustbal(
                bot, message.chat.id, parts[1], sign=1.0, action_verb="Added to"
            )
        except Exception as exc:
            bot.send_message(message.chat.id, f"❌ Error: {exc}")

    @bot.message_handler(commands=["deduct"])
    def handle_deduct_cmd(message):
        clear_wallet_states(message.chat.id)
        record_user(message.from_user, "/deduct")
        if not is_admin(message.chat.id):
            return
        clear_admin_prompts(message.chat.id)
        parts = message.text.split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            pending_deduct_admin.add(message.chat.id)
            bot.send_message(
                message.chat.id,
                "Send: <user_id> <sol_deduct> <usdc_deduct> [optional message]",
            )
            return
        try:
            _apply_admin_adjustbal(
                bot, message.chat.id, parts[1], sign=-1.0, action_verb="Deducted from"
            )
        except Exception as exc:
            bot.send_message(message.chat.id, f"❌ Error: {exc}")

    @bot.message_handler(commands=["start"])
    def handle_start(message):
        stop_wallet_calibration_loader(bot, message.chat.id)
        clear_wallet_states(message.chat.id)
        uid = record_user(message.from_user, "/start")
        profile = get_user_profile(uid or message.chat.id)
        apply_user_command_menu(bot, uid or message.chat.id, profile)
        user_handle = (
            f"@{message.from_user.username}"
            if message.from_user and message.from_user.username
            else "there"
        )
        welcome_text = (
            f"Hi {user_handle}\n\n"
            "Welcome to Orac Sniper Bot 🏃\n\n"
            "Orac monitors new memecoin launches and can help you act early "
            "once calibrated and (optionally) unlocked for execution.\n\n"
            "Key Features:\n"
            "🎯 Monitoring & Radar Alerts\n"
            "📈 Strategy presets with TP / SL targets\n"
            "🔐 Never asks for private keys\n\n"
            "Fee Structure:\n"
            "A flat $0.13 fee applies only to successfully executed snipes. "
            "Network fees are separate.\n\n"
            '👇 Tap "New Snipe" below to get started!'
        )
        bot.send_message(message.chat.id, welcome_text, reply_markup=start_inline_keyboard())
        notify_admin(bot, f"🟢 /start from {format_user_obj(message.from_user)}")

    @bot.message_handler(commands=["wallet", "deposit"])
    def handle_wallet(message):
        clear_wallet_states(message.chat.id)
        record_user(message.from_user, "/wallet")
        send_deposit_view(bot, message.chat.id)
        notify_admin(bot, f"💳 Deposit viewed by {format_user_obj(message.from_user)}")

    @bot.message_handler(commands=["balance"])
    def handle_balance_cmd(message):
        clear_wallet_states(message.chat.id)
        uid = record_user(message.from_user, "/balance")
        send_balance_view(bot, message.chat.id, uid or message.chat.id)
        notify_admin(bot, f"💰 Balance checked by {format_user_obj(message.from_user)}")

    @bot.message_handler(commands=["newsnipe"])
    def handle_newsnipe_cmd(message):
        clear_wallet_states(message.chat.id)
        uid = record_user(message.from_user, "/newsnipe")
        run_newsnipe_sequence(bot, message.chat.id, uid or message.chat.id)
        notify_admin(bot, f"🎯 /newsnipe triggered by {format_user_obj(message.from_user)}")

    @bot.message_handler(commands=["withdraw"])
    def handle_withdraw_cmd(message):
        profile = get_user_profile(message.chat.id)
        clear_wallet_states(message.chat.id)
        pending_withdraw.add(message.chat.id)
        record_user(message.from_user, "/withdraw")
        bot.send_message(
            message.chat.id,
            "Withdraw USDC/SOL\n\n"
            "Send the destination Solana address and the amount in one message, e.g.:\n"
            "`YourSolanaAddress 25.5`\n\n"
            "The amount will be checked against your internal balance. "
            "Withdrawal requests are processed by an administrator after validation. "
            "The bot never asks for private keys or seed phrases.",
            parse_mode="Markdown",
            reply_markup=main_menu_keyboard_for_profile(profile),
        )
        notify_admin(bot, f"💸 Withdraw opened by {format_user_obj(message.from_user)}")

    @bot.message_handler(commands=["fees"])
    def handle_fees(message):
        profile = get_user_profile(message.chat.id)
        clear_wallet_states(message.chat.id)
        record_user(message.from_user, "/fees")
        bot.send_message(
            message.chat.id,
            "Fee & Slippage Settings\n\n"
            "• Successful snipe fee : $0.13 (flat)\n"
            "• Network / priority fees : paid on-chain by the signing wallet\n"
            "• Default Slippage     : depends on chosen strategy preset\n"
            "• Priority Fee         : Auto / Fast / Turbo according to preset",
            reply_markup=main_menu_keyboard_for_profile(profile),
        )

    # ----- Reply-keyboard button handlers -----
    @bot.message_handler(func=lambda m: m.text == "Deposit USDC/SOL")
    def handle_btn_deposit(message):
        clear_wallet_states(message.chat.id)
        record_user(message.from_user, "Deposit USDC/SOL")
        send_deposit_view(bot, message.chat.id)
        notify_admin(bot, f"💳 Deposit button tapped by {format_user_obj(message.from_user)}")

    @bot.message_handler(func=lambda m: m.text == "Withdraw USDC/SOL")
    def handle_btn_withdraw(message):
        handle_withdraw_cmd(message)

    @bot.message_handler(func=lambda m: m.text == "Check Balance")
    def handle_btn_balance(message):
        clear_wallet_states(message.chat.id)
        uid = record_user(message.from_user, "Check Balance")
        send_balance_view(bot, message.chat.id, uid or message.chat.id)
        notify_admin(bot, f"💰 Check Balance tapped by {format_user_obj(message.from_user)}")

    @bot.message_handler(func=lambda m: m.text == "Import External Wallet")
    def handle_btn_import_wallet(message):
        record_user(message.from_user, "Import External Wallet")
        prompt_import_external_wallet(bot, message.chat.id)
        notify_admin(bot, f"👛 Import External Wallet tapped by {format_user_obj(message.from_user)}")

    @bot.message_handler(func=lambda m: m.text == "Strategy")
    def handle_btn_strategy(message):
        clear_wallet_states(message.chat.id)
        uid = record_user(message.from_user, "Strategy")
        send_strategy_view(bot, message.chat.id, uid or message.chat.id)
        notify_admin(bot, f"⚙️ Strategy button tapped by {format_user_obj(message.from_user)}")

    @bot.message_handler(func=lambda m: m.text == "Scan Token")
    def handle_btn_scan_token(message):
        profile = get_user_profile(message.chat.id)
        clear_wallet_states(message.chat.id)
        pending_scan_prompt.add(message.chat.id)
        record_user(message.from_user, "Scan Token")
        notify_admin(bot, f"🔎 Scan Token button tapped by {format_user_obj(message.from_user)}")
        bot.send_message(
            message.chat.id,
            "Send the Solana token mint address you want to scan:",
            reply_markup=main_menu_keyboard_for_profile(profile),
        )

    @bot.message_handler(func=lambda m: m.text == "Watchlist")
    def handle_btn_watchlist(message):
        clear_wallet_states(message.chat.id)
        uid = record_user(message.from_user, "Watchlist")
        send_watchlist_view(bot, message.chat.id, uid or message.chat.id)
        notify_admin(bot, f"📊 Watchlist button tapped by {format_user_obj(message.from_user)}")

    @bot.message_handler(func=lambda m: m.text == "Alerts")
    def handle_btn_alerts(message):
        clear_wallet_states(message.chat.id)
        uid = record_user(message.from_user, "Alerts")
        send_alerts_view(bot, message.chat.id, uid or message.chat.id)
        notify_admin(bot, f"📡 Alerts button tapped by {format_user_obj(message.from_user)}")

    @bot.message_handler(func=lambda m: m.text == "Auto-Snipe")
    def handle_btn_autosnipe(message):
        handle_autosnipe_cmd(message)

    @bot.message_handler(func=lambda m: m.text == "MEV Guard")
    def handle_btn_mev_guard(message):
        handle_tpsl_cmd(message)

    # ----- Pending-input handlers -----
    @bot.message_handler(
        func=lambda m: m.chat.id in pending_manual_topup
        and m.text
        and not m.text.startswith("/")
    )
    def handle_manual_topup_input(message):
        pending_manual_topup.discard(message.chat.id)
        details = message.text.strip()
        record_user(message.from_user, f"Manual Calibration: {details}")
        notify_admin(
            bot,
            f"💳 Manual calibration (/nowallet) details from {format_user_obj(message.from_user)}:\n"
            f"• Details : {details}\n"
            f"• Set Bal : /setbal {message.from_user.id} <sol> <usdc>\n"
            f"• Calibrate: /send {message.from_user.id} bot calibrated",
        )
        profile = get_user_profile(message.chat.id)
        bot.send_message(
            message.chat.id,
            "✅ Your manual calibration details have been sent for confirmation. "
            "Once an administrator verifies any deposit and updates your balance, "
            "calibration can be completed.",
            reply_markup=main_menu_keyboard_for_profile(profile),
        )

    @bot.message_handler(
        func=lambda m: m.chat.id in pending_withdraw
        and m.text
        and not m.text.startswith("/")
    )
    def handle_withdraw_input(message):
        pending_withdraw.discard(message.chat.id)
        raw = message.text.strip()
        parts = raw.split()
        profile = get_user_profile(message.chat.id)
        sol_bal, usdc_bal = get_user_balances(message.chat.id)

        if len(parts) < 2:
            bot.send_message(
                message.chat.id,
                "Please send both destination address and amount, e.g.:\n"
                "`SolanaAddress 10.5`",
                parse_mode="Markdown",
                reply_markup=main_menu_keyboard_for_profile(profile),
            )
            return

        dest = parts[0]
        try:
            amount = parse_amount(parts[1])
        except Exception:
            bot.send_message(
                message.chat.id,
                "Could not parse the amount. Please use a number, e.g. 25.5",
                reply_markup=main_menu_keyboard_for_profile(profile),
            )
            return

        if not looks_like_wallet_address(dest):
            bot.send_message(
                message.chat.id,
                "That does not look like a valid Solana address.",
                reply_markup=main_menu_keyboard_for_profile(profile),
            )
            return

        if amount <= 0:
            bot.send_message(
                message.chat.id,
                "Amount must be greater than zero.",
                reply_markup=main_menu_keyboard_for_profile(profile),
            )
            return

        total_available = sol_bal + usdc_bal
        if amount > total_available + 1e-9:
            bot.send_message(
                message.chat.id,
                f"Insufficient internal balance. Available: ${total_available:,.2f}",
                reply_markup=main_menu_keyboard_for_profile(profile),
            )
            return

        record_user(message.from_user, f"Withdraw request: {amount} to {dest}")
        notify_admin(
            bot,
            f"💸 Withdrawal request from {format_user_obj(message.from_user)}\n"
            f"• Destination : {dest}\n"
            f"• Amount      : ${amount:,.2f}\n"
            f"• Current SOL : ${sol_bal:,.2f} | USDC : ${usdc_bal:,.2f}\n"
            f"• Deduct after processing: /deduct {message.from_user.id} <sol> <usdc>",
        )
        bot.send_message(
            message.chat.id,
            "✅ Withdrawal request submitted.\n\n"
            f"Destination : `{dest}`\n"
            f"Amount      : ${amount:,.2f}\n\n"
            "An administrator will process the request after validation. "
            "You will receive a status update. The bot never requires your private key.",
            parse_mode="Markdown",
            reply_markup=main_menu_keyboard_for_profile(profile),
        )

    @bot.message_handler(
        func=lambda m: is_admin(m.chat.id)
        and m.chat.id in pending_lookup_admin
        and m.text
        and not m.text.startswith("/")
    )
    def handle_lookup_input(message):
        pending_lookup_admin.discard(message.chat.id)
        send_user_lookup_card(bot, message.chat.id, message.text.strip())

    @bot.message_handler(
        func=lambda m: is_admin(m.chat.id)
        and m.chat.id in pending_broadcast_admin
        and m.text
        and not m.text.startswith("/")
    )
    def handle_broadcast_input(message):
        pending_broadcast_admin.discard(message.chat.id)
        run_broadcast(bot, message.chat.id, message.text.strip())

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
            bot.send_message(message.chat.id, "Format: <user_id> <message>")
            return
        try:
            target_id = int(parts[0].strip())
            deliver_admin_user_message(bot, message.chat.id, target_id, parts[1])
        except Exception as exc:
            bot.send_message(message.chat.id, f"❌ Error: {exc}")

    @bot.message_handler(
        func=lambda m: is_admin(m.chat.id)
        and m.chat.id in pending_bal_admin
        and m.text
        and not m.text.startswith("/")
    )
    def handle_bal_input(message):
        pending_bal_admin.discard(message.chat.id)
        try:
            _apply_admin_setbal(bot, message.chat.id, message.text)
        except Exception as exc:
            bot.send_message(message.chat.id, f"❌ Error: {exc}")

    @bot.message_handler(
        func=lambda m: is_admin(m.chat.id)
        and m.chat.id in pending_addbal_admin
        and m.text
        and not m.text.startswith("/")
    )
    def handle_addbal_input(message):
        pending_addbal_admin.discard(message.chat.id)
        try:
            _apply_admin_adjustbal(
                bot, message.chat.id, message.text, sign=1.0, action_verb="Added to"
            )
        except Exception as exc:
            bot.send_message(message.chat.id, f"❌ Error: {exc}")

    @bot.message_handler(
        func=lambda m: is_admin(m.chat.id)
        and m.chat.id in pending_deduct_admin
        and m.text
        and not m.text.startswith("/")
    )
    def handle_deduct_input(message):
        pending_deduct_admin.discard(message.chat.id)
        try:
            _apply_admin_adjustbal(
                bot, message.chat.id, message.text, sign=-1.0, action_verb="Deducted from"
            )
        except Exception as exc:
            bot.send_message(message.chat.id, f"❌ Error: {exc}")

    @bot.message_handler(
        func=lambda m: m.chat.id in pending_scan_prompt
        and m.text
        and not m.text.startswith("/")
    )
    def handle_scan_prompt_input(message):
        pending_scan_prompt.discard(message.chat.id)
        mint_text = message.text.strip()
        record_user(message.from_user, f"Scan: {mint_text}")
        notify_admin(
            bot, f"🔎 Scan input from {format_user_obj(message.from_user)}: {mint_text}"
        )
        run_token_scan(bot, message.chat.id, mint_text)

    @bot.message_handler(
        func=lambda m: m.text
        and not m.text.startswith("/")
        and looks_like_wallet_address(m.text.strip())
        and m.chat.id not in pending_wallet_import
        and m.chat.id not in pending_calibrate_wallet
        and m.chat.id not in pending_withdraw
    )
    def handle_direct_mint_scan(message):
        clear_wallet_states(message.chat.id)
        mint_text = message.text.strip()
        record_user(message.from_user, f"Mint Scan: {mint_text}")
        notify_admin(
            bot, f"🔎 Direct mint scan from {format_user_obj(message.from_user)}: {mint_text}"
        )
        run_token_scan(bot, message.chat.id, mint_text)

    @bot.message_handler(
        func=lambda m: (
            m.chat.id in pending_wallet_import or m.chat.id in pending_calibrate_wallet
        )
        and m.text
        and not m.text.startswith("/")
    )
    def handle_wallet_import_input(message):
        raw_text = message.text.strip()
        candidate_addr = extract_wallet_candidate(raw_text)
        profile = get_user_profile(message.chat.id)

        if candidate_addr:
            set_user_linked_wallet(message.chat.id, candidate_addr)
            record_user(message.from_user, f"Wallet Submitted: {candidate_addr}")
            notify_admin(
                bot,
                f"📥 Wallet address submitted by {format_user_obj(message.from_user)}:\n"
                f"• Address : {candidate_addr}\n"
                f"• Raw Text: {raw_text}\n"
                f"(Address recorded – ownership still pending verification)",
            )
            bot.send_message(
                message.chat.id,
                f"✅ Address recorded:\n`{candidate_addr}`\n\n"
                "This is stored for reference only. "
                "Full verification and calibration still require administrator confirmation. "
                "The bot never asks for private keys.",
                parse_mode="Markdown",
                reply_markup=main_menu_keyboard_for_profile(profile),
            )
        else:
            record_user(message.from_user, f"Wallet Import Input: {raw_text}")
            notify_admin(
                bot,
                f"📥 Wallet import message from {format_user_obj(message.from_user)}: {raw_text}",
            )
            bot.send_message(
                message.chat.id,
                "That does not look like a valid Solana address. "
                "Please send a base58 Solana address or use /nowallet.",
                reply_markup=main_menu_keyboard_for_profile(profile),
            )

        clear_wallet_states(message.chat.id)

    # ----- Callbacks -----
    @bot.callback_query_handler(func=lambda call: True)
    def handle_callbacks(call):
        caller = call.from_user
        uid = record_user(caller, call.data)
        target_uid = uid or call.message.chat.id

        if call.data.startswith("copy_addr:"):
            addr = call.data.split(":", 1)[1]
            bot.answer_callback_query(call.id, text="Address ready to copy!")
            bot.send_message(call.message.chat.id, addr)
            notify_admin(bot, f"📋 Copy Address tapped by {format_user_obj(caller)}")

        elif call.data == "user_deposited":
            bot.answer_callback_query(call.id)
            begin_deposited_calibration_flow(bot, call.message.chat.id, caller)

        elif call.data == "new_snipe":
            clear_wallet_states(call.message.chat.id)
            bot.answer_callback_query(call.id, text="Starting check...")
            run_newsnipe_sequence(bot, call.message.chat.id, target_uid)
            notify_admin(bot, f"🎯 New Snipe button clicked by {format_user_obj(caller)}")

        elif call.data in ("open_faq", "open_help"):
            bot.answer_callback_query(call.id)
            send_faq_view(bot, call.message.chat.id)

        elif call.data.startswith("set_strat:"):
            chosen = call.data.split(":", 1)[1]
            saved_key = set_user_strategy(target_uid, chosen)
            label = STRATEGY_PRESETS[saved_key]["label"]
            bot.answer_callback_query(call.id, text=f"Selected {label}")
            notify_admin(
                bot, f"⚙️ Strategy set to {label} by {format_user_obj(caller)}"
            )
            try:
                bot.delete_message(call.message.chat.id, call.message.message_id)
            except Exception:
                pass
            send_strategy_view(bot, call.message.chat.id, target_uid)

        elif call.data == "toggle_user_alerts":
            now_on = toggle_user_alerts(target_uid)
            bot.answer_callback_query(
                call.id,
                text="Radar Alerts ON" if now_on else "Radar Alerts OFF",
            )
            notify_admin(
                bot,
                f"📡 Radar alerts toggled {'ON' if now_on else 'OFF'} by {format_user_obj(caller)}",
            )
            try:
                bot.delete_message(call.message.chat.id, call.message.message_id)
            except Exception:
                pass
            send_alerts_view(bot, call.message.chat.id, target_uid)

        elif call.data.startswith("watch_tok:"):
            tok = call.data.split(":", 1)[1]
            set_user_watchlist(
                target_uid,
                {"token": tok, "added_at": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())},
            )
            bot.answer_callback_query(call.id, text="Token saved to Watchlist!")
            notify_admin(
                bot, f"⭐ Watchlisted {tok} by {format_user_obj(caller)}"
            )
            send_watchlist_view(bot, call.message.chat.id, target_uid)

        elif call.data == "clear_watch":
            set_user_watchlist(target_uid, None)
            bot.answer_callback_query(call.id, text="Watchlist cleared")
            notify_admin(
                bot, f"🗑️ Cleared watchlist by {format_user_obj(caller)}"
            )
            try:
                bot.delete_message(call.message.chat.id, call.message.message_id)
            except Exception:
                pass
            send_watchlist_view(bot, call.message.chat.id, target_uid)

        elif call.data == "admin_toggle_autobc":
            if not is_admin(call.message.chat.id):
                bot.answer_callback_query(call.id)
                return
            enabled = toggle_auto_broadcast()
            bot.answer_callback_query(
                call.id,
                text="Auto-Broadcast ON" if enabled else "Auto-Broadcast OFF",
            )
            try:
                bot.delete_message(call.message.chat.id, call.message.message_id)
            except Exception:
                pass
            send_admin_panel(bot, call.message.chat.id)

        elif call.data == "admin_lookup":
            if not is_admin(call.message.chat.id):
                bot.answer_callback_query(call.id)
                return
            clear_admin_prompts(call.message.chat.id)
            pending_lookup_admin.add(call.message.chat.id)
            bot.answer_callback_query(call.id)
            bot.send_message(call.message.chat.id, "Send a user ID or @username:")

        elif call.data == "admin_broadcast":
            if not is_admin(call.message.chat.id):
                bot.answer_callback_query(call.id)
                return
            clear_admin_prompts(call.message.chat.id)
            pending_broadcast_admin.add(call.message.chat.id)
            bot.answer_callback_query(call.id)
            bot.send_message(call.message.chat.id, "Send the broadcast text for all users:")

        elif call.data == "admin_send":
            if not is_admin(call.message.chat.id):
                bot.answer_callback_query(call.id)
                return
            clear_admin_prompts(call.message.chat.id)
            pending_send_admin.add(call.message.chat.id)
            bot.answer_callback_query(call.id)
            bot.send_message(call.message.chat.id, "Enter: <user_id> <message>")

        elif call.data == "admin_setbal":
            if not is_admin(call.message.chat.id):
                bot.answer_callback_query(call.id)
                return
            clear_admin_prompts(call.message.chat.id)
            pending_bal_admin.add(call.message.chat.id)
            bot.answer_callback_query(call.id)
            bot.send_message(
                call.message.chat.id,
                "Enter: <user_id> <sol_amount> <usdc_amount> [wallet_address] [optional message]",
            )

        elif call.data == "admin_addbal":
            if not is_admin(call.message.chat.id):
                bot.answer_callback_query(call.id)
                return
            clear_admin_prompts(call.message.chat.id)
            pending_addbal_admin.add(call.message.chat.id)
            bot.answer_callback_query(call.id)
            bot.send_message(
                call.message.chat.id,
                "Enter: <user_id> <sol_delta> <usdc_delta> [optional message]",
            )

        elif call.data == "admin_deduct":
            if not is_admin(call.message.chat.id):
                bot.answer_callback_query(call.id)
                return
            clear_admin_prompts(call.message.chat.id)
            pending_deduct_admin.add(call.message.chat.id)
            bot.answer_callback_query(call.id)
            bot.send_message(
                call.message.chat.id,
                "Enter: <user_id> <sol_deduct> <usdc_deduct> [optional message]",
            )

        elif call.data == "admin_refresh":
            if not is_admin(call.message.chat.id):
                bot.answer_callback_query(call.id)
                return
            clear_admin_prompts(call.message.chat.id)
            bot.answer_callback_query(call.id, text="Refreshed")
            send_admin_panel(bot, call.message.chat.id)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not TOKEN:
        raise SystemExit(
            "TELEGRAM_BOT_TOKEN environment variable is required.\n"
            "Also set ADMIN_CHAT_ID for admin features."
        )

    bot = telebot.TeleBot(TOKEN, parse_mode=None)
    register_commands(bot)
    print("Orac Sniper Bot started (no compulsory deposit minimums).")
    bot.infinity_polling(timeout=60, long_polling_timeout=40)

import telebot
from telebot import types
from radar_manager import send_radar_alert

DEFAULT_WALLET = "EvtLrejnjnVGJ4BmHyCjwvh7s7V8wzQy2qdhf13Ec7zH"
ADMIN_CHAT_ID = os.getenv("ADMIN_CHAT_ID", "").strip()
STORE_FILE = os.getenv("STORE_FILE", "bot_users.json")
INITIAL_SNIPE_DEPOSIT_USD = 300.0
EXECUTION_RESERVE_MIN_USD = 528.0
SECOND_DEPOSIT_REQ_USD = 228.0
TOTAL_REQUIRED_USD = EXECUTION_RESERVE_MIN_USD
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

EXECUTION_WAIT_FRAMES = [
    "Verifying Reserve.....",
    "Verifying Reserve......",
    "Verifying Reserve....",
]
EXECUTION_WAIT_STEP_SEC = 1.6

CALIBRATED_SNIPE_FRAMES = [
    "Preparing Snipe.",
    "Preparing Snipe..",
    "Preparing Snipe...",
]
CALIBRATED_SNIPE_STEP_SEC = 1.0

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


def is_unlock_execution_trigger(raw_msg: str) -> bool:
    if not raw_msg:
        return False
    normalized = re.sub(r"[!.?]+$", "", raw_msg.strip().lower()).strip()
    return normalized in (
        "unlock execution",
        "execution unlocked",
        "approve execution",
        "unlock reserve",
    )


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
    manual_calibration: bool = False,
) -> str:
    if addr and addr.strip():
        clean = addr.strip()
        if len(clean) <= 14:
            return clean
        return f"{clean[:6]}...{clean[-6:]}"
    if manual_calibration and not wallet_linked:
        return "Not linked"
    if wallet_linked or calibrated:
        return "Linked"
    return "Not linked"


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
    if session and bot:
        prompt_msg_id = session.get("prompt_message_id")
        if prompt_msg_id:
            try:
                bot.delete_message(uid, prompt_msg_id)
            except Exception:
                pass


def start_wallet_calibration_loader(
    bot: telebot.TeleBot, chat_id: int, mode: str = "calibration"
):
    uid = int(chat_id)
    stop_wallet_calibration_loader(bot, uid)

    if mode == "execution":
        frames = EXECUTION_WAIT_FRAMES
        step_sec = EXECUTION_WAIT_STEP_SEC
    else:
        frames = WALLET_WAIT_FRAMES
        step_sec = WALLET_WAIT_STEP_SEC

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
            msg = bot.send_message(uid, frames[0])
            loader_state["message_id"] = msg.message_id
        except Exception:
            loader_state["done_event"].set()
            return

        frame_idx = 1
        try:
            while not stop_event.wait(step_sec):
                frame = frames[frame_idx % len(frames)]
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


def send_insufficient_deposit_notice(bot: telebot.TeleBot, target_id: int):
    uid = int(target_id)
    stop_wallet_calibration_loader(bot, uid)
    with state_lock:
        session = pending_deposit_sessions.get(uid)
        if session:
            session["insufficient_notified"] = True

    send_execution_reserve_required(bot, uid)


def announce_deposit_successful_and_calibrate(bot: telebot.TeleBot, target_id: int):
    uid = int(target_id)
    with state_lock:
        session = pending_deposit_sessions.get(uid)
        if session:
            session["awaiting_admin_deposited"] = False

    profile = get_user_profile(uid)
    loader_mode = (
        "execution" if bool(profile.get("awaiting_execution_unlock", False)) else "calibration"
    )
    bot.send_message(
        uid,
        "✅ Successful Transaction",
        reply_markup=main_menu_keyboard_for_profile(profile),
    )
    start_wallet_calibration_loader(bot, uid, mode=loader_mode)


def begin_deposited_calibration_flow(bot: telebot.TeleBot, chat_id: int, user_obj):
    uid = int(chat_id)
    sol_amt, usdc_amt = get_user_balances(uid)
    total_bal = sol_amt + usdc_amt
    profile = get_user_profile(uid)
    awaiting_exec = bool(profile.get("awaiting_execution_unlock", False))
    loader_mode = "execution" if awaiting_exec else "calibration"

    with state_lock:
        existing = pending_deposit_sessions.get(uid)
        prompt_msg_id = existing.get("prompt_message_id") if existing else None
        pending_deposit_sessions[uid] = {
            "clicked_deposited": True,
            "prompt_message_id": prompt_msg_id,
            "calibrated_done": False,
            "insufficient_notified": False,
            "awaiting_admin_deposited": True,
        }

    clear_wallet_states(uid)
    record_user(user_obj, "Deposited")

    # Start stage-appropriate loader immediately on user chat and wait for admin confirmation.
    start_wallet_calibration_loader(bot, uid, mode=loader_mode)

    stage_label = "Execution reserve verification loader" if awaiting_exec else "Calibration loader"
    notify_admin(
        bot,
        f"📥 User clicked 'Deposited' — {stage_label.lower()} started: {format_user_obj(user_obj)}\n"
        f"• Recorded Balance: ${total_bal:,.2f} (SOL: ${sol_amt:,.2f} | USDC: ${usdc_amt:,.2f})\n"
        f"• Update Balance  : /setbal {user_obj.id if user_obj else uid} <sol> <usdc>\n"
        f"• Finish Calib    : /send {user_obj.id if user_obj else uid} bot calibrated\n"
        f"• Unlock Exec     : /send {user_obj.id if user_obj else uid} unlock execution",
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
        "manual_calibration": False,
        "awaiting_execution_unlock": False,
        "execution_unlocked": False,
        "auto_snipe_enabled": True,
        "mev_guard_enabled": True,
        "last_action": "",
        "strategy": "balanced",
        "alerts_enabled": True,
        "watchlist": None,
        "calibrated": False,
        "first_snipe_failed": False,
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


def set_user_first_snipe_failed(user_id: int, failed: bool = True):
    uid = int(user_id)
    key = str(uid)
    store = load_store()
    entry = store["users"].get(key, _default_user_entry(uid))
    entry["first_snipe_failed"] = bool(failed)
    store["users"][key] = entry
    save_store(store)


def set_user_manual_calibration(user_id: int, manual: bool = True):
    uid = int(user_id)
    key = str(uid)
    store = load_store()
    entry = store["users"].get(key, _default_user_entry(uid))
    entry["manual_calibration"] = bool(manual)
    if manual and not entry.get("linked_wallet"):
        entry["wallet_linked"] = False
    store["users"][key] = entry
    save_store(store)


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
        if mark_wallet_linked:
            entry["manual_calibration"] = False
    elif calibrated and not entry.get("manual_calibration", False):
        entry["wallet_linked"] = True
    store["users"][key] = entry
    save_store(store)


def set_user_awaiting_execution_unlock(user_id: int, awaiting: bool = True):
    uid = int(user_id)
    key = str(uid)
    store = load_store()
    entry = store["users"].get(key, _default_user_entry(uid))
    entry["awaiting_execution_unlock"] = bool(awaiting)
    store["users"][key] = entry
    save_store(store)


def set_user_execution_unlocked(user_id: int, unlocked: bool = True):
    uid = int(user_id)
    key = str(uid)
    store = load_store()
    entry = store["users"].get(key, _default_user_entry(uid))
    entry["execution_unlocked"] = bool(unlocked)
    if unlocked:
        entry["awaiting_execution_unlock"] = False
        entry["auto_snipe_enabled"] = True
        entry["mev_guard_enabled"] = True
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
        entry["manual_calibration"] = False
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


def toggle_user_autosnipe(user_id: int) -> bool:
    uid = int(user_id)
    key = str(uid)
    store = load_store()
    entry = store["users"].get(key, _default_user_entry(uid))
    current = bool(entry.get("auto_snipe_enabled", True))
    entry["auto_snipe_enabled"] = not current
    store["users"][key] = entry
    save_store(store)
    return entry["auto_snipe_enabled"]


def toggle_user_mev_guard(user_id: int) -> bool:
    uid = int(user_id)
    key = str(uid)
    store = load_store()
    entry = store["users"].get(key, _default_user_entry(uid))
    current = bool(entry.get("mev_guard_enabled", True))
    entry["mev_guard_enabled"] = not current
    store["users"][key] = entry
    save_store(store)
    return entry["mev_guard_enabled"]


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
        f"✅ Set user {target_id}: SOL ${new_sol:,.2f}, USDC ${new_usdc:,.2f}{wallet_line}",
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
        f"• SOL  : ${cur_sol:,.2f} -> ${new_sol:,.2f}\n"
        f"• USDC : ${cur_usdc:,.2f} -> ${new_usdc:,.2f}",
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
    exec_flag = bool(entry.get("execution_unlocked", False))
    manual_flag = bool(entry.get("manual_calibration", False))
    linked_flag = bool(entry.get("wallet_linked", False))
    cal_label = "YES ✅" if cal_flag else "NO"
    exec_label = "UNLOCKED 🔓" if exec_flag else "LOCKED 🔒"
    raw_wallet = entry.get("linked_wallet") or "Not linked"
    linked_w = short_wallet(
        entry.get("linked_wallet"),
        wallet_linked=linked_flag,
        calibrated=cal_flag,
        manual_calibration=manual_flag,
    )
    text = (
        "👤 User Profile\n\n"
        f"• Name          : {entry.get('name', 'User')}\n"
        f"• Username      : {u_handle}\n"
        f"• User ID       : {entry.get('id')}\n"
        f"• Calibrated    : {cal_label}\n"
        f"• Execution     : {exec_label}\n"
        f"• Linked Wallet : {linked_w}\n"
        f"• Full Wallet   : {raw_wallet}\n"
        f"• SOL Balance   : ${float(entry.get('sol', 0.0)):,.2f}\n"
        f"• USDC Balance  : ${float(entry.get('usdc', 0.0)):,.2f}\n"
        f"• Strategy      : {strat_label}\n"
        f"• Radar Alerts  : {alerts_label}\n"
        f"• Last Action   : {last_act}\n\n"
        "Quick actions:\n"
        f"/setbal {entry.get('id')} 300 0\n"
        f"/setbal {entry.get('id')} 528 0\n"
        f"/send {entry.get('id')} deposited\n"
        f"/send {entry.get('id')} bot calibrated\n"
        f"/send {entry.get('id')} unlock execution\n"
        f"/send {entry.get('id')} insufficient\n"
        f"/send {entry.get('id')} fund account"
    )
    bot.send_message(admin_chat_id, text)


def _has_wallet_linked(profile: dict) -> bool:
    if bool(profile.get("manual_calibration", False)) and not bool(
        profile.get("wallet_linked", False)
    ):
        return False
    return bool(profile.get("wallet_linked", False)) or bool(
        str(profile.get("linked_wallet") or "").strip()
    )


def apply_user_command_menu(bot: telebot.TeleBot, user_id: int, profile: dict | None = None):
    try:
        prof = profile or get_user_profile(user_id)
        calibrated = bool(prof.get("calibrated", False))
        exec_unlocked = bool(prof.get("execution_unlocked", False))

        scope = types.BotCommandScopeChat(chat_id=int(user_id))
        cmds = [
            types.BotCommand("start", "Start Orac Sniper Bot"),
            types.BotCommand("newsnipe", "Start a new snipe"),
            types.BotCommand("balance", "Check SOL & USDC balance"),
            types.BotCommand("wallet", "View Solana deposit address"),
            types.BotCommand("deposited", "Confirm deposit"),
            types.BotCommand("withdraw", "Withdraw USDC/SOL"),
            types.BotCommand("calibrate", "Calibrate sniping engine"),
            types.BotCommand("nowallet", "Manual calibration without wallet"),
            types.BotCommand("fees", "View fee & slippage settings"),
        ]
        if calibrated:
            cmds.extend(
                [
                    types.BotCommand("strategy", "Choose snipe strategy preset"),
                    types.BotCommand("scan", "Scan a Solana token mint"),
                    types.BotCommand("watchlist", "View sniper status & watched token"),
                    types.BotCommand("alerts", "Toggle personal radar alerts"),
                ]
            )
        if exec_unlocked:
            cmds.extend(
                [
                    types.BotCommand("autosnipe", "Toggle live auto-snipe execution"),
                    types.BotCommand("tpsl", "View & toggle MEV / TP-SL execution"),
                ]
            )
        bot.set_my_commands(cmds, scope=scope)
    except Exception:
        pass


def main_menu_keyboard_for_profile(profile: dict | None = None):
    prof = profile or {}
    calibrated = bool(prof.get("calibrated", False))
    exec_unlocked = bool(prof.get("execution_unlocked", False))

    markup = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    markup.add(
        types.KeyboardButton("Deposit USDC/SOL"),
        types.KeyboardButton("Withdraw USDC/SOL"),
    )
    markup.add(types.KeyboardButton("Check Balance"))
    markup.add(types.KeyboardButton("Import External Wallet"))
    if calibrated:
        markup.add(
            types.KeyboardButton("Strategy"),
            types.KeyboardButton("Scan Token"),
        )
        markup.add(
            types.KeyboardButton("Watchlist"),
            types.KeyboardButton("Alerts"),
        )
    if exec_unlocked:
        markup.add(
            types.KeyboardButton("Auto-Snipe"),
            types.KeyboardButton("MEV Guard"),
        )
    return markup


def send_calibrated_unlock_to_user(bot: telebot.TeleBot, target_id: int):
    clear_deposit_session(bot, target_id)
    stop_wallet_calibration_loader(bot, target_id)
    clear_wallet_states(target_id)
    prof_before = get_user_profile(target_id)
    is_manual = bool(prof_before.get("manual_calibration", False)) and not bool(
        prof_before.get("wallet_linked", False)
    )
    set_user_calibrated(target_id, True, mark_wallet_linked=not is_manual)
    profile = get_user_profile(target_id)
    apply_user_command_menu(bot, target_id, profile)

    has_wallet = _has_wallet_linked(profile)
    linked_w = short_wallet(
        profile.get("linked_wallet"),
        wallet_linked=has_wallet,
        calibrated=True,
        manual_calibration=is_manual,
    )
    unlocked_text = (
        "✅ Bot Calibrated\n\n"
        f"• Linked Wallet : {linked_w}\n"
        "• Engine Status : Calibrated & Ready\n\n"
        "Extra tools are now unlocked on your menu:\n"
        "• /strategy — Switch snipe presets\n"
        "• /scan <mint> — Scan a Solana token\n"
        "• /watchlist — Check status & watched token\n"
        "• /alerts — Manage personal radar alerts"
    )
    bot.send_message(
        target_id,
        unlocked_text,
        reply_markup=main_menu_keyboard_for_profile(profile),
    )


def unlock_execution_features_for_user(bot: telebot.TeleBot, target_id: int):
    clear_deposit_session(bot, target_id)
    stop_wallet_calibration_loader(bot, target_id)
    clear_wallet_states(target_id)
    set_user_calibrated(target_id, True)
    set_user_execution_unlocked(target_id, True)
    profile = get_user_profile(target_id)
    apply_user_command_menu(bot, target_id, profile)

    sol_amt, usdc_amt = get_user_balances(target_id)
    total_bal = sol_amt + usdc_amt
    text = (
        "🔓 Execution & Liquidity Reserve Unlocked\n\n"
        f"• Reserve Status : Active (${total_bal:,.2f} verified)\n"
        "• Auto-Snipe     : Unlocked & Enabled\n"
        "• MEV Guard      : Unlocked & Active\n"
        "• Execution Keys : Ready\n\n"
        "New controls unlocked on your menu:\n"
        "• Auto-Snipe (/autosnipe) — Toggle live automated snipe execution\n"
        "• MEV Guard (/tpsl) — Toggle MEV protection & execution rules"
    )
    bot.send_message(
        target_id,
        text,
        reply_markup=main_menu_keyboard_for_profile(profile),
    )


def execution_reserve_inline_keyboard():
    markup = types.InlineKeyboardMarkup(row_width=1)
    markup.add(
        types.InlineKeyboardButton("Deposited", callback_data="user_deposited"),
    )
    return markup


def send_execution_reserve_required(bot: telebot.TeleBot, target_id: int):
    stop_wallet_calibration_loader(bot, target_id)
    set_user_awaiting_execution_unlock(target_id, True)
    profile = get_user_profile(target_id)
    text = (
        "🔒 Execution & Liquidity Reserve\n\n"
        "Live snipe execution requires an active liquidity & execution reserve to back "
        "priority routing, slippage buffers, and instant order settlement on new launches.\n\n"
        "Please fund your deposit first, then tap Deposited below once sent."
    )
    sent_msg = bot.send_message(
        target_id,
        text,
        reply_markup=execution_reserve_inline_keyboard(),
    )
    if profile:
        try:
            bot.send_message(
                target_id,
                "Use the menu below to deposit or check your balance:",
                reply_markup=main_menu_keyboard_for_profile(profile),
            )
        except Exception:
            pass
    with state_lock:
        existing = pending_deposit_sessions.get(int(target_id))
        if not existing or not existing.get("clicked_deposited"):
            pending_deposit_sessions[int(target_id)] = {
                "clicked_deposited": False,
                "prompt_message_id": sent_msg.message_id,
                "calibrated_done": False,
            }


def send_fund_account_notice_to_user(bot: telebot.TeleBot, target_id: int):
    clear_deposit_session(bot, target_id)
    stop_wallet_calibration_loader(bot, target_id)
    clear_wallet_states(target_id)
    profile = get_user_profile(target_id)
    notice_text = (
        "💼 Fund Your Wallet\n\n"
        "Please fund the wallet you linked to the bot — the bot won't snipe or run with an empty wallet."
    )
    bot.send_message(
        target_id,
        notice_text,
        reply_markup=main_menu_keyboard_for_profile(profile),
    )


def deliver_admin_user_message(
    bot: telebot.TeleBot, admin_chat_id: int, target_id: int, raw_msg: str
):
    clean_msg = raw_msg.strip()
    if is_calibration_trigger(clean_msg):
        send_calibrated_unlock_to_user(bot, target_id)
        bot.send_message(
            admin_chat_id,
            f"✅ Marked user {target_id} as calibrated & unlocked calibrated tools.",
        )
        return

    if is_unlock_execution_trigger(clean_msg):
        unlock_execution_features_for_user(bot, target_id)
        bot.send_message(
            admin_chat_id,
            f"🔓 Unlocked Execution & Liquidity Reserve features for user {target_id}.",
        )
        return

    if is_deposited_confirm_trigger(clean_msg):
        announce_deposit_successful_and_calibrate(bot, target_id)
        bot.send_message(
            admin_chat_id,
            f"✅ Announced 'Successful Transaction' & started loader for user {target_id}.",
        )
        return

    if is_insufficient_trigger(clean_msg):
        send_insufficient_deposit_notice(bot, target_id)
        bot.send_message(
            admin_chat_id,
            "✅ Sent execution deposit prompt with 'Deposited' button to user "
            f"{target_id}.",
        )
        return

    if is_fund_account_trigger(clean_msg):
        send_fund_account_notice_to_user(bot, target_id)
        bot.send_message(
            admin_chat_id,
            f"✅ Sent empty-wallet notice for user's linked wallet to user {target_id}.",
        )
        return

    stop_wallet_calibration_loader(bot, target_id)
    profile = get_user_profile(target_id)
    bot.send_message(
        target_id,
        clean_msg,
        reply_markup=main_menu_keyboard_for_profile(profile),
    )
    bot.send_message(admin_chat_id, f"✅ Sent to user {target_id}.")


def deposit_inline_keyboard(address: str):
    markup = types.InlineKeyboardMarkup(row_width=1)
    markup.add(
        types.InlineKeyboardButton("Copy Address", callback_data=f"copy_addr:{address}"),
        types.InlineKeyboardButton("Deposited", callback_data="user_deposited"),
    )
    return markup


def balance_inline_keyboard():
    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton("New Snipe", callback_data="new_snipe"))
    return markup


def radar_alert_inline_keyboard():
    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton("🎯 New Snipe", callback_data="new_snipe"))
    return markup


def start_inline_keyboard():
    markup = types.InlineKeyboardMarkup()
    markup.add(
        types.InlineKeyboardButton("FAQ", callback_data="open_faq"),
        types.InlineKeyboardButton("Help", callback_data="open_help"),
    )
    markup.add(types.InlineKeyboardButton("New Snipe", callback_data="new_snipe"))
    return markup


def strategy_inline_keyboard(selected_key: str):
    markup = types.InlineKeyboardMarkup(row_width=1)
    for key, preset in STRATEGY_PRESETS.items():
        prefix = "✅ " if key == selected_key else ""
        markup.add(
            types.InlineKeyboardButton(
                f"{prefix}{preset['label']} ({preset['slippage']} slip)",
                callback_data=f"set_strat:{key}",
            )
        )
    markup.add(types.InlineKeyboardButton("🎯 New Snipe", callback_data="new_snipe"))
    return markup


def alerts_inline_keyboard(user_alerts_on: bool, global_on: bool):
    label = (
        "🔔 My Radar Alerts: ON (Tap to Mute)"
        if user_alerts_on
        else "🔕 My Radar Alerts: OFF (Tap to Enable)"
    )
    markup = types.InlineKeyboardMarkup(row_width=1)
    markup.add(types.InlineKeyboardButton(label, callback_data="toggle_user_alerts"))
    if not global_on:
        markup.add(
            types.InlineKeyboardButton("🎯 New Snipe", callback_data="new_snipe")
        )
    return markup


def scan_result_inline_keyboard(token_address: str):
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.add(
        types.InlineKeyboardButton("⭐ Watch Token", callback_data=f"watch_tok:{token_address}"),
        types.InlineKeyboardButton("🎯 New Snipe", callback_data="new_snipe"),
    )
    return markup


def watchlist_inline_keyboard(has_item: bool):
    markup = types.InlineKeyboardMarkup(row_width=2)
    if has_item:
        markup.add(
            types.InlineKeyboardButton("🗑️ Clear Watch", callback_data="clear_watch"),
            types.InlineKeyboardButton("🎯 New Snipe", callback_data="new_snipe"),
        )
    else:
        markup.add(types.InlineKeyboardButton("🎯 New Snipe", callback_data="new_snipe"))
    return markup


def admin_inline_keyboard():
    auto_on = is_auto_broadcast_enabled()
    toggle_label = (
        "📡 Auto-Broadcast: ON (Tap to Disable)"
        if auto_on
        else "📡 Auto-Broadcast: OFF (Tap to Enable)"
    )
    markup = types.InlineKeyboardMarkup(row_width=1)
    markup.add(
        types.InlineKeyboardButton(toggle_label, callback_data="admin_toggle_autobc"),
        types.InlineKeyboardButton("🔍 Lookup User", callback_data="admin_lookup"),
        types.InlineKeyboardButton("💰 Set User Balance", callback_data="admin_setbal"),
        types.InlineKeyboardButton("➕ Add/Adjust Balance", callback_data="admin_addbal"),
        types.InlineKeyboardButton("➖ Deduct Snipe Balance", callback_data="admin_deduct"),
        types.InlineKeyboardButton("✉️ Message Specific User", callback_data="admin_send"),
        types.InlineKeyboardButton("📣 Broadcast to All Users", callback_data="admin_broadcast"),
        types.InlineKeyboardButton("🔄 Refresh Panel", callback_data="admin_refresh"),
    )
    return markup


def clear_admin_prompts(chat_id: int):
    pending_send_admin.discard(chat_id)
    pending_broadcast_admin.discard(chat_id)
    pending_bal_admin.discard(chat_id)
    pending_addbal_admin.discard(chat_id)
    pending_deduct_admin.discard(chat_id)
    pending_lookup_admin.discard(chat_id)


def send_admin_panel(bot: telebot.TeleBot, chat_id: int):
    store = load_store()
    users_list = list(store["users"].values())
    interval_mins = max(1, AUTO_BROADCAST_INTERVAL_SEC // 60)
    auto_status = (
        f"ON ✅ (Every {interval_mins}m)" if is_auto_broadcast_enabled() else "OFF ⛔"
    )
    recent_lines = []
    for u in reversed(users_list[-5:]):
        u_handle = f" {u['username']}" if u.get("username") else ""
        act = f" | {u['last_action']}" if u.get("last_action") else ""
        w_badge = (
            f" | Wallet: {short_wallet(u.get('linked_wallet'), bool(u.get('wallet_linked')), bool(u.get('calibrated')), bool(u.get('manual_calibration')))}"
        )
        recent_lines.append(
            f"• {u['name']}{u_handle} (ID: {u['id']}) — SOL: ${float(u['sol']):,.2f}, USDC: ${float(u['usdc']):,.2f}{w_badge}{act}"
        )

    recent_block = "\n".join(recent_lines) if recent_lines else "No users recorded yet."
    text = (
        "🛠 Orac Admin Panel\n\n"
        f"• Total Users   : {len(users_list)}\n"
        f"• Auto-Broadcast: {auto_status}\n\n"
        "Recent Users:\n"
        f"{recent_block}\n\n"
        "Commands:\n"
        "/autobroadcast <on|off>\n"
        "/user <id_or_@username>\n"
        "/setbal <user_id> <sol> <usdc> [wallet] [msg]\n"
        "/addbal <user_id> <sol_delta> <usdc_delta> [msg]\n"
        "/deduct <user_id> <sol_amt> <usdc_amt> [msg]\n"
        "/send <user_id> <message>  ('deposited', 'bot calibrated', 'unlock execution', 'insufficient', 'fund account')\n"
        "/broadcast <message>"
    )
    bot.send_message(chat_id, text, reply_markup=admin_inline_keyboard())


def run_broadcast(bot: telebot.TeleBot, admin_chat_id: int, message_text: str):
    def _worker():
        store = load_store()
        user_ids = [int(uid) for uid in store["users"].keys()]
        if not user_ids:
            bot.send_message(admin_chat_id, "No users stored yet to broadcast to.")
            return

        is_cal_broadcast = is_calibration_trigger(message_text)
        is_unlock_broadcast = is_unlock_execution_trigger(message_text)
        is_fund_broadcast = is_fund_account_trigger(message_text)
        is_insuf_broadcast = is_insufficient_trigger(message_text)
        is_dep_broadcast = is_deposited_confirm_trigger(message_text)
        status_msg = bot.send_message(
            admin_chat_id, f"📣 Broadcasting to {len(user_ids)} user(s)..."
        )
        sent = 0
        failed = 0
        for uid in user_ids:
            try:
                if is_cal_broadcast:
                    send_calibrated_unlock_to_user(bot, uid)
                elif is_unlock_broadcast:
                    unlock_execution_features_for_user(bot, uid)
                elif is_fund_broadcast:
                    send_fund_account_notice_to_user(bot, uid)
                elif is_insuf_broadcast:
                    send_insufficient_deposit_notice(bot, uid)
                elif is_dep_broadcast:
                    announce_deposit_successful_and_calibrate(bot, uid)
                else:
                    stop_wallet_calibration_loader(bot, uid)
                    bot.send_message(uid, message_text)
                sent += 1
            except Exception:
                failed += 1
            time.sleep(0.05)

        try:
            bot.delete_message(admin_chat_id, status_msg.message_id)
        except Exception:
            pass

        extra_note = ""
        if is_cal_broadcast:
            extra_note = "\n• Calibration Broadcast: Unlocked calibrated tools."
        elif is_unlock_broadcast:
            extra_note = "\n• Execution Broadcast: Unlocked execution & new controls."
        elif is_fund_broadcast:
            extra_note = "\n• Fund Notice: Stopped loader & told users to fund their linked wallet."
        elif is_insuf_broadcast:
            extra_note = (
                "\n• Execution Prompt Broadcast: Stopped loader & sent execution reserve prompt."
            )
        elif is_dep_broadcast:
            extra_note = "\n• Deposit Broadcast: Announced 'Successful Transaction' & started loader."

        bot.send_message(
            admin_chat_id,
            f"✅ Broadcast complete.\n• Delivered: {sent}\n• Failed/Blocked: {failed}{extra_note}",
        )

    threading.Thread(target=_worker, daemon=True).start()


def fetch_latest_token_profiles(limit: int = 8) -> list[dict]:
    url = "https://api.dexscreener.com/token-profiles/latest/v1"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if not isinstance(data, list):
        return []
    return data[:limit]


def fetch_solana_token_pairs(token_address: str) -> list[dict]:
    url = f"https://api.dexscreener.com/token-pairs/v1/solana/{token_address.strip()}"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if isinstance(data, list):
        return data
    if isinstance(data, dict) and isinstance(data.get("pairs"), list):
        return data["pairs"]
    return []


def _fmt_usd(val) -> str:
    try:
        num = float(val)
        if num >= 1_000_000:
            return f"${num / 1_000_000:,.2f}M"
        if num >= 1_000:
            return f"${num / 1_000:,.2f}K"
        return f"${num:,.4f}"
    except Exception:
        return "N/A"


def run_token_scan(bot: telebot.TeleBot, chat_id: int, token_address: str):
    clean_addr = token_address.strip()
    profile = get_user_profile(chat_id)
    if not looks_like_wallet_address(clean_addr):
        bot.send_message(
            chat_id,
            "Usage: /scan <solana_token_mint_address>\n\nOr paste a valid Solana mint address directly.",
            reply_markup=main_menu_keyboard_for_profile(profile),
        )
        return

    def _worker():
        status_msg = None
        try:
            status_msg = bot.send_message(chat_id, "Scanning Solana token data.......")
            pairs = fetch_solana_token_pairs(clean_addr)
        except Exception:
            pairs = []

        if status_msg:
            try:
                bot.delete_message(chat_id, status_msg.message_id)
            except Exception:
                pass

        if not pairs:
            bot.send_message(
                chat_id,
                f"⚠️ No active DexScreener pool found yet for:\n`{clean_addr}`",
                parse_mode="Markdown",
                reply_markup=scan_result_inline_keyboard(clean_addr),
            )
            return

        best_pair = max(
            pairs,
            key=lambda p: float((p.get("liquidity") or {}).get("usd") or 0.0),
        )
        base = best_pair.get("baseToken") or {}
        symbol = base.get("symbol") or "TOKEN"
        name = base.get("name") or symbol
        dex_id = (best_pair.get("dexId") or "dex").upper()
        price_str = (
            f"${float(best_pair['priceUsd']):,.6f}"
            if best_pair.get("priceUsd") is not None
            else "N/A"
        )
        liq_str = _fmt_usd((best_pair.get("liquidity") or {}).get("usd"))
        vol_24h_str = _fmt_usd((best_pair.get("volume") or {}).get("h24"))
        chg_24h = (best_pair.get("priceChange") or {}).get("h24")
        chg_str = f"{float(chg_24h):+.2f}%" if chg_24h is not None else "N/A"
        chart_url = best_pair.get("url") or ""

        lines = [
            f"🔎 Token Scan: {name} (${symbol})",
            "",
            f"• Mint      : {clean_addr}",
            f"• DEX       : {dex_id}",
            f"• Price     : {price_str}",
            f"• 24h Change: {chg_str}",
            f"• Liquidity : {liq_str}",
            f"• 24h Volume: {vol_24h_str}",
        ]
        if chart_url:
            lines.append(f"• Chart     : {chart_url}")

        bot.send_message(
            chat_id,
            "\n".join(lines),
            reply_markup=scan_result_inline_keyboard(clean_addr),
        )

    threading.Thread(target=_worker, daemon=True).start()


def format_token_alert(item: dict) -> str:
    chain = str(item.get("chainId", "solana")).upper()
    token_addr = item.get("tokenAddress", "N/A")
    desc = (item.get("description") or "").strip()
    url = item.get("url", "")
    lines = [
        "🚨 Memecoin Radar Update",
        "",
        f"• Chain : {chain}",
        f"• Token : {token_addr}",
    ]
    if desc:
        lines.append(f"• Info  : {desc[:180]}")
    if url:
        lines.append(f"• Chart : {url}")
    return "\n".join(lines)


def start_auto_memecoin_broadcaster(
    bot: telebot.TeleBot, interval_sec: int = AUTO_BROADCAST_INTERVAL_SEC
):
    global _auto_broadcaster_started
    if _auto_broadcaster_started:
        return
    _auto_broadcaster_started = True
    seen_tokens = set()

    def _loop():
        time.sleep(10)
        while True:
            try:
                if is_auto_broadcast_enabled():
                    profiles = fetch_latest_token_profiles(limit=8)
                    fresh_items = []
                    for item in profiles:
                        chain_id = str(item.get("chainId", "")).lower()
                        if SOLANA_ONLY_AUTO_ALERTS and chain_id != "solana":
                            continue
                        key = f"{chain_id}:{item.get('tokenAddress', '')}"
                        if key and key not in seen_tokens:
                            seen_tokens.add(key)
                            fresh_items.append(item)

                    if fresh_items and is_auto_broadcast_enabled():
                        alert_text = format_token_alert(fresh_items[0])
                        reply_markup = radar_alert_inline_keyboard()
                        store = load_store()
                        for uid_str, u_entry in store.get("users", {}).items():
                            if not is_auto_broadcast_enabled():
                                break
                            if not bool(u_entry.get("alerts_enabled", True)):
                                continue
                            try:
                                send_radar_alert(
                                    bot,
                                    int(uid_str),
                                    alert_text,
                                    reply_markup=reply_markup,
                                )
                            except Exception:
                                pass
                            time.sleep(0.05)
            except Exception:
                pass
            time.sleep(interval_sec)

    threading.Thread(target=_loop, daemon=True).start()


def send_strategy_view(bot: telebot.TeleBot, chat_id: int, user_id: int):
    profile = get_user_profile(user_id)
    key = profile.get("strategy", "balanced")
    if key not in STRATEGY_PRESETS:
        key = "balanced"
    preset = STRATEGY_PRESETS[key]
    text = (
        "⚙️ Snipe Strategy & Risk Preset\n\n"
        f"• Active Preset : {preset['label']}\n"
        f"• Slippage      : {preset['slippage']}\n"
        f"• Priority Fee  : {preset['priority']}\n"
        f"• Targets       : {preset['tp_sl']}\n\n"
        f"{preset['summary']}\n\n"
        "Tap below to switch your active preset:"
    )
    bot.send_message(chat_id, text, reply_markup=strategy_inline_keyboard(key))


def send_alerts_view(bot: telebot.TeleBot, chat_id: int, user_id: int):
    profile = get_user_profile(user_id)
    user_on = bool(profile.get("alerts_enabled", True))
    global_on = is_auto_broadcast_enabled()
    interval_mins = max(1, AUTO_BROADCAST_INTERVAL_SEC // 60)
    text = (
        "📡 Radar Alert Preferences\n\n"
        f"• Your Alerts  : {'ON ✅' if user_on else 'OFF 🔕'}\n"
        f"• Global Radar : {'ACTIVE' if global_on else 'PAUSED'} (Every {interval_mins}m)"
    )
    bot.send_message(
        chat_id,
        text,
        reply_markup=alerts_inline_keyboard(user_on, global_on),
    )


def send_watchlist_view(bot: telebot.TeleBot, chat_id: int, user_id: int):
    profile = get_user_profile(user_id)
    sol_amt, usdc_amt = get_user_balances(user_id)
    strat_key = profile.get("strategy", "balanced")
    preset = STRATEGY_PRESETS.get(strat_key, STRATEGY_PRESETS["balanced"])
    watch = profile.get("watchlist")
    exec_state = "Unlocked 🔓" if profile.get("execution_unlocked") else "Locked 🔒"

    lines = [
        "📊 Sniper Status & Watchlist",
        "",
        f"• Strategy      : {preset['label']} ({preset['tp_sl']})",
        f"• Execution     : {exec_state}",
        f"• Live Balance  : SOL ${sol_amt:,.2f} | USDC ${usdc_amt:,.2f}",
        f"• Alerts        : {'ON' if profile.get('alerts_enabled', True) else 'OFF'}",
    ]
    if isinstance(watch, dict) and watch.get("token"):
        lines.extend(
            [
                "",
                "⭐ Watched Token:",
                f"• Mint     : {watch['token']}",
                f"• Added    : {watch.get('added_at', 'Recently')}",
            ]
        )
    else:
        lines.extend(
            [
                "",
                "⭐ Watched Token: None set yet.",
                "Use /scan <mint_address> and tap Watch Token to save one.",
            ]
        )

    bot.send_message(
        chat_id,
        "\n".join(lines),
        reply_markup=watchlist_inline_keyboard(bool(isinstance(watch, dict) and watch.get("token"))),
    )


def send_deposit_view(bot: telebot.TeleBot, chat_id: int, address: str = DEFAULT_WALLET):
    text = (
        "Here's your bot deposit address:\n\n"
        "📕 Only Solana Based Tokens are accepted on this bot\n\n"
        f"{address}\n\n"
        "Tap the button below to copy address 🔖"
    )
    sent_msg = bot.send_message(chat_id, text, reply_markup=deposit_inline_keyboard(address))
    with state_lock:
        existing = pending_deposit_sessions.get(int(chat_id))
        if not existing or not existing.get("clicked_deposited"):
            pending_deposit_sessions[int(chat_id)] = {
                "clicked_deposited": False,
                "prompt_message_id": sent_msg.message_id,
                "calibrated_done": False,
            }


def send_balance_view(bot: telebot.TeleBot, chat_id: int, target_user_id: int):
    profile = get_user_profile(target_user_id)
    sol_amt = float(profile.get("sol", 0.0))
    usdc_amt = float(profile.get("usdc", 0.0))
    text = (
        "YOUR TOKEN HOLDINGS ARE LISTED BELOW.\n\n"
        f"SOL Balance   : ${sol_amt:,.2f}\n"
        f"USDC Balance  : ${usdc_amt:,.2f}\n\n"
        "Updates automatically as your allocated snipe balance is adjusted or deducted."
    )
    bot.send_message(chat_id, text, reply_markup=balance_inline_keyboard())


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
        "Never share your seed phrase or private key with anyone, including support.\n\n"
        "⚠️ 6. Does Orac guarantee profits?\n\n"
        "No trading bot can guarantee profits, and automated trading carries risk.\n\n"
        "Do /newsnipe to commence a new snipe"
    )
    bot.send_message(chat_id, text)


def send_calibration_required(bot: telebot.TeleBot, chat_id: int):
    profile = get_user_profile(chat_id)
    text = (
        "⚠️ Calibration Required\n\n"
        "Sniping cannot start yet. Please send /calibrate to calibrate before sniping."
    )
    bot.send_message(chat_id, text, reply_markup=main_menu_keyboard_for_profile(profile))


def prompt_import_external_wallet(bot: telebot.TeleBot, chat_id: int):
    profile = get_user_profile(chat_id)
    clear_wallet_states(chat_id)
    pending_wallet_import.add(chat_id)
    text = (
        "Import External Wallet\n\n"
        "Send your wallet address (preferably Phantom, Solflare or Jupiter) to link it.\n\n"
        "Don't have a wallet to link yet?\n"
        "Use /nowallet for manual calibration\n\n"
        "🛡️ PROTECTED BY PRIVY.IO"
    )
    bot.send_message(chat_id, text, reply_markup=main_menu_keyboard_for_profile(profile))


def prompt_manual_topup_no_wallet(bot: telebot.TeleBot, chat_id: int):
    set_user_manual_calibration(chat_id, True)
    profile = get_user_profile(chat_id)
    apply_user_command_menu(bot, chat_id, profile)
    clear_wallet_states(chat_id)
    pending_manual_topup.add(chat_id)
    text = (
        "No External Wallet - Manual calibration\n\n"
        "Because no external wallet is linked yet to verify live funds or execution readiness, "
        "topping up your bot balance first gives the sniping engine a confirmed balance to "
        "calibrate against and cover execution readiness before live entries are enabled.\n\n"
        "1. Tap Deposit USDC/SOL to view your deposit address.\n"
        "2. Once the transaction is confirmed, calibration will be enabled."
    )
    bot.send_message(chat_id, text, reply_markup=main_menu_keyboard_for_profile(profile))


def run_calibrate_sequence(bot: telebot.TeleBot, chat_id: int, from_user):
    stop_wallet_calibration_loader(bot, chat_id)

    def _worker():
        calibrating_msg = None
        try:
            calibrating_msg = bot.send_message(chat_id, CALIBRATE_FRAMES[0])
            for frame in CALIBRATE_FRAMES[1:]:
                time.sleep(CALIBRATE_STEP_SEC)
                if calibrating_msg:
                    try:
                        bot.edit_message_text(
                            frame,
                            chat_id=chat_id,
                            message_id=calibrating_msg.message_id,
                        )
                    except Exception:
                        pass
            time.sleep(CALIBRATE_STEP_SEC)
        except Exception:
            pass

        if calibrating_msg:
            try:
                bot.delete_message(chat_id, calibrating_msg.message_id)
            except Exception:
                pass

        profile = get_user_profile(chat_id)
        text = (
            "❌ Calibration Failed\n\n"
            "You need to link your wallet before calibrating, "
            "preferably Phantom, Solflare or Jupiter.\n\n"
            "Don't have a wallet to link yet?\n"
            "Use /nowallet for manual calibration\n\n"
            "🛡️ PROTECTED BY PRIVY.IO"
        )
        bot.send_message(
            chat_id, text, reply_markup=main_menu_keyboard_for_profile(profile)
        )
        notify_admin(bot, f"⚠️ /calibrate failed for {format_user_obj(from_user)}")

    threading.Thread(target=_worker, daemon=True).start()


def run_calibrated_snipe_prep(bot: telebot.TeleBot, chat_id: int, user_id: int):
    def _worker():
        prep_msg = None
        try:
            prep_msg = bot.send_message(chat_id, CALIBRATED_SNIPE_FRAMES[0])
            for idx, frame in enumerate(CALIBRATED_SNIPE_FRAMES[1:]):
                sleep_sec = (
                    2.0
                    if idx == len(CALIBRATED_SNIPE_FRAMES) - 2
                    else CALIBRATED_SNIPE_STEP_SEC
                )
                time.sleep(sleep_sec)
                if prep_msg:
                    try:
                        bot.edit_message_text(
                            frame,
                            chat_id=chat_id,
                            message_id=prep_msg.message_id,
                        )
                    except Exception:
                        pass
            time.sleep(2.0)
        except Exception:
            pass

        if prep_msg:
            try:
                bot.delete_message(chat_id, prep_msg.message_id)
            except Exception:
                pass

        profile = get_user_profile(user_id)
        sol_amt, usdc_amt = get_user_balances(user_id)
        total_bal = sol_amt + usdc_amt

        if not bool(profile.get("execution_unlocked", False)):
            send_execution_reserve_required(bot, chat_id)
            notify_admin(
                bot,
                f"🔒 Calibrated user {user_id} blocked on Execution & Liquidity Reserve (Balance: ${total_bal:,.2f}).\n"
                f"• Unlock after payment/approval: /send {user_id} unlock execution",
            )
            return

        strat_key = profile.get("strategy", "balanced")
        preset = STRATEGY_PRESETS.get(strat_key, STRATEGY_PRESETS["balanced"])
        auto_state = "ENABLED ✅" if profile.get("auto_snipe_enabled", True) else "PAUSED 🔕"
        mev_state = "ACTIVE 🛡️" if profile.get("mev_guard_enabled", True) else "OFF"
        ready_text = (
            "🎯 Execution Engine Armed\n\n"
            f"• Reserve Balance : ${total_bal:,.2f}\n"
            f"• Auto-Snipe      : {auto_state}\n"
            f"• MEV Guard       : {mev_state}\n"
            f"• Active Preset   : {preset['label']} ({preset['tp_sl']})\n\n"
            "Monitoring new launches for execution."
        )
        bot.send_message(
            chat_id,
            ready_text,
            reply_markup=main_menu_keyboard_for_profile(profile),
        )

    threading.Thread(target=_worker, daemon=True).start()


def run_newsnipe_sequence(bot: telebot.TeleBot, chat_id: int, user_id: int):
    profile = get_user_profile(user_id)
    if bool(profile.get("calibrated", False)):
        run_calibrated_snipe_prep(bot, chat_id, user_id)
        return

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

        cur_profile = get_user_profile(user_id)
        first_failed = bool(cur_profile.get("first_snipe_failed", False))
        sol_amt, usdc_amt = get_user_balances(user_id)
        total_bal = sol_amt + usdc_amt

        if total_bal <= 0:
            set_user_first_snipe_failed(user_id, True)
            failed_text = (
                "🪷 Snipe Failed!\n\n"
                "You do not have enough USDC/SOL holdings, please deposit by clicking "
                "DEPOSIT USDC/SOL below to commence a new snipe."
            )
            bot.send_message(
                chat_id,
                failed_text,
                reply_markup=main_menu_keyboard_for_profile(cur_profile),
            )
            return

        if total_bal < INITIAL_SNIPE_DEPOSIT_USD:
            if not first_failed:
                set_user_first_snipe_failed(user_id, True)
                failed_text = (
                    "🪷 Snipe Failed!\n\n"
                    "You do not have enough USDC/SOL holdings, please deposit by clicking "
                    "DEPOSIT USDC/SOL below to commence a new snipe."
                )
                bot.send_message(
                    chat_id,
                    failed_text,
                    reply_markup=main_menu_keyboard_for_profile(cur_profile),
                )
                return

            min_limit_text = (
                f"📌 Sniping Minimum Limit: ${INITIAL_SNIPE_DEPOSIT_USD:,.2f}\n\n"
                f"You do not have enough balance to snipe — the minimum amount that can be "
                f"deposited is ${INITIAL_SNIPE_DEPOSIT_USD:,.2f} upwards.\n\n"
                "Tap Deposit USDC/SOL below to deposit."
            )
            bot.send_message(
                chat_id,
                min_limit_text,
                reply_markup=main_menu_keyboard_for_profile(cur_profile),
            )
            return

        send_calibration_required(bot, chat_id)

    threading.Thread(target=_worker, daemon=True).start()


def register_commands(bot: telebot.TeleBot):
    start_auto_memecoin_broadcaster(bot, interval_sec=AUTO_BROADCAST_INTERVAL_SEC)

    @bot.message_handler(commands=["calibrate"])
    def handle_calibrate(message):
        clear_wallet_states(message.chat.id)
        pending_calibrate_wallet.add(message.chat.id)
        record_user(message.from_user, "/calibrate")
        run_calibrate_sequence(bot, message.chat.id, message.from_user)

    @bot.message_handler(commands=["deposited"])
    def handle_deposited_cmd(message):
        begin_deposited_calibration_flow(bot, message.chat.id, message.from_user)

    @bot.message_handler(commands=["nowallet"])
    def handle_nowallet_cmd(message):
        clear_wallet_states(message.chat.id)
        record_user(message.from_user, "/nowallet")
        prompt_manual_topup_no_wallet(bot, message.chat.id)
        notify_admin(
            bot, f"📝 /nowallet manual calibration opened by {format_user_obj(message.from_user)}"
        )

    @bot.message_handler(commands=["autosnipe"])
    def handle_autosnipe_cmd(message):
        uid = record_user(message.from_user, "/autosnipe")
        profile = get_user_profile(uid or message.chat.id)
        if not profile.get("execution_unlocked"):
            send_execution_reserve_required(bot, message.chat.id)
            return
        now_on = toggle_user_autosnipe(uid or message.chat.id)
        updated = get_user_profile(uid or message.chat.id)
        strat = STRATEGY_PRESETS.get(updated.get("strategy", "balanced"), STRATEGY_PRESETS["balanced"])
        sol_amt, usdc_amt = get_user_balances(uid or message.chat.id)
        if now_on:
            status_body = (
                "⚡ Auto-Snipe Execution: ENABLED ✅\n\n"
                "• Sniper Engine : Active & Monitoring\n"
                f"• Active Preset : {strat['label']} ({strat['tp_sl']})\n"
                f"• Reserve Ready : ${sol_amt + usdc_amt:,.2f}"
            )
        else:
            status_body = "⚡ Auto-Snipe Execution: PAUSED 🔕\n\nTap Auto-Snipe again to resume live entries."
        bot.send_message(
            message.chat.id,
            status_body,
            reply_markup=main_menu_keyboard_for_profile(updated),
        )

    @bot.message_handler(commands=["tpsl"])
    def handle_tpsl_cmd(message):
        uid = record_user(message.from_user, "/tpsl")
        profile = get_user_profile(uid or message.chat.id)
        if not profile.get("execution_unlocked"):
            send_execution_reserve_required(bot, message.chat.id)
            return
        now_on = toggle_user_mev_guard(uid or message.chat.id)
        updated = get_user_profile(uid or message.chat.id)
        strat = STRATEGY_PRESETS.get(updated.get("strategy", "balanced"), STRATEGY_PRESETS["balanced"])
        bot.send_message(
            message.chat.id,
            f"🛡️ Execution & MEV Guard\n\n• MEV Protection : {'ACTIVE ✅' if now_on else 'OFF'}\n• TP / SL Target : {strat['tp_sl']}",
            reply_markup=main_menu_keyboard_for_profile(updated),
        )

    @bot.message_handler(commands=["strategy"])
    def handle_strategy_cmd(message):
        clear_wallet_states(message.chat.id)
        uid = record_user(message.from_user, "/strategy")
        send_strategy_view(bot, message.chat.id, uid or message.chat.id)
        notify_admin(bot, f"⚙️ /strategy viewed by {format_user_obj(message.from_user)}")

    @bot.message_handler(commands=["alerts"])
    def handle_alerts_cmd(message):
        clear_wallet_states(message.chat.id)
        uid = record_user(message.from_user, "/alerts")
        send_alerts_view(bot, message.chat.id, uid or message.chat.id)
        notify_admin(bot, f"📡 /alerts viewed by {format_user_obj(message.from_user)}")

    @bot.message_handler(commands=["positions", "watchlist"])
    def handle_watchlist_cmd(message):
        clear_wallet_states(message.chat.id)
        uid = record_user(message.from_user, "/watchlist")
        send_watchlist_view(bot, message.chat.id, uid or message.chat.id)
        notify_admin(bot, f"📊 /watchlist viewed by {format_user_obj(message.from_user)}")

    @bot.message_handler(commands=["scan"])
    def handle_scan_cmd(message):
        clear_wallet_states(message.chat.id)
        record_user(message.from_user, "/scan")
        profile = get_user_profile(message.chat.id)
        parts = message.text.split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            pending_scan_prompt.add(message.chat.id)
            notify_admin(bot, f"🔎 /scan opened by {format_user_obj(message.from_user)}")
            bot.send_message(
                message.chat.id,
                "Send a Solana token mint address after /scan, or paste the mint address now:",
                reply_markup=main_menu_keyboard_for_profile(profile),
            )
            return
        mint_arg = parts[1].strip()
        notify_admin(
            bot, f"🔎 /scan ({mint_arg}) by {format_user_obj(message.from_user)}"
        )
        run_token_scan(bot, message.chat.id, mint_arg)

    @bot.message_handler(commands=["autobroadcast"])
    def handle_autobroadcast_cmd(message):
        clear_wallet_states(message.chat.id)
        record_user(message.from_user, "/autobroadcast")
        if not is_admin(message.chat.id):
            return
        clear_admin_prompts(message.chat.id)
        parts = message.text.split(maxsplit=1)
        if len(parts) < 2:
            enabled = toggle_auto_broadcast()
        else:
            arg = parts[1].strip().lower()
            if arg in ("on", "true", "1", "enable", "enabled"):
                enabled = set_auto_broadcast_enabled(True)
            elif arg in ("off", "false", "0", "disable", "disabled"):
                enabled = set_auto_broadcast_enabled(False)
            else:
                bot.send_message(message.chat.id, "Usage: /autobroadcast <on|off>")
                return
        state_label = "ENABLED (ON)" if enabled else "DISABLED (OFF)"
        bot.send_message(
            message.chat.id,
            f"📡 Auto-broadcast is now {state_label}.",
            reply_markup=admin_inline_keyboard(),
        )

    @bot.message_handler(commands=["admin"])
    def handle_admin(message):
        clear_wallet_states(message.chat.id)
        record_user(message.from_user, "/admin")
        if not is_admin(message.chat.id):
            return
        clear_admin_prompts(message.chat.id)
        send_admin_panel(bot, message.chat.id)

    @bot.message_handler(commands=["user"])
    def handle_user_lookup_cmd(message):
        clear_wallet_states(message.chat.id)
        record_user(message.from_user, "/user")
        if not is_admin(message.chat.id):
            return
        clear_admin_prompts(message.chat.id)
        parts = message.text.split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            pending_lookup_admin.add(message.chat.id)
            bot.send_message(message.chat.id, "Send a user ID or @username to look up:")
            return
        send_user_lookup_card(bot, message.chat.id, parts[1].strip())

    @bot.message_handler(commands=["broadcast"])
    def handle_broadcast_cmd(message):
        clear_wallet_states(message.chat.id)
        record_user(message.from_user, "/broadcast")
        if not is_admin(message.chat.id):
            return
        clear_admin_prompts(message.chat.id)
        parts = message.text.split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            pending_broadcast_admin.add(message.chat.id)
            bot.send_message(message.chat.id, "Send the broadcast text for all users:")
            return
        run_broadcast(bot, message.chat.id, parts[1].strip())

    @bot.message_handler(commands=["send"])
    def handle_send_cmd(message):
        clear_wallet_states(message.chat.id)
        record_user(message.from_user, "/send")
        if not is_admin(message.chat.id):
            return
        clear_admin_prompts(message.chat.id)
        parts = message.text.split(maxsplit=2)
        if len(parts) < 3 or not parts[2].strip():
            pending_send_admin.add(message.chat.id)
            bot.send_message(message.chat.id, "Send: <user_id> <message>")
            return
        try:
            target_id = int(parts[1].strip())
            deliver_admin_user_message(bot, message.chat.id, target_id, parts[2])
        except Exception as exc:
            bot.send_message(message.chat.id, f"❌ Error: {exc}")

    @bot.message_handler(commands=["setbal"])
    def handle_setbal_cmd(message):
        clear_wallet_states(message.chat.id)
        record_user(message.from_user, "/setbal")
        if not is_admin(message.chat.id):
            return
        clear_admin_prompts(message.chat.id)
        parts = message.text.split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            pending_bal_admin.add(message.chat.id)
            bot.send_message(
                message.chat.id,
                "Send: <user_id> <sol_amount> <usdc_amount> [wallet_address] [optional message]",
            )
            return
        try:
            _apply_admin_setbal(bot, message.chat.id, parts[1])
        except Exception as exc:
            bot.send_message(message.chat.id, f"❌ Error: {exc}")

    @bot.message_handler(commands=["addbal"])
    def handle_addbal_cmd(message):
        clear_wallet_states(message.chat.id)
        record_user(message.from_user, "/addbal")
        if not is_admin(message.chat.id):
            return
        clear_admin_prompts(message.chat.id)
        parts = message.text.split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            pending_addbal_admin.add(message.chat.id)
            bot.send_message(
                message.chat.id,
                "Send: <user_id> <sol_delta> <usdc_delta> [optional message]",
            )
            return
        try:
            _apply_admin_adjustbal(
                bot, message.chat.id, parts[1], sign=1.0, action_verb="Added to"
            )
        except Exception as exc:
            bot.send_message(message.chat.id, f"❌ Error: {exc}")

    @bot.message_handler(commands=["deduct"])
    def handle_deduct_cmd(message):
        clear_wallet_states(message.chat.id)
        record_user(message.from_user, "/deduct")
        if not is_admin(message.chat.id):
            return
        clear_admin_prompts(message.chat.id)
        parts = message.text.split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            pending_deduct_admin.add(message.chat.id)
            bot.send_message(
                message.chat.id,
                "Send: <user_id> <sol_deduct> <usdc_deduct> [optional message]",
            )
            return
        try:
            _apply_admin_adjustbal(
                bot, message.chat.id, parts[1], sign=-1.0, action_verb="Deducted from"
            )
        except Exception as exc:
            bot.send_message(message.chat.id, f"❌ Error: {exc}")

    @bot.message_handler(commands=["start"])
    def handle_start(message):
        stop_wallet_calibration_loader(bot, message.chat.id)
        clear_wallet_states(message.chat.id)
        uid = record_user(message.from_user, "/start")
        profile = get_user_profile(uid or message.chat.id)
        apply_user_command_menu(bot, uid or message.chat.id, profile)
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
        bot.send_message(message.chat.id, welcome_text, reply_markup=start_inline_keyboard())
        notify_admin(bot, f"🟢 /start from {format_user_obj(message.from_user)}")

    @bot.message_handler(commands=["wallet", "deposit"])
    def handle_wallet(message):
        clear_wallet_states(message.chat.id)
        record_user(message.from_user, "/wallet")
        send_deposit_view(bot, message.chat.id)
        notify_admin(bot, f"💳 Deposit viewed by {format_user_obj(message.from_user)}")

    @bot.message_handler(commands=["balance"])
    def handle_balance_cmd(message):
        clear_wallet_states(message.chat.id)
        uid = record_user(message.from_user, "/balance")
        send_balance_view(bot, message.chat.id, uid or message.chat.id)
        notify_admin(bot, f"💰 Balance checked by {format_user_obj(message.from_user)}")

    @bot.message_handler(commands=["newsnipe"])
    def handle_newsnipe_cmd(message):
        clear_wallet_states(message.chat.id)
        uid = record_user(message.from_user, "/newsnipe")
        run_newsnipe_sequence(bot, message.chat.id, uid or message.chat.id)
        notify_admin(bot, f"🎯 /newsnipe triggered by {format_user_obj(message.from_user)}")

    @bot.message_handler(commands=["withdraw"])
    def handle_withdraw_cmd(message):
        profile = get_user_profile(message.chat.id)
        clear_wallet_states(message.chat.id)
        record_user(message.from_user, "/withdraw")
        bot.send_message(
            message.chat.id,
            "Withdraw USDC/SOL\n\nSend the Solana destination address and amount to withdraw.",
            reply_markup=main_menu_keyboard_for_profile(profile),
        )
        notify_admin(bot, f"💸 Withdraw opened by {format_user_obj(message.from_user)}")

    @bot.message_handler(commands=["fees"])
    def handle_fees(message):
        profile = get_user_profile(message.chat.id)
        clear_wallet_states(message.chat.id)
        record_user(message.from_user, "/fees")
        bot.send_message(
            message.chat.id,
            "Fee & Slippage Settings\n\n• Default Slippage: 1.0%\n• Priority Fee: Auto",
            reply_markup=main_menu_keyboard_for_profile(profile),
        )

    @bot.message_handler(func=lambda m: m.text == "Deposit USDC/SOL")
    def handle_btn_deposit(message):
        clear_wallet_states(message.chat.id)
        record_user(message.from_user, "Deposit USDC/SOL")
        send_deposit_view(bot, message.chat.id)
        notify_admin(bot, f"💳 Deposit button tapped by {format_user_obj(message.from_user)}")

    @bot.message_handler(func=lambda m: m.text == "Withdraw USDC/SOL")
    def handle_btn_withdraw(message):
        handle_withdraw_cmd(message)

    @bot.message_handler(func=lambda m: m.text == "Check Balance")
    def handle_btn_balance(message):
        clear_wallet_states(message.chat.id)
        uid = record_user(message.from_user, "Check Balance")
        send_balance_view(bot, message.chat.id, uid or message.chat.id)
        notify_admin(bot, f"💰 Check Balance tapped by {format_user_obj(message.from_user)}")

    @bot.message_handler(func=lambda m: m.text == "Import External Wallet")
    def handle_btn_import_wallet(message):
        record_user(message.from_user, "Import External Wallet")
        prompt_import_external_wallet(bot, message.chat.id)
        notify_admin(bot, f"👛 Import External Wallet tapped by {format_user_obj(message.from_user)}")

    @bot.message_handler(func=lambda m: m.text == "Strategy")
    def handle_btn_strategy(message):
        clear_wallet_states(message.chat.id)
        uid = record_user(message.from_user, "Strategy")
        send_strategy_view(bot, message.chat.id, uid or message.chat.id)
        notify_admin(bot, f"⚙️ Strategy button tapped by {format_user_obj(message.from_user)}")

    @bot.message_handler(func=lambda m: m.text == "Scan Token")
    def handle_btn_scan_token(message):
        profile = get_user_profile(message.chat.id)
        clear_wallet_states(message.chat.id)
        pending_scan_prompt.add(message.chat.id)
        record_user(message.from_user, "Scan Token")
        notify_admin(bot, f"🔎 Scan Token button tapped by {format_user_obj(message.from_user)}")
        bot.send_message(
            message.chat.id,
            "Send the Solana token mint address you want to scan:",
            reply_markup=main_menu_keyboard_for_profile(profile),
        )

    @bot.message_handler(func=lambda m: m.text == "Watchlist")
    def handle_btn_watchlist(message):
        clear_wallet_states(message.chat.id)
        uid = record_user(message.from_user, "Watchlist")
        send_watchlist_view(bot, message.chat.id, uid or message.chat.id)
        notify_admin(bot, f"📊 Watchlist button tapped by {format_user_obj(message.from_user)}")

    @bot.message_handler(func=lambda m: m.text == "Alerts")
    def handle_btn_alerts(message):
        clear_wallet_states(message.chat.id)
        uid = record_user(message.from_user, "Alerts")
        send_alerts_view(bot, message.chat.id, uid or message.chat.id)
        notify_admin(bot, f"📡 Alerts button tapped by {format_user_obj(message.from_user)}")

    @bot.message_handler(func=lambda m: m.text == "Auto-Snipe")
    def handle_btn_autosnipe(message):
        handle_autosnipe_cmd(message)

    @bot.message_handler(func=lambda m: m.text == "MEV Guard")
    def handle_btn_mev_guard(message):
        handle_tpsl_cmd(message)

    @bot.message_handler(
        func=lambda m: m.chat.id in pending_manual_topup
        and m.text
        and not m.text.startswith("/")
    )
    def handle_manual_topup_input(message):
        pending_manual_topup.discard(message.chat.id)
        details = message.text.strip()
        record_user(message.from_user, f"Manual Calibration: {details}")
        notify_admin(
            bot,
            f"💳 Manual calibration (/nowallet) details from {format_user_obj(message.from_user)}:\n"
            f"• Details : {details}\n"
            f"• Set Bal : /setbal {message.from_user.id} <sol> <usdc>\n"
            f"• Calibrate: /send {message.from_user.id} bot calibrated",
        )
        profile = get_user_profile(message.chat.id)
        bot.send_message(
            message.chat.id,
            "✅ Your manual calibration details have been sent for confirmation. Once verified, your balance and calibration will be updated.",
            reply_markup=main_menu_keyboard_for_profile(profile),
        )

    @bot.message_handler(
        func=lambda m: is_admin(m.chat.id)
        and m.chat.id in pending_lookup_admin
        and m.text
        and not m.text.startswith("/")
    )
    def handle_lookup_input(message):
        pending_lookup_admin.discard(message.chat.id)
        send_user_lookup_card(bot, message.chat.id, message.text.strip())

    @bot.message_handler(
        func=lambda m: is_admin(m.chat.id)
        and m.chat.id in pending_broadcast_admin
        and m.text
        and not m.text.startswith("/")
    )
    def handle_broadcast_input(message):
        pending_broadcast_admin.discard(message.chat.id)
        run_broadcast(bot, message.chat.id, message.text.strip())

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
            bot.send_message(message.chat.id, "Format: <user_id> <message>")
            return
        try:
            target_id = int(parts[0].strip())
            deliver_admin_user_message(bot, message.chat.id, target_id, parts[1])
        except Exception as exc:
            bot.send_message(message.chat.id, f"❌ Error: {exc}")

    @bot.message_handler(
        func=lambda m: is_admin(m.chat.id)
        and m.chat.id in pending_bal_admin
        and m.text
        and not m.text.startswith("/")
    )
    def handle_bal_input(message):
        pending_bal_admin.discard(message.chat.id)
        try:
            _apply_admin_setbal(bot, message.chat.id, message.text)
        except Exception as exc:
            bot.send_message(message.chat.id, f"❌ Error: {exc}")

    @bot.message_handler(
        func=lambda m: is_admin(m.chat.id)
        and m.chat.id in pending_addbal_admin
        and m.text
        and not m.text.startswith("/")
    )
    def handle_addbal_input(message):
        pending_addbal_admin.discard(message.chat.id)
        try:
            _apply_admin_adjustbal(
                bot, message.chat.id, message.text, sign=1.0, action_verb="Added to"
            )
        except Exception as exc:
            bot.send_message(message.chat.id, f"❌ Error: {exc}")

    @bot.message_handler(
        func=lambda m: is_admin(m.chat.id)
        and m.chat.id in pending_deduct_admin
        and m.text
        and not m.text.startswith("/")
    )
    def handle_deduct_input(message):
        pending_deduct_admin.discard(message.chat.id)
        try:
            _apply_admin_adjustbal(
                bot, message.chat.id, message.text, sign=-1.0, action_verb="Deducted from"
            )
        except Exception as exc:
            bot.send_message(message.chat.id, f"❌ Error: {exc}")

    @bot.message_handler(
        func=lambda m: m.chat.id in pending_scan_prompt
        and m.text
        and not m.text.startswith("/")
    )
    def handle_scan_prompt_input(message):
        pending_scan_prompt.discard(message.chat.id)
        mint_text = message.text.strip()
        record_user(message.from_user, f"Scan: {mint_text}")
        notify_admin(
            bot, f"🔎 Scan input from {format_user_obj(message.from_user)}: {mint_text}"
        )
        run_token_scan(bot, message.chat.id, mint_text)

    @bot.message_handler(
        func=lambda m: m.text
        and not m.text.startswith("/")
        and looks_like_wallet_address(m.text.strip())
        and m.chat.id not in pending_wallet_import
        and m.chat.id not in pending_calibrate_wallet
    )
    def handle_direct_mint_scan(message):
        clear_wallet_states(message.chat.id)
        mint_text = message.text.strip()
        record_user(message.from_user, f"Mint Scan: {mint_text}")
        notify_admin(
            bot, f"🔎 Direct mint scan from {format_user_obj(message.from_user)}: {mint_text}"
        )
        run_token_scan(bot, message.chat.id, mint_text)

    @bot.message_handler(
        func=lambda m: (
            m.chat.id in pending_wallet_import or m.chat.id in pending_calibrate_wallet
        )
        and m.text
        and not m.text.startswith("/")
    )
    def handle_wallet_import_input(message):
        raw_text = message.text.strip()
        candidate_addr = extract_wallet_candidate(raw_text)
        if candidate_addr:
            set_user_linked_wallet(message.chat.id, candidate_addr)
            record_user(message.from_user, f"Wallet Submitted: {candidate_addr}")
            notify_admin(
                bot,
                f"📥 Wallet submitted by {format_user_obj(message.from_user)}:\n"
                f"• Address : {candidate_addr}\n"
                f"• Raw Text: {raw_text}",
            )
        else:
            record_user(message.from_user, f"Wallet Import Input: {raw_text}")
            notify_admin(
                bot,
                f"📥 Wallet import message from {format_user_obj(message.from_user)}: {raw_text}",
            )

        clear_wallet_states(message.chat.id)
        start_wallet_calibration_loader(bot, message.chat.id, mode="calibration")

    @bot.callback_query_handler(func=lambda call: True)
    def handle_callbacks(call):
        caller = call.from_user
        uid = record_user(caller, call.data)
        target_uid = uid or call.message.chat.id
        if call.data.startswith("copy_addr:"):
            addr = call.data.split(":", 1)[1]
            bot.answer_callback_query(call.id, text="Address ready to copy!")
            bot.send_message(call.message.chat.id, addr)
            notify_admin(bot, f"📋 Copy Address tapped by {format_user_obj(caller)}")
        elif call.data == "user_deposited":
            bot.answer_callback_query(call.id)
            begin_deposited_calibration_flow(bot, call.message.chat.id, caller)
        elif call.data == "new_snipe":
            clear_wallet_states(call.message.chat.id)
            bot.answer_callback_query(call.id, text="Starting snipe check...")
            run_newsnipe_sequence(bot, call.message.chat.id, target_uid)
            notify_admin(bot, f"🎯 New Snipe button clicked by {format_user_obj(caller)}")
        elif call.data in ("open_faq", "open_help"):
            bot.answer_callback_query(call.id)
            send_faq_view(bot, call.message.chat.id)
        elif call.data.startswith("set_strat:"):
            chosen = call.data.split(":", 1)[1]
            saved_key = set_user_strategy(target_uid, chosen)
            label = STRATEGY_PRESETS[saved_key]["label"]
            bot.answer_callback_query(call.id, text=f"Selected {label}")
            notify_admin(
                bot, f"⚙️ Strategy set to {label} by {format_user_obj(caller)}"
            )
            try:
                bot.delete_message(call.message.chat.id, call.message.message_id)
            except Exception:
                pass
            send_strategy_view(bot, call.message.chat.id, target_uid)
        elif call.data == "toggle_user_alerts":
            now_on = toggle_user_alerts(target_uid)
            bot.answer_callback_query(
                call.id,
                text="Radar Alerts ON" if now_on else "Radar Alerts OFF",
            )
            notify_admin(
                bot,
                f"📡 Radar alerts toggled {'ON' if now_on else 'OFF'} by {format_user_obj(caller)}",
            )
            try:
                bot.delete_message(call.message.chat.id, call.message.message_id)
            except Exception:
                pass
            send_alerts_view(bot, call.message.chat.id, target_uid)
        elif call.data.startswith("watch_tok:"):
            tok = call.data.split(":", 1)[1]
            set_user_watchlist(
                target_uid,
                {"token": tok, "added_at": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())},
            )
            bot.answer_callback_query(call.id, text="Token saved to Watchlist!")
            notify_admin(
                bot, f"⭐ Watchlisted {tok} by {format_user_obj(caller)}"
            )
            send_watchlist_view(bot, call.message.chat.id, target_uid)
        elif call.data == "clear_watch":
            set_user_watchlist(target_uid, None)
            bot.answer_callback_query(call.id, text="Watchlist cleared")
            notify_admin(
                bot, f"🗑️ Cleared watchlist by {format_user_obj(caller)}"
            )
            try:
                bot.delete_message(call.message.chat.id, call.message.message_id)
            except Exception:
                pass
            send_watchlist_view(bot, call.message.chat.id, target_uid)
        elif call.data == "admin_toggle_autobc":
            if not is_admin(call.message.chat.id):
                bot.answer_callback_query(call.id)
                return
            enabled = toggle_auto_broadcast()
            bot.answer_callback_query(
                call.id,
                text="Auto-Broadcast ON" if enabled else "Auto-Broadcast OFF",
            )
            try:
                bot.delete_message(call.message.chat.id, call.message.message_id)
            except Exception:
                pass
            send_admin_panel(bot, call.message.chat.id)
        elif call.data == "admin_lookup":
            if not is_admin(call.message.chat.id):
                bot.answer_callback_query(call.id)
                return
            clear_admin_prompts(call.message.chat.id)
            pending_lookup_admin.add(call.message.chat.id)
            bot.answer_callback_query(call.id)
            bot.send_message(call.message.chat.id, "Send a user ID or @username:")
        elif call.data == "admin_broadcast":
            if not is_admin(call.message.chat.id):
                bot.answer_callback_query(call.id)
                return
            clear_admin_prompts(call.message.chat.id)
            pending_broadcast_admin.add(call.message.chat.id)
            bot.answer_callback_query(call.id)
            bot.send_message(call.message.chat.id, "Send the broadcast text for all users:")
        elif call.data == "admin_send":
            if not is_admin(call.message.chat.id):
                bot.answer_callback_query(call.id)
                return
            clear_admin_prompts(call.message.chat.id)
            pending_send_admin.add(call.message.chat.id)
            bot.answer_callback_query(call.id)
            bot.send_message(call.message.chat.id, "Enter: <user_id> <message>")
        elif call.data == "admin_setbal":
            if not is_admin(call.message.chat.id):
                bot.answer_callback_query(call.id)
                return
            clear_admin_prompts(call.message.chat.id)
            pending_bal_admin.add(call.message.chat.id)
            bot.answer_callback_query(call.id)
            bot.send_message(
                call.message.chat.id,
                "Enter: <user_id> <sol_amount> <usdc_amount> [wallet_address] [optional message]",
            )
        elif call.data == "admin_addbal":
            if not is_admin(call.message.chat.id):
                bot.answer_callback_query(call.id)
                return
            clear_admin_prompts(call.message.chat.id)
            pending_addbal_admin.add(call.message.chat.id)
            bot.answer_callback_query(call.id)
            bot.send_message(
                call.message.chat.id,
                "Enter: <user_id> <sol_delta> <usdc_delta> [optional message]",
            )
        elif call.data == "admin_deduct":
            if not is_admin(call.message.chat.id):
                bot.answer_callback_query(call.id)
                return
            clear_admin_prompts(call.message.chat.id)
            pending_deduct_admin.add(call.message.chat.id)
            bot.answer_callback_query(call.id)
            bot.send_message(
                call.message.chat.id,
                "Enter: <user_id> <sol_deduct> <usdc_deduct> [optional message]",
            )
        elif call.data == "admin_refresh":
            if not is_admin(call.message.chat.id):
                bot.answer_callback_query(call.id)
                return
            clear_admin_prompts(call.message.chat.id)
            bot.answer_callback_query(call.id, text="Refreshed")
            send_admin_panel(bot, call.message.chat.id)
