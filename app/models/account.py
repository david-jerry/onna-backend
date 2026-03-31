from typing import TYPE_CHECKING

from app.enums.auth import Role

from tortoise import fields
from tortoise.manager import Manager
from tortoise.queryset import QuerySet
from app.models.abstract import BaseModel
from app.models.mixins import TimestampMixin

if TYPE_CHECKING:
    from models.transactions import Transaction
    from models.orders import Order, WishlistItem
    from models.settings import NotificationSettings, UserSettings


# ---------------------------------------------------------------------------
# Managers
# ---------------------------------------------------------------------------

class ActiveUserManager(Manager):
    """
    Default manager for User.
    All standard queries (User.all(), User.filter(), User.get(), etc.)
    will automatically scope to active users only.
    """
    def get_queryset(self) -> QuerySet:
        return super().get_queryset().filter(is_active=True)


class VerifiedUserManager(Manager):
    """
    Named manager — access via User.verified.
    Scopes to active users whose email has been verified.
    """
    def get_queryset(self) -> QuerySet:
        return super().get_queryset().filter(is_active=True, email_verified=True)


class AdminUserManager(Manager):
    """
    Named manager — access via User.admins.
    Scopes to active admin users only.
    """
    def get_queryset(self) -> QuerySet:
        return super().get_queryset().filter(is_active=True, role=Role.ADMIN)


class AllUserManager(Manager):
    """
    Named manager — access via User.all_objects.
    Bypasses the default active filter. Use when you explicitly need
    deactivated users (e.g. admin panels, reactivation flows).
    """
    def get_queryset(self) -> QuerySet:
        return super().get_queryset()


class EnabledMFAManager(Manager):
    """
    Default manager for UserMFA.
    All standard queries scope to records where MFA is actually enabled.
    """
    def get_queryset(self) -> QuerySet:
        return super().get_queryset().filter(is_enabled=True)


class AllMFAManager(Manager):
    """
    Named manager — access via UserMFA.all_objects.
    Returns all MFA records regardless of enabled status.
    Use when you need to check or update disabled MFA records.
    """
    def get_queryset(self) -> QuerySet:
        return super().get_queryset()


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------

class User(BaseModel):
    email = fields.CharField(max_length=255, unique=True, index=True)
    hashed_password = fields.CharField(max_length=500, null=True)
    role = fields.CharEnumField(Role, default=Role.USER)
    is_active = fields.BooleanField(default=True)
    joined = fields.DatetimeField(auto_now_add=True)
    email_verified = fields.BooleanField(default=False)

    # --- Reverse relations ---
    # OneToOne (select_related in queries — single JOIN, always ≤1 row)
    mfa: fields.OneToOneRelation["UserMFA"]
    profile: fields.OneToOneRelation["Profile"]
    settings: fields.OneToOneRelation["UserSettings"]
    notification_settings: fields.OneToOneRelation["NotificationSettings"]

    # FK reverse / 1-to-many (prefetch_related in queries — variable row count)
    sso_accounts: fields.ReverseRelation["SSOAccount"]
    passkeys: fields.ReverseRelation["Passkey"]
    wishlists: fields.ReverseRelation["WishlistItem"]
    orders: fields.ReverseRelation["Order"]
    transactions: fields.ReverseRelation["Transaction"]

    # Named managers — escape hatches around the default active-only scope
    all_objects = AllUserManager()
    verified = VerifiedUserManager()
    admins = AdminUserManager()

    def __str__(self):
        return self.email

    async def get_all_transactions(self):
        """Fetches all transactions for the user, ideally prefetched."""
        return await self.transactions.all()  # type: ignore

    async def get_all_orders(self):
        """Fetches all orders for the user, ideally prefetched."""
        return await self.orders.all()  # type: ignore

    async def get_wishlist_items(self):
        """Fetches all wishlist items for the user, ideally prefetched."""
        return await self.wishlists.all()  # type: ignore

    async def mfa_enabled(self) -> bool:
        """
        Async check for MFA.
        Intentionally uses all_objects (via direct model access) so a
        disabled MFA record isn't silently invisible.
        """
        mfa_record = await UserMFA.all_objects.filter(user=self).first()
        return mfa_record is not None and mfa_record.is_enabled

    async def fullname(self) -> str:
        """
        Fetches profile info asynchronously.
        If profile was already loaded via select_related("profile"),
        this resolves from cache with no extra DB round-trip.
        """
        user_profile = await self.profile.get_or_none()  # type: ignore
        if user_profile and (user_profile.first_name or user_profile.last_name):
            return f"{user_profile.first_name} {user_profile.last_name}".strip()
        return self.email

    # Role checks are synchronous — they only read the local `role` field
    @property
    def is_admin(self) -> bool:
        return self.role == Role.ADMIN

    @property
    def is_moderator(self) -> bool:
        return self.role in (Role.ADMIN, Role.MODERATOR)

    @property
    def is_staff(self) -> bool:
        return self.role in (Role.ADMIN, Role.MODERATOR, Role.STAFF)

    class Meta:  # type: ignore
        table = "user"
        manager = ActiveUserManager()  # scopes all default queries to active users


class Profile(BaseModel, TimestampMixin):
    user = fields.OneToOneField(
        "models.User", related_name="profile", on_delete=fields.CASCADE
    )
    first_name = fields.CharField(max_length=100, null=True)
    last_name = fields.CharField(max_length=100, null=True)
    image = fields.CharField(max_length=1500, null=True)
    image_public_id = fields.CharField(max_length=500, null=True)
    bio = fields.TextField(null=True)

    def __str__(self):
        return f"{self.first_name} {self.last_name}".strip() or self.user.email  # type: ignore

    class Meta:  # type: ignore
        table = "user_profile"
        # No custom manager — Profile rows are always valid if their FK exists.
        # Inactive user filtering happens at the User level.


class SSOAccount(BaseModel, TimestampMixin):
    user = fields.ForeignKeyField(
        "models.User", related_name="sso_accounts", on_delete=fields.CASCADE
    )
    provider = fields.CharField(max_length=50)
    provider_id = fields.CharField(max_length=255, unique=True)

    class Meta:  # type: ignore
        table = "sso_account"


class Passkey(BaseModel, TimestampMixin):
    user = fields.ForeignKeyField(
        "models.User", related_name="passkeys", on_delete=fields.CASCADE
    )
    credential_id = fields.BinaryField()
    public_key = fields.BinaryField()
    sign_count = fields.IntField(default=0)
    device_name = fields.CharField(max_length=255, null=True)
    transport = fields.CharField(max_length=50, null=True, default=None)

    def __str__(self):
        return self.device_name or "Unnamed Passkey"

    class Meta:  # type: ignore
        table = "user_passkey"


class UserMFA(BaseModel, TimestampMixin):
    user = fields.OneToOneField(
        "models.User", related_name="mfa", on_delete=fields.CASCADE
    )
    is_enabled = fields.BooleanField(default=False)
    totp_secret = fields.CharField(max_length=255, null=True)
    backup_codes = fields.TextField(null=True)  # list of hashed backup codes

    # Named manager to bypass the default enabled-only scope
    all_objects = AllMFAManager()

    def __str__(self):
        return f"MFA for {self.user_id} - {'Enabled' if self.is_enabled else 'Disabled'}"  # type: ignore

    class Meta:  # type: ignore
        table = "user_mfa"
        manager = EnabledMFAManager()  # UserMFA.get(), .filter(), .all() → enabled only
