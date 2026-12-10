"""Credential-free views of the original model profile editor."""
from dataclasses import dataclass
from typing import Tuple

from src.models.ai_diagnostics import ProviderProfile


QT_DEFAULT_MAX_OUTPUT = 8192
TEST_ENGINES = ('原生 Agent', 'ZCode CLI')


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
    zcode_project_model: str = ''
    engine_results: Tuple[str, ...] = ()
    notice_state: str = 'info'
