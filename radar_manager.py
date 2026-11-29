import json
import os
import threading

_RADAR_STATE_FILE = os.getenv("RADAR_STATE_FILE", "radar_messages.json")
_LOCK = threading.Lock()


def _load_state() -> dict:
    if not os.path.exists(_RADAR_STATE_FILE):
        return {}
    try:
        with open(_RADAR_STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_state(data: dict) -> None:
    tmp_path = f"{_RADAR_STATE_FILE}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp_path, _RADAR_STATE_FILE)


def delete_previous_radar_alerts(bot, chat_id) -> None:
    """Delete previously tracked radar alert message(s) in chat_id before sending a new one."""
    chat_key = str(chat_id)
    with _LOCK:
        state = _load_state()
        msg_ids = state.get(chat_key, [])
        if not isinstance(msg_ids, list):
            msg_ids = [msg_ids] if msg_ids is not None else []
        state[chat_key] = []
        _save_state(state)

    for mid in msg_ids:
        try:
            bot.delete_message(chat_id, int(mid))
        except Exception:
            # Message may already be deleted, too old, or inaccessible; keep going safely
            pass


def send_radar_alert(bot, chat_id, text: str, **send_kwargs):
    """Delete prior radar alert(s) in chat_id, send the new radar alert, and save its message_id."""
    delete_previous_radar_alerts(bot, chat_id)
    sent_msg = bot.send_message(chat_id, text, **send_kwargs)

    chat_key = str(chat_id)
    with _LOCK:
        state = _load_state()
        state[chat_key] = [sent_msg.message_id]
        _save_state(state)

    return sent_msg
