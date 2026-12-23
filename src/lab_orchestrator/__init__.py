"""Zero-timeout 4-tier scientific multi-agent orchestrator."""

from .core import (
    DEFAULT_AGY_MODELS,
    STAGES_ORDER,
    CampaignRunner,
    resolve_agy_model,
)

__version__ = "0.1.0"
__all__ = [
    "__version__",
    "CampaignRunner",
    "DEFAULT_AGY_MODELS",
    "STAGES_ORDER",
    "resolve_agy_model",
]
