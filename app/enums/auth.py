from enum import Enum


class Role(str, Enum):
    ADMIN = "ADMIN"
    MODERATOR = "MODERATOR"
    STAFF = "STAFF"
    USER = "USER"



