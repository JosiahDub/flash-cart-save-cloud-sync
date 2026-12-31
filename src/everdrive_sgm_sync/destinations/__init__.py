"""Destination registry and factory for multi-destination save syncing."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .base import RtcSidecarStore, SaveDestination, SyncAction, SyncContext, SyncReport, SyncStateStore
from .one_retro import OneRetroDestination
from .retrosavemanager import RetroSaveManagerDestination
from .webdav import WebDavClient, WebDavDestination

if TYPE_CHECKING:
    from ..config import DestinationConfig, SyncConfig

SUPPORTED_DESTINATION_TYPES = ("retrosavemanager", "1retro", "webdav")


def create_destination(dest_cfg: DestinationConfig, global_cfg: SyncConfig) -> SaveDestination:
    """Instantiate the concrete SaveDestination for `dest_cfg`."""
    kind = dest_cfg.dest_type.strip().lower()
    if kind in ("retrosavemanager", "rsm", "sgm", "sgm-helper"):
        return RetroSaveManagerDestination(dest_cfg, global_cfg)
    if kind in ("1retro", "oneretro", "one-retro"):
        return OneRetroDestination(dest_cfg, global_cfg)
    if kind == "webdav":
        return WebDavDestination(dest_cfg, global_cfg)
    raise ValueError(
        f"Unsupported destination type '{dest_cfg.dest_type}'. "
        f"Supported types: {', '.join(SUPPORTED_DESTINATION_TYPES)}"
    )


__all__ = [
    "OneRetroDestination",
    "RetroSaveManagerDestination",
    "RtcSidecarStore",
    "SUPPORTED_DESTINATION_TYPES",
    "SaveDestination",
    "SyncAction",
    "SyncContext",
    "SyncReport",
    "SyncStateStore",
    "WebDavClient",
    "WebDavDestination",
    "create_destination",
]
