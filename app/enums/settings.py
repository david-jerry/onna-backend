from enum import Enum


class Theme(str, Enum):
    DARK = "DARK"
    LIGHT = "LIGHT"
    SYSTEM = "SYSTEM"

class Language(str, Enum):
    AUTO = "AUTO"
    EN = "EN"
    ES = "ES"
    GB = "GB"
    FR = "FR"
    DE = "DE"

class AuthorizationPreference(str, Enum):
    MAGIC = "MAGIC"
    PASSWORD = "PASSWORD"
    MFA = "MFA"
    PASSKEY = "PASSKEY"

