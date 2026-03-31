from enum import Enum

class TransactionStatus(str, Enum):
    PENDING = "PENDING"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"

class PaymentMethod(str, Enum):
    CARD = "card"
    TRANSFER = "transfer"
