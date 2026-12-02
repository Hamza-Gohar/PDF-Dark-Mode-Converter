"""Core modules for eye-friendly dark mode PDF conversion."""

from .colors import THEMES, Theme, get_theme
from .converter import DarkModeConverter

__version__ = "0.2.0"
__all__ = ["THEMES", "Theme", "get_theme", "DarkModeConverter", "__version__"]
