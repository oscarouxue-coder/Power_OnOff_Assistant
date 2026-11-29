"""Credential-free views of the original model profile editor."""
from dataclasses import dataclass
from typing import Tuple

from src.models.ai_diagnostics import ProviderProfile


QT_DEFAULT_MAX_OUTPUT = 8192


@dataclass(frozen=True)
class ModelSettingsView:
    profiles: Tuple[ProviderProfile, ...]
    profile: ProviderProfile
    context_tokens: int
    context_source: str
    draft: bool = False
    notice: str = ''
    model_ids: Tuple[str, ...] = ()
    review_field: str = ''
    zcode_path: str = ''
    zcode_follow_project: bool = True
    zcode_project_model: str = ''
    engine_results: Tuple[str, ...] = ()
