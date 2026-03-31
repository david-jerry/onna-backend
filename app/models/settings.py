import uuid
from app.enums.settings import Theme, Language, AuthorizationPreference


from tortoise import fields, models
from app.models.abstract import BaseModel
from app.models.mixins import TimestampMixin

class UserSettings(BaseModel, TimestampMixin):
    # Reference the User by UUID as well
    user = fields.OneToOneField("models.User", related_name="settings", on_delete=fields.CASCADE)

    theme = fields.CharEnumField(Theme, default=Theme.SYSTEM)
    language = fields.CharEnumField(Language, default=Language.EN)
    private_mode = fields.BooleanField(default=False)
    auth_preference = fields.CharEnumField(AuthorizationPreference, default=AuthorizationPreference.PASSWORD)

    def __str__(self):
        return f"Settings for {self.user.email}"

    class Meta: # type: ignore
        table = "user_settings"

class NotificationSettings(BaseModel, TimestampMixin):
    user = fields.OneToOneField("models.User", related_name="notification_settings", on_delete=fields.CASCADE)

    email_notifications = fields.BooleanField(default=True)
    push_notifications = fields.BooleanField(default=True)
    marketing_emails = fields.BooleanField(default=False)

    def __str__(self):
        return f"Notification Settings for {self.user.email}"

    class Meta: # type: ignore
        table = "notification_settings"


