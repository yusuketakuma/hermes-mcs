"""Shared public provider icons used only by chat presentation adapters."""
from __future__ import annotations

from typing import NamedTuple

PROVIDER_ASSETS = (
    ("anthropic", "Anthropic", "https://www.anthropic.com/images/icons/apple-touch-icon.png"),
    ("openai", "OpenAI", "https://avatars.githubusercontent.com/u/14957082?v=4"),
    ("jev", "Jev", "https://framerusercontent.com/images/aNFzSFxM4fjICmnibw7npfZjcQ.png"),
)


class ProviderLogoDisplay(NamedTuple):
    """Transport-neutral provider display facts plus its public logo URL."""
    key: str
    name: str
    state: str
    label: str
    mark: str | None
    image_url: str | None


def provider_logo_url(key):
    """The catalogued public logo URL for a provider, or None for the local mark."""
    return next((url for asset_key, _name, url in PROVIDER_ASSETS if asset_key == key), None)


def with_provider_logos(entries):
    """Attach the catalogued logo URL to each shared provider display entry."""
    return tuple(ProviderLogoDisplay(entry.key, entry.name, entry.state, entry.label,
                                     entry.mark, provider_logo_url(entry.key))
                 for entry in entries)
