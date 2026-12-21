from enum import Enum


class Channel(str, Enum):
    LOCAL = "local"
    TELEGRAM = "telegram"
    XIAOZHI = "xiaozhi"
    MAILRU = "mailru"
