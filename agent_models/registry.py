"""Host-managed provider/model metadata and explicit capability discovery."""
from __future__ import annotations

import copy
import threading
from dataclasses import replace

from .contracts import CAPABILITIES, ModelInfo, ProviderInfo


class ModelRegistry:
    def __init__(self):
        self._providers: dict[str, ProviderInfo] = {}
        self._models: dict[tuple[str,str], ModelInfo] = {}
        self._lock = threading.RLock()

    def register_provider(self, provider: ProviderInfo) -> None:
        if not isinstance(provider,ProviderInfo): raise ValueError('invalid provider')
        with self._lock:
            if provider.provider_id in self._providers: raise ValueError('provider already registered')
            self._providers[provider.provider_id] = copy.deepcopy(provider)

    def register_model(self, model: ModelInfo) -> None:
        if not isinstance(model,ModelInfo): raise ValueError('invalid model')
        with self._lock:
            if model.provider_id not in self._providers: raise ValueError('provider not registered')
            key = (model.provider_id,model.model_id)
            if key in self._models: raise ValueError('model already registered')
            self._models[key] = copy.deepcopy(model)

    def set_provider_availability(self, provider_id: str, available: bool | None) -> None:
        if available is not None and not isinstance(available,bool): raise ValueError('invalid availability')
        with self._lock: self._providers[provider_id] = replace(self._providers[provider_id],available=available)

    def set_model_availability(self, provider_id: str, model_id: str, available: bool | None) -> None:
        if available is not None and not isinstance(available,bool): raise ValueError('invalid availability')
        with self._lock:
            key = (provider_id,model_id); self._models[key] = replace(self._models[key],available=available)

    def providers(self) -> list[ProviderInfo]:
        with self._lock: return [copy.deepcopy(self._providers[k]) for k in sorted(self._providers)]

    def discover(self, *, required: frozenset[str] = frozenset(), min_context: int | None = None,
                 available_only: bool = True) -> list[tuple[ProviderInfo,ModelInfo]]:
        if not isinstance(required,frozenset) or not required.issubset(CAPABILITIES): raise ValueError('invalid capabilities')
        if min_context is not None and (not isinstance(min_context,int) or isinstance(min_context,bool) or min_context < 1): raise ValueError('invalid context')
        with self._lock:
            rows = []
            for key, model in sorted(self._models.items()):
                provider = self._providers[model.provider_id]
                if available_only and (provider.available is not True or model.available is not True): continue
                if any(getattr(model.capabilities,cap) is not True for cap in required): continue
                if min_context is not None and (model.context_window is None or model.context_window < min_context): continue
                rows.append((copy.deepcopy(provider),copy.deepcopy(model)))
            return rows
