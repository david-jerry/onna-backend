from tortoise import fields
from app.models.abstract import BaseModel
from app.models.mixins import TimestampMixin
from app.enums.transactions import TransactionStatus, PaymentMethod # e.g., PENDING, SUCCESS, FAILED

class Transaction(BaseModel, TimestampMixin):
    user = fields.ForeignKeyField("models.User", related_name="transactions")
    # Link to either a standard Order or a Commercial Request
    order = fields.ForeignKeyField("models.Order", related_name="payments", null=True)

    amount = fields.DecimalField(max_digits=12, decimal_places=2)
    reference = fields.CharField(max_length=255, unique=True) # Payment Gateway Ref
    status = fields.CharEnumField(TransactionStatus, default=TransactionStatus.PENDING)
    payment_method = fields.CharEnumField(PaymentMethod, default=PaymentMethod.CARD) # e.g., "card", "transfer"

    # To satisfy your "Audit" requirement
    is_milestone_deposit = fields.BooleanField(default=False) # True if this is the 70% payment
    is_final_settlement = fields.BooleanField(default=False) # True if this is the 30% payment

    @staticmethod
    async def get_total_sales_audit():
        # Sum of all successful transactions across the entire platform
        total = await Transaction.filter(status=TransactionStatus.SUCCESS).all()
        return sum(t.amount for t in total)

    class Meta: # type: ignore
        table = "transactions"
        ordering = ["-created_at"]
