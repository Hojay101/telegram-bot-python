from telebot import TeleBot
from telebot.types import BotCommand, Message


def register_commands(bot: TeleBot):
    """Register bot commands with Telegram and attach command handlers."""
    commands = [
        BotCommand("start", "Start the bot"),
        BotCommand("hello", "Hello"),
        BotCommand("wallet", "Check wallet balance"),
        BotCommand("fees", "View or update fee settings"),
    ]
    bot.set_my_commands(commands)

    @bot.message_handler(commands=["wallet"])
    def handle_wallet(message: Message):
        bot.reply_to(
            message,
            "Wallet check is active. Add your RPC and wallet address lookup here.",
        )

    @bot.message_handler(commands=["fees"])
    def handle_fees(message: Message):
        bot.reply_to(
            message,
            "Fee settings are active. Configure your slippage and priority fees here.",
        )
