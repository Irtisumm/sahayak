"""Hermes model-provider plugin: Sahayak Model Bridge (loopback).

Uses Hermes' supported provider-plugin contract — no upstream edits. Hermes
talks OpenAI-compatible JSON to Sahayak's bridge, which owns provider selection,
credentials, bounds and error handling.
"""

from providers import register_provider
from providers.base import ProviderProfile

sahayak = ProviderProfile(
    name="sahayak-bridge",
    aliases=("sahayak",),
    display_name="Sahayak Bridge",
    description="Loopback bridge to Sahayak's LiteLLM adapter (explicit, bounded)",
    env_vars=("SAHAYAK_BRIDGE_TOKEN",),
    base_url="http://127.0.0.1:8791/v1",
    auth_type="api_key",
    # The bridge answers with a single JSON body, not SSE.
    supports_streaming=False,
    # Exactly one Hermes-visible model is accepted. A provider/model fallback
    # would make the manifest's executed-model evidence ambiguous.
    fallback_models=(),
)

register_provider(sahayak)
