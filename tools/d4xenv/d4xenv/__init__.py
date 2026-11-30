"""Defects4X environment toolkit.

Declares what each benchmark case needs, probes it before the run, and keeps a
record of what was actually used, so environment failures can never be
mistaken for model failures again.
"""

__version__ = "1.0.0"

from .profiles import PROFILES, build_manifest          # noqa: F401
from .resolve import ExecutionPlan, resolve, container_network_flag  # noqa: F401
from .taxonomy import ENV_CATEGORIES, Attribution, classify          # noqa: F401

__all__ = [
    "PROFILES", "build_manifest", "ExecutionPlan", "resolve",
    "container_network_flag", "ENV_CATEGORIES", "Attribution", "classify",
]
