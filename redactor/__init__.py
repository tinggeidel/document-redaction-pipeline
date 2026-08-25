"""A document pipeline that splits, redacts, and routes carrier paperwork.

Public surface is deliberately small. Most callers want `pipeline.run`; the
stages underneath are importable so they can be tested and reused, not because
anyone needs to assemble them by hand.
"""

from .config import GENERIC_LTL, CarrierProfile, get_profile
from .models import Bundle, BundleClassification, MatchResult, RunSummary
from .pipeline import run

__all__ = [
    "run",
    "get_profile",
    "CarrierProfile",
    "GENERIC_LTL",
    "Bundle",
    "BundleClassification",
    "MatchResult",
    "RunSummary",
]

__version__ = "1.0.0"
