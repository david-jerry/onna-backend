import aiosmtplib

from email.message import EmailMessage
from pathlib import Path
from typing import Any, Optional
from jinja2 import Environment, FileSystemLoader, select_autoescape

from app.core.config import settings
from app.core.logging import CLogger

class EmailService:
    """Service for sending emails via aiosmtplib using Jinja2 templates."""

    def __init__(self) -> None:
        # Setup Jinja2 environment
        template_path = Path(__file__).parent.parent / "templates" / "email"
        self.jinja_env = Environment(
            loader=FileSystemLoader(template_path),
            autoescape=select_autoescape(['html', 'xml'])
        )

    def _render_template(self, template_name: str, **kwargs: Any) -> str:
        template = self.jinja_env.get_template(template_name)
        return template.render(project_name=settings.PROJECT_NAME, **kwargs)

    async def send_password_reset_email(
        self,
        recipient_email: str,
        reset_token: str,
        user_name: str = "User",
        frontend_url: Optional[str] = None,
        is_subscribed: bool = False,
        unsubscribe_url: Optional[str] = None
    ) -> bool:
        base_url = frontend_url or settings.FRONTEND_URL or "http://localhost:3000"
        reset_url = f"{base_url}/auth/reset-password?token={reset_token}"

        html_body = self._render_template(
            "reset_password.html",
            user_name=user_name,
            reset_url=reset_url,
            frontend_url=base_url,
            is_subscribed=is_subscribed,
            unsubscribe_url=unsubscribe_url
        )

        return await self._send_async_email(
            recipient_email,
            f"Password Reset - {settings.PROJECT_NAME}",
            html_body
        )

    async def send_magic_link_email(
        self,
        recipient_email: str,
        magic_url: str,
        user_name: str = "User",
        frontend_url: Optional[str] = None,
        is_subscribed: bool = False,
        unsubscribe_url: Optional[str] = None
    ) -> bool:
        """
        Sends a passwordless login link (Magic Link) to the user.

        Args:
            recipient_email (str): Target email address.
            magic_url (str): The pre-constructed callback URL containing email/token.
            user_name (str): The recipient's name or email prefix.
            frontend_url (Optional[str]): Override for the frontend base URL.
            is_subscribed (bool): Whether to show unsubscribe footer.
            unsubscribe_url (Optional[str]): Link for unsubscription.
        """
        base_url = frontend_url or settings.FRONTEND_URL or "http://localhost:3000"

        html_body = self._render_template(
            "magic_email.html",
            user_name=user_name,
            magic_url=magic_url,
            frontend_url=base_url,
            is_subscribed=is_subscribed,
            unsubscribe_url=unsubscribe_url
        )

        return await self._send_async_email(
            recipient_email,
            f"Your Login Link - {settings.PROJECT_NAME}",
            html_body
        )

    async def send_email_verification_email(
        self,
        recipient_email: str,
        verification_token: str,
        user_name: str = "User",
        frontend_url: Optional[str] = None,
        is_subscribed: bool = False,
        unsubscribe_url: Optional[str] = None
    ) -> bool:
        base_url = frontend_url or settings.FRONTEND_URL or "http://localhost:3000"
        verification_url = f"{base_url}/auth/verify-email?token={verification_token}"

        html_body = self._render_template(
            "email_verification.html",
            user_name=user_name,
            verification_url=verification_url,
            frontend_url=base_url,
            is_subscribed=is_subscribed,
            unsubscribe_url=unsubscribe_url
        )

        return await self._send_async_email(
            recipient_email,
            f"Verify Your Email - {settings.PROJECT_NAME}",
            html_body
        )

    async def _send_async_email(self, recipient_email: str, subject: str, html_body: str) -> bool:
        message = EmailMessage()
        message["From"] = settings.EMAIL_FROM
        message["To"] = recipient_email
        message["Subject"] = subject
        message.set_content(html_body, subtype="html")

        # Build SMTP kwargs based on port — never pass both use_tls and start_tls
        # Port 465 → SSL from the first byte (use_tls=True)
        # Port 587 → plain connection upgraded via STARTTLS (start_tls=True)
        smtp_kwargs: dict = {
            "hostname": settings.EMAIL_HOST,
            "port": settings.EMAIL_PORT,
            "username": settings.EMAIL_USER,
            "password": settings.EMAIL_PASSWORD,
            "timeout": 10.0,
        }

        if settings.EMAIL_PORT == 465:
            smtp_kwargs["use_tls"] = True
        else:
            smtp_kwargs["start_tls"] = True

        # Temporarily add this at the top of _send_async_email before the try block
        CLogger.info(f"SMTP config → host={settings.EMAIL_HOST} port={settings.EMAIL_PORT} user={settings.EMAIL_USER} use_tls={settings.EMAIL_USE_TLS}")

        try:
            CLogger.info(f"Connecting to SMTP {settings.EMAIL_HOST}:{settings.EMAIL_PORT}")
            await aiosmtplib.send(message, **smtp_kwargs)
            CLogger.info(f"Email sent: '{subject}' → {recipient_email}")
            return True
        except aiosmtplib.SMTPConnectError as e:
            CLogger.error(f"SMTP connection failed: {e}")
            return False
        except aiosmtplib.SMTPAuthenticationError as e:
            CLogger.error(f"SMTP authentication failed — check credentials or App Password: {e}")
            return False
        except aiosmtplib.SMTPException as e:
            CLogger.error(f"SMTP error ({type(e).__name__}): {e}")
            return False
        except Exception as e:
            CLogger.error(f"Unexpected email error: {e}")
            return False

email_service = EmailService()
