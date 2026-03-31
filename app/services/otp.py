import base64
import io
import json

import pyotp
from app.utils.encryption import encrypt_message, decrypt_message
import qrcode
import qrcode.image.svg
from app.core.config import settings

class OTP:
    issuer: str = settings.PROJECT_NAME  # For authenticator app display
    @staticmethod
    def generate_secret(email: str) -> tuple[str, str]:
        secret = pyotp.random_base32()
        enc_sec = encrypt_message(secret)
        otpauth = pyotp.totp.TOTP(secret).provisioning_uri(name=email, issuer_name=OTP.issuer)
        return enc_sec, otpauth # type: ignore

    @staticmethod
    def get_totp(secret: str) -> pyotp.TOTP:
        decrypted_secret = decrypt_message(secret)
        return pyotp.TOTP(decrypted_secret, issuer=OTP.issuer) # type: ignore

    @staticmethod
    def verify_otp(secret: str, otp: str) -> bool:
        if not otp or not otp.strip():
            return False

        totp = OTP.get_totp(secret)
        return totp.verify(otp)

    @staticmethod
    def generate_backup_codes(count: int = 10) -> str:
        codes = set()
        while len(codes) < count:
            codes.add(pyotp.random_base32()[:8])
        backup_codes = list(codes)
        json_backup_codes = json.dumps(backup_codes)
        return encrypt_message(json_backup_codes) # type: ignore

    @staticmethod
    def decrypt_backup_codes(encrypted_codes: str) -> list[str]:
        decrypted_json = decrypt_message(encrypted_codes)
        return json.loads(decrypted_json)

    @staticmethod
    def verify_code(token: str, secret: str, backup_codes: str) -> tuple[bool, str | None]:
        # 1. First check if the token is a valid TOTP code
        if OTP.verify_otp(secret, token):
            return True, None

        # 2. If not, check if it's a valid backup code
        backup_codes_list = OTP.decrypt_backup_codes(backup_codes)
        if token in backup_codes_list:
            backup_codes_list.remove(token)  # Invalidate the used backup code

            # 3 check if the backup codes list is empty after removal, if so, we can return True without saving since all codes are used up
            if not backup_codes_list:
                encrypted_backup_codes = OTP.generate_backup_codes(10)
                return True, encrypted_backup_codes
            # Encrypt and save the updated backup codes list back to the database
            encrypted_backup_codes = encrypt_message(json.dumps(backup_codes_list))
            return True, encrypted_backup_codes # type: ignore
        return False, None

    @staticmethod
    def generate_qr_code(otpauth: str) -> bytes:
        factory = qrcode.image.svg.SvgPathImage
        img = qrcode.make(otpauth, version=1, error_correction=qrcode.ERROR_CORRECT_L, box_size=10, border=3, image_factory=factory)
        img_buffer = io.BytesIO()
        img.save(img_buffer)
        img_buffer.seek(0)

        return "data:image/svg+xml;base64," + base64.b64encode(img_buffer.getvalue()).decode("utf-8") # type: ignore
