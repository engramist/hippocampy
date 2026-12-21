"""Phase 3 Cross-Machine Remote Sync Worker (local-only until transport enabled).

Runs deterministic sync ticks (`sync_once`) coordinating outbound flushing, inbound
envelope import (with two-phase ETag commit), inbound cancellation handling, automatic
verified agent acknowledgment publication, and outbound event polling — with periodic
unconditional reconciliation every `unconditional_every_n_polls` ticks.
"""
from __future__ import annotations

import logging
from typing import Any

from campy.brain.thalamus.handoff_remote import RemoteHandoffCoordinator

_logger = logging.getLogger(__name__)


class RemoteSyncWorker:
    """Deterministic sync orchestrator over a `RemoteHandoffCoordinator`."""

    def __init__(
        self,
        coordinator: RemoteHandoffCoordinator,
        *,
        unconditional_every_n_polls: int = 10,
    ) -> None:
        self.coordinator = coordinator
        self.unconditional_every_n_polls = max(1, int(unconditional_every_n_polls))
        self.tick_count: int = 0

    async def sync_once(self, *, force_unconditional: bool = False) -> dict[str, Any]:
        """Run one complete cross-machine sync pass."""
        self.tick_count += 1
        uncond = bool(force_unconditional) or (self.tick_count % self.unconditional_every_n_polls == 0)

        outbound = await self.coordinator.flush_outbound()
        inbound = await self.coordinator.poll_inbound(unconditional=uncond)
        cancels = await self.coordinator.poll_inbound_cancellations(unconditional=uncond)
        acks = await self.coordinator.publish_completed_acks()
        events = await self.coordinator.poll_outbound_events(unconditional=uncond)
        return {
            "tick": self.tick_count,
            "unconditional": uncond,
            "outbound": outbound,
            "inbound": inbound,
            "cancellations": cancels,
            "acks": acks,
            "events": events,
        }
