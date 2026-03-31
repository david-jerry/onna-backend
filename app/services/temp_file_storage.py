import os
import uuid
import shutil
from pathlib import Path
from fastapi import UploadFile

class FileStorageService:
    def __init__(self, base_dir: str = "temp_uploads", base_url: str = "/temp"):
        self.base_dir = Path(base_dir)
        self.base_url = base_url
        # Ensure the directory exists on initialization
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def save_temporary(self, upload_file: UploadFile) -> str:
        """
        Saves the UploadFile to disk and returns the absolute string path.
        """
        filename = upload_file.filename if upload_file.filename is not None else ""
        file_ext = Path(filename).suffix
        unique_name = f"{uuid.uuid4()}{file_ext}"
        target_path = self.base_dir / unique_name

        with target_path.open("wb") as buffer:
            shutil.copyfileobj(upload_file.file, buffer)
            
        return str(target_path.absolute())

    def get_public_url(self, file_path: str) -> str:
        """
        Converts a local absolute path into a relative URL for the user.
        """
        filename = os.path.basename(file_path)
        return f"{self.base_url}/{filename}"

    def delete_file(self, file_path: str):
        """
        Removes the file from disk. Call this after Cloudinary upload is done.
        """
        try:
            if os.path.exists(file_path):
                os.remove(file_path)
        except OSError as e:
            print(f"Error deleting file {file_path}: {e}")

# Global instance to be used across the app
storage_service = FileStorageService()