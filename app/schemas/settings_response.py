"""
app/schemas/settings.py

Pydantic schemas for UserSettings and NotificationSettings.
"""
from typing import Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from app.enums.settings import AuthorizationPreference, Language, Theme


# ---------------------------------------------------------------------------
# User Settings
# ---------------------------------------------------------------------------

class UserSettingsBase(BaseModel):
    theme: Theme = Theme.SYSTEM
    language: Language = Language.EN
    private_mode: bool = False
    authorization_preference: AuthorizationPreference = AuthorizationPreference.PASSWORD


class UserSettingsRead(UserSettingsBase):
    id: UUID
    user_id: UUID

    model_config = ConfigDict(from_attributes=True)


class UserSettingsUpdate(BaseModel):
    theme: Optional[Theme] = None
    language: Optional[Language] = None
    private_mode: Optional[bool] = None
    authorization_preference: Optional[AuthorizationPreference] = AuthorizationPreference.PASSWORD

    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------------------------
# Notification Settings
# ---------------------------------------------------------------------------

class NotificationSettingsBase(BaseModel):
    email_notifications: bool = True
    push_notifications: bool = True
    marketing_emails: bool = False


class NotificationSettingsRead(NotificationSettingsBase):
    id: UUID
    user_id: UUID

    model_config = ConfigDict(from_attributes=True)


class NotificationSettingsUpdate(BaseModel):
    email_notifications: Optional[bool] = None
    push_notifications: Optional[bool] = None
    marketing_emails: Optional[bool] = None

    model_config = ConfigDict(from_attributes=True)
