import telebot
from telebot import types

DEFAULT_WALLET = "cpYgZa7avPVqoWtbKjjL3fYqURfXF7KGDyanLwsci38"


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


def send_deposit_view(bot: telebot.TeleBot, chat_id: int, address: str = DEFAULT_WALLET):
    text = (
        "Here's your bot deposit address:\n\n"
        "📕 *Only Solana Based Tokens are accepted on this bot*\n\n"
        f"`{address}`\n\n"
        "Tap the button below to copy address 🔖"
    )
    bot.send_message(
        chat_id,
        text,
        parse_mode="Markdown",
        reply_markup=deposit_inline_keyboard(address),
    )


def send_balance_view(bot: telebot.TeleBot, chat_id: int, sol_val: str = "$0.00", usdc_val: str = "$0.00"):
    text = (
        "*YOUR TOKEN HOLDINGS ARE LISTED BELOW.*\n\n"
        f"*SOL  :* `{sol_val}`\n"
        f"*USDC :* `{usdc_val}`"
    )
    bot.send_message(
        chat_id,
        text,
        parse_mode="Markdown",
        reply_markup=balance_inline_keyboard(),
    )


def send_snipe_failed_view(bot: telebot.TeleBot, chat_id: int):
    text = (
        "🪷 *Snipe Failed!*\n\n"
        "You do not have enough USDC/SOL holdings, please deposit by clicking "
        "*DEPOSIT USDC/SOL* below to commence a new snipe."
    )
    bot.send_message(
        chat_id,
        text,
        parse_mode="Markdown",
        reply_markup=main_menu_keyboard(),
    )


def register_commands(bot: telebot.TeleBot):
    @bot.message_handler(commands=["start", "wallet"])
    def handle_wallet(message):
        send_deposit_view(bot, message.chat.id)
        bot.send_message(
            message.chat.id,
            "Choose an action below:",
            reply_markup=main_menu_keyboard(),
        )

    @bot.message_handler(commands=["deposit"])
    def handle_deposit(message):
        send_deposit_view(bot, message.chat.id)

    @bot.message_handler(commands=["balance"])
    def handle_balance_cmd(message):
        send_balance_view(bot, message.chat.id)

    @bot.message_handler(commands=["newsnipe"])
    def handle_newsnipe_cmd(message):
        send_snipe_failed_view(bot, message.chat.id)

    @bot.message_handler(commands=["withdraw"])
    def handle_withdraw_cmd(message):
        bot.send_message(
            message.chat.id,
            "*Withdraw USDC/SOL*\n\nSend the Solana destination address and amount to withdraw.",
            parse_mode="Markdown",
            reply_markup=main_menu_keyboard(),
        )

    @bot.message_handler(commands=["import"])
    def handle_import_cmd(message):
        bot.send_message(
            message.chat.id,
            "*Import External Wallet*\n\nSend the Solana wallet address you want to use.",
            parse_mode="Markdown",
            reply_markup=main_menu_keyboard(),
        )

    @bot.message_handler(commands=["fees"])
    def handle_fees(message):
        bot.send_message(
            message.chat.id,
            "*Fee & Slippage Settings*\n\n• Default Slippage: `1.0%`\n• Priority Fee: `Auto`",
            parse_mode="Markdown",
            reply_markup=main_menu_keyboard(),
        )

    @bot.message_handler(func=lambda m: m.text == "Deposit USDC/SOL")
    def handle_btn_deposit(message):
        send_deposit_view(bot, message.chat.id)

    @bot.message_handler(func=lambda m: m.text == "Withdraw USDC/SOL")
    def handle_btn_withdraw(message):
        handle_withdraw_cmd(message)

    @bot.message_handler(func=lambda m: m.text == "Check Balance")
    def handle_btn_balance(message):
        send_balance_view(bot, message.chat.id)

    @bot.message_handler(func=lambda m: m.text == "Import External Wallet")
    def handle_btn_import(message):
        handle_import_cmd(message)

    @bot.callback_query_handler(func=lambda call: True)
    def handle_callbacks(call):
        if call.data.startswith("copy_addr:"):
            addr = call.data.split(":", 1)[1]
            bot.answer_callback_query(call.id, text="Address ready to copy!")
            bot.send_message(call.message.chat.id, f"`{addr}`", parse_mode="Markdown")
        elif call.data == "new_snipe":
            bot.answer_callback_query(call.id, text="Checking balance...")
            send_snipe_failed_view(bot, call.message.chat.id)
