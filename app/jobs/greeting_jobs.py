"""Compatibility callback for the retired scheduled greetings job."""

from telegram.ext import ContextTypes


async def send_scheduled_greetings(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Ignore legacy invocations without consuming a greeting or recording a send.

    Neither contact mode permits unsolicited messages. Legacy auto is draft-only.
    """
