"""Core modules for eye-friendly dark mode PDF and DOCX conversion."""

from .colors import THEMES, Theme, get_theme
from .converter import DarkModeConverter
from .docx_converter import DocxDarkModeConverter, EncryptedDocxError
from .progress import ProgressUpdate

__version__ = "0.3.0"
__all__ = [
    "THEMES",
    "Theme",
    "get_theme",
    "DarkModeConverter",
    "DocxDarkModeConverter",
    "EncryptedDocxError",
    "ProgressUpdate",
    "__version__",
]
