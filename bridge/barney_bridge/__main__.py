"""python -m barney_bridge"""

import logging
import os


def prepare_environment() -> None:
    # The bridge reads config.env itself. Drop bootstrap credentials before
    # importing the agent SDK or spawning any project tools.
    for key in ("BARNEY_TELEGRAM_BOT_TOKEN", "TELEGRAM_BOT_TOKEN"):
        os.environ.pop(key, None)


def main() -> None:
    prepare_environment()
    # RetryAfter.retry_after as a timedelta, the future default.
    os.environ.setdefault("PTB_TIMEDELTA", "1")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # httpx logs request URLs, and Telegram URLs contain the bot token.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    from .bot import Bridge
    from .config import load

    Bridge(load()).run()


if __name__ == "__main__":
    main()
