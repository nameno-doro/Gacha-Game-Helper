"""Safe foreground-only macro recording and playback."""
from .models import Macro, MacroAction, MacroMeta, WindowSignature
from .runtime import MacroTaskHandle
from .storage import MacroFormatError, load_macro, save_macro

__all__ = ["Macro", "MacroAction", "MacroMeta", "WindowSignature", "MacroTaskHandle", "MacroFormatError", "load_macro", "save_macro"]
