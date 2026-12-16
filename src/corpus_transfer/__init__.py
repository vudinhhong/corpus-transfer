"""corpus-transfer: mapping-aware conversion and verification of annotated text corpora."""

__version__ = "0.2.1"

from .api import apply_mapping, diff, load, verify, write  # noqa: E402

__all__ = ["__version__", "apply_mapping", "diff", "load", "verify", "write"]
