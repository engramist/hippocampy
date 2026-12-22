"""Graph-backed Cross-Machine Handoff Coordinator (Phase 1 — Local-Only Foundations).

All durable state (Installations, RemoteAgents, RemoteDeliveries, RemoteEvents) lives in
Oxigraph (Principle 2: zero shadow stores). Implements:
- Global canonical agent identities (`<installation_id>/<agent_id>`).
- Explicit Ed25519 trust enrollment, key rotation (with dual-key grace window), and revocation.
- Per-destination outbound policies (`denied` | `approve_each` | `auto`) + secret scrubbing.
- Idempotent publication (`find_envelope_by_message_id` crash-before-save recovery).
- Idempotent inbound import + replay/tamper rejection (`RemoteEvent` deduplication).
- Separate transport delivery (`PUBLISHED` -> `DELIVERED`) vs. agent acknowledgment (`ACKNOWLEDGED`).
  A destination daemon NEVER manufactures an agent acknowledgment.
"""
from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from campy.brain.brainstem.handoff_crypto import (
    Ed25519KeyPair,
    public_key_fingerprint,
    verify_signed_payload,
)
from campy.brain.brainstem.handoff_transport import (
    OUTBOUND_POLICIES,
    SCHEMA_VERSION,
    HandoffTransport,
    format_global_agent_id,
    parse_global_agent_id,
    validate_installation_id,
)
from campy.brain.brainstem.secret_scrubber import scrub_secrets
from campy.brain.hippocampus.graph.oxigraph_client import generate_ulid, mint_uri
from campy.brain.thalamus.handoff_bus import HandoffBus, HandoffBusError

_logger = logging.getLogger(__name__)

_PREFIX = "PREFIX campy: <https://campy.dev/ns#>\n"


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime | str | None) -> str:
    if dt is None:
        return _utcnow().isoformat()
    return dt.isoformat() if hasattr(dt, "isoformat") else str(dt)


def _escape_sparql(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r")


class RemoteHandoffCoordinator:
    """Orchestrates cross-machine directory sync, trust, outbox/inbox, and idempotent events."""

    def __init__(
        self,
        db: Any,
        transport: HandoffTransport,
        *,
        local_installation_id: str,
        display_name: str,
        key_pair: Ed25519KeyPair,
        clock: Callable[[], datetime] = _utcnow,
        bus: HandoffBus | None = None,
        register_local: bool = True,
    ) -> None:
        self.db = db
        self.transport = transport
        self.installation_id = validate_installation_id(local_installation_id)
        self.display_name = display_name.strip() or self.installation_id
        self.key_pair = key_pair
        self.clock = clock
        self.bus = bus or HandoffBus(db, clock=clock)
        if register_local:
            self._ensure_local_installation()

    # ------------------------------------------------------------------
    # Graph helpers (Oxigraph single source of truth)
    # ------------------------------------------------------------------

    @staticmethod
    def _decode_term(val: Any) -> Any:
        if hasattr(val, "datatype") and hasattr(val, "value"):
            dt = str(getattr(val.datatype, "value", val.datatype))
            raw = val.value
            if dt.endswith("#boolean"):
                return raw.lower() == "true"
            if dt.endswith("#integer") or dt.endswith("#long") or dt.endswith("#int"):
                try:
                    return int(raw)
                except ValueError:
                    return raw
            return raw
        return val

    def _get_node(self, table: str, pk_field: str, pk_value: str) -> dict[str, Any] | None:
        uri = mint_uri(table, pk_value)
        rows = list(self.db.execute(
            _PREFIX + f"SELECT ?p ?o WHERE {{ <{uri}> ?p ?o . }}"
        ) or [])
        if not rows:
            return None
        out: dict[str, Any] = {}
        ns = "https://campy.dev/ns#"
        for r in rows:
            pred = (str(r[0]) if not isinstance(r, dict) else str(r["p"])).strip("<>")
            val = self._decode_term(r[1] if not isinstance(r, dict) else r["o"])
            if pred.startswith(ns):
                out[pred[len(ns):]] = val
        return out if pk_field in out else None

    def _upsert_node(self, table: str, pk_field: str, props: dict[str, Any]) -> str:
        """Replace all scalar properties on a node cleanly (no RDF multi-valued leftovers)."""
        pk_value = str(props[pk_field])
        uri = mint_uri(table, pk_value)
        if hasattr(self.db, "store"):
            from pyoxigraph import NamedNode

            subj = NamedNode(uri)
            for k in props:
                pred = NamedNode(f"https://campy.dev/ns#{k}")
                for q in list(self.db.store.quads_for_pattern(subj, pred, None, None)):
                    self.db.store.remove(q)
        self.db.write_node(table, props)
        return uri

    def _ensure_local_installation(self) -> None:
        now = self.clock()
        self._upsert_node("Installation", "installation_id", {
            "installation_id": self.installation_id,
            "display_name": self.display_name,
            "public_key_pem": self.key_pair.public_key_pem,
            "key_fingerprint": self.key_pair.fingerprint,
            "trusted": True,
            "is_local": True,
            "outbound_policy": "auto",
            "transport_name": self.transport.name,
            "last_seen_at": now,
            "updated_at": now,
        })

    # ------------------------------------------------------------------
    # Installation trust, key rotation, revocation & directory sync
    # ------------------------------------------------------------------

    def get_installation(self, installation_id: str) -> dict[str, Any] | None:
        return self._get_node("Installation", "installation_id", validate_installation_id(installation_id))

    def get_remote_agent(self, global_agent_id: str) -> dict[str, Any] | None:
        inst, aid = parse_global_agent_id(global_agent_id)
        return self._get_node("RemoteAgent", "global_agent_id", f"{inst}/{aid}")

    def get_delivery(self, message_id: str) -> dict[str, Any] | None:
        return self._get_node("RemoteDelivery", "message_id", message_id)

    def list_installations(self) -> list[dict[str, Any]]:
        """Explicit SPARQL read of all Installation nodes (Principle 2)."""
        rows = list(self.db.execute(
            _PREFIX + """
            SELECT ?installation_id ?display_name ?public_key_pem ?key_fingerprint
                   ?previous_public_key_pem ?trusted ?is_local ?outbound_policy
                   ?transport_name ?revoked_at ?last_seen_at ?updated_at WHERE {
              ?i a campy:Installation ; campy:installation_id ?installation_id .
              OPTIONAL { ?i campy:display_name ?display_name }
              OPTIONAL { ?i campy:public_key_pem ?public_key_pem }
              OPTIONAL { ?i campy:key_fingerprint ?key_fingerprint }
              OPTIONAL { ?i campy:previous_public_key_pem ?previous_public_key_pem }
              OPTIONAL { ?i campy:trusted ?trusted }
              OPTIONAL { ?i campy:is_local ?is_local }
              OPTIONAL { ?i campy:outbound_policy ?outbound_policy }
              OPTIONAL { ?i campy:transport_name ?transport_name }
              OPTIONAL { ?i campy:revoked_at ?revoked_at }
              OPTIONAL { ?i campy:last_seen_at ?last_seen_at }
              OPTIONAL { ?i campy:updated_at ?updated_at }
            }
            ORDER BY ?installation_id
            """
        ) or [])
        cols = (
            "installation_id", "display_name", "public_key_pem", "key_fingerprint",
            "previous_public_key_pem", "trusted", "is_local", "outbound_policy",
            "transport_name", "revoked_at", "last_seen_at", "updated_at",
        )
        return [{c: self._decode_term(r[idx]) for idx, c in enumerate(cols)} for r in rows]

    def list_remote_agents(self) -> list[dict[str, Any]]:
        """Explicit SPARQL read of RemoteAgent nodes anchored via HOSTED_ON -> Installation."""
        rows = list(self.db.execute(
            _PREFIX + """
            SELECT ?global_agent_id ?installation_id ?agent_id ?display_name ?runtime
                   ?delivery_mode ?capabilities_json ?availability ?last_seen_at ?trusted WHERE {
              ?a a campy:RemoteAgent ; campy:global_agent_id ?global_agent_id ;
                 campy:HOSTED_ON ?i .
              ?i campy:installation_id ?installation_id .
              OPTIONAL { ?i campy:trusted ?trusted }
              OPTIONAL { ?a campy:agent_id ?agent_id }
              OPTIONAL { ?a campy:display_name ?display_name }
              OPTIONAL { ?a campy:runtime ?runtime }
              OPTIONAL { ?a campy:delivery_mode ?delivery_mode }
              OPTIONAL { ?a campy:capabilities_json ?capabilities_json }
              OPTIONAL { ?a campy:availability ?availability }
              OPTIONAL { ?a campy:last_seen_at ?last_seen_at }
            }
            ORDER BY ?global_agent_id
            """
        ) or [])
        cols = (
            "global_agent_id", "installation_id", "agent_id", "display_name", "runtime",
            "delivery_mode", "capabilities_json", "availability", "last_seen_at", "trusted",
        )
        return [{c: self._decode_term(r[idx]) for idx, c in enumerate(cols)} for r in rows]

    def list_deliveries(self, *, direction: str | None = None) -> list[dict[str, Any]]:
        """Explicit SPARQL read of RemoteDelivery nodes (and optional DELIVERED_VIA link)."""
        dir_filter = f'FILTER(?direction = "{_escape_sparql(direction)}")' if direction else ""
        rows = list(self.db.execute(
            _PREFIX + f"""
            SELECT ?message_id ?handoff_id ?plan_id ?direction ?from_installation ?to_installation
                   ?from_global_agent ?to_global_agent ?transport_name ?external_ref ?delivery_state
                   ?signature_verified ?attempts ?next_retry_at ?published_at ?delivered_at
                   ?receipt_published_at ?acknowledged_at ?last_error WHERE {{
              ?d a campy:RemoteDelivery ; campy:message_id ?message_id .
              OPTIONAL {{ ?h campy:DELIVERED_VIA ?d }}
              OPTIONAL {{ ?d campy:handoff_id ?handoff_id }}
              OPTIONAL {{ ?d campy:plan_id ?plan_id }}
              OPTIONAL {{ ?d campy:direction ?direction }}
              OPTIONAL {{ ?d campy:from_installation ?from_installation }}
              OPTIONAL {{ ?d campy:to_installation ?to_installation }}
              OPTIONAL {{ ?d campy:from_global_agent ?from_global_agent }}
              OPTIONAL {{ ?d campy:to_global_agent ?to_global_agent }}
              OPTIONAL {{ ?d campy:transport_name ?transport_name }}
              OPTIONAL {{ ?d campy:external_ref ?external_ref }}
              OPTIONAL {{ ?d campy:delivery_state ?delivery_state }}
              OPTIONAL {{ ?d campy:signature_verified ?signature_verified }}
              OPTIONAL {{ ?d campy:attempts ?attempts }}
              OPTIONAL {{ ?d campy:next_retry_at ?next_retry_at }}
              OPTIONAL {{ ?d campy:published_at ?published_at }}
              OPTIONAL {{ ?d campy:delivered_at ?delivered_at }}
              OPTIONAL {{ ?d campy:receipt_published_at ?receipt_published_at }}
              OPTIONAL {{ ?d campy:acknowledged_at ?acknowledged_at }}
              OPTIONAL {{ ?d campy:last_error ?last_error }}
              {dir_filter}
            }}
            ORDER BY ?message_id
            """
        ) or [])
        cols = (
            "message_id", "handoff_id", "plan_id", "direction", "from_installation", "to_installation",
            "from_global_agent", "to_global_agent", "transport_name", "external_ref", "delivery_state",
            "signature_verified", "attempts", "next_retry_at", "published_at", "delivered_at",
            "receipt_published_at", "acknowledged_at", "last_error",
        )
        return [{c: self._decode_term(r[idx]) for idx, c in enumerate(cols)} for r in rows]

    def list_events(self, message_id: str | None = None) -> list[dict[str, Any]]:
        """Explicit SPARQL read of processed RemoteEvent records."""
        mid_filter = f'FILTER(?message_id = "{_escape_sparql(message_id)}")' if message_id else ""
        rows = list(self.db.execute(
            _PREFIX + f"""
            SELECT ?event_id ?message_id ?event_type ?source_installation
                   ?signature_verified ?payload_json ?processed_at WHERE {{
              ?e a campy:RemoteEvent ; campy:event_id ?event_id .
              OPTIONAL {{ ?e campy:message_id ?message_id }}
              OPTIONAL {{ ?e campy:event_type ?event_type }}
              OPTIONAL {{ ?e campy:source_installation ?source_installation }}
              OPTIONAL {{ ?e campy:signature_verified ?signature_verified }}
              OPTIONAL {{ ?e campy:payload_json ?payload_json }}
              OPTIONAL {{ ?e campy:processed_at ?processed_at }}
              {mid_filter}
            }}
            ORDER BY ?processed_at
            """
        ) or [])
        cols = (
            "event_id", "message_id", "event_type", "source_installation",
            "signature_verified", "payload_json", "processed_at",
        )
        return [{c: self._decode_term(r[idx]) for idx, c in enumerate(cols)} for r in rows]

    def has_processed_event(self, event_id: str) -> bool:
        return self._get_node("RemoteEvent", "event_id", event_id) is not None

    def _record_event(
        self,
        *,
        event_id: str,
        message_id: str,
        event_type: str,
        source_installation: str,
        signature_verified: bool,
        payload: dict[str, Any],
    ) -> None:
        self._upsert_node("RemoteEvent", "event_id", {
            "event_id": event_id,
            "message_id": message_id,
            "event_type": event_type,
            "source_installation": source_installation,
            "signature_verified": bool(signature_verified),
            "payload_json": json.dumps(payload, sort_keys=True),
            "processed_at": self.clock(),
        })

    async def publish_local_directory(self, agents: list[dict[str, Any]]) -> str:
        """Sign and publish this installation's enrolled remote-exposed agents."""
        now_iso = _iso(self.clock())
        clean_agents: list[dict[str, Any]] = []
        for a in agents:
            aid = str(a["agent_id"]).strip()
            gid = format_global_agent_id(self.installation_id, aid)
            clean_agents.append({
                "global_agent_id": gid,
                "agent_id": aid,
                "display_name": str(a.get("display_name") or aid.removeprefix("agent:")),
                "runtime": str(a.get("runtime") or "unknown"),
                "delivery_mode": str(a.get("delivery_mode") or "auto_wake"),
                "capabilities": list(a.get("capabilities") or ["communication_only"]),
                "availability": str(a.get("availability") or "online"),
            })
        doc: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "installation_id": self.installation_id,
            "display_name": self.display_name,
            "public_key_pem": self.key_pair.public_key_pem,
            "key_fingerprint": self.key_pair.fingerprint,
            "published_at": now_iso,
            "agents": clean_agents,
        }
        doc["signature"] = self.key_pair.sign_payload(doc)
        return await self.transport.publish_directory(self.installation_id, doc)

    async def sync_directories(self) -> dict[str, Any]:
        """Fetch remote directories into Oxigraph.

        Security invariants:
        - Publishing a new public key NEVER auto-grants trust (`trusted=False`, `outbound_policy='denied'`).
        - Self-signature on the directory must be valid.
        - Rejects conflicting ownership claims (an installation cannot advertise an agent under
          another installation's prefix).
        - If a previously trusted installation advertises a different key without an authorized
          rotation, keeps the pinned key and flags the conflict rather than overwriting trust.
        """
        docs = await self.transport.fetch_directories()
        imported: list[str] = []
        rejected: list[dict[str, str]] = []
        now = self.clock()

        for doc in docs:
            raw_inst = str(doc.get("installation_id") or "")
            try:
                inst_id = validate_installation_id(raw_inst)
            except ValueError as exc:
                rejected.append({"installation_id": raw_inst, "reason": str(exc)})
                continue
            if inst_id == self.installation_id:
                continue

            pub_pem = str(doc.get("public_key_pem") or "")
            if not verify_signed_payload(pub_pem, doc):
                rejected.append({"installation_id": inst_id, "reason": "invalid_directory_signature"})
                continue

            fp = public_key_fingerprint(pub_pem)
            existing = self.get_installation(inst_id)
            if existing is not None:
                if existing.get("revoked_at"):
                    rejected.append({"installation_id": inst_id, "reason": "installation_revoked"})
                    continue
                if existing.get("trusted") and existing.get("key_fingerprint") != fp:
                    rejected.append({
                        "installation_id": inst_id,
                        "reason": "unverified_key_change_for_trusted_installation",
                    })
                    continue

            # Validate agent ownership claims before writing
            valid_agents: list[dict[str, Any]] = []
            conflict = False
            for a in doc.get("agents") or []:
                gid = str(a.get("global_agent_id") or "")
                try:
                    owner_inst, local_aid = parse_global_agent_id(gid)
                except ValueError:
                    conflict = True
                    break
                if owner_inst != inst_id:
                    conflict = True
                    break
                valid_agents.append({**a, "global_agent_id": f"{owner_inst}/{local_aid}", "agent_id": local_aid})
            if conflict:
                rejected.append({"installation_id": inst_id, "reason": "conflicting_agent_ownership"})
                continue

            inst_props = {
                "installation_id": inst_id,
                "display_name": str(doc.get("display_name") or inst_id),
                "public_key_pem": existing["public_key_pem"] if (existing and existing.get("trusted")) else pub_pem,
                "key_fingerprint": existing["key_fingerprint"] if (existing and existing.get("trusted")) else fp,
                "trusted": bool(existing.get("trusted")) if existing else False,
                "is_local": False,
                "outbound_policy": str(existing.get("outbound_policy") or "denied") if existing else "denied",
                "transport_name": self.transport.name,
                "last_seen_at": now,
                "updated_at": now,
            }
            if existing and existing.get("previous_public_key_pem"):
                inst_props["previous_public_key_pem"] = existing["previous_public_key_pem"]
            inst_uri = self._upsert_node("Installation", "installation_id", inst_props)

            for a in valid_agents:
                ra_uri = self._upsert_node("RemoteAgent", "global_agent_id", {
                    "global_agent_id": a["global_agent_id"],
                    "installation_id": inst_id,
                    "agent_id": a["agent_id"],
                    "display_name": str(a.get("display_name") or a["agent_id"]),
                    "runtime": str(a.get("runtime") or "unknown"),
                    "delivery_mode": str(a.get("delivery_mode") or "auto_wake"),
                    "capabilities_json": json.dumps(list(a.get("capabilities") or [])),
                    "availability": str(a.get("availability") or "online"),
                    "last_seen_at": now,
                    "updated_at": now,
                })
                self.db.write_edge("HOSTED_ON", ra_uri, inst_uri)

            imported.append(inst_id)

        return {"imported": imported, "rejected": rejected}

    def trust_installation(
        self,
        installation_id: str,
        *,
        expected_fingerprint: str,
        outbound_policy: str = "approve_each",
    ) -> dict[str, Any]:
        """Explicitly pin & trust an enrolled installation after out-of-band fingerprint check."""
        inst_id = validate_installation_id(installation_id)
        if outbound_policy not in OUTBOUND_POLICIES:
            raise HandoffBusError("invalid_policy", f"outbound_policy must be one of {sorted(OUTBOUND_POLICIES)}.")
        existing = self.get_installation(inst_id)
        if existing is None:
            raise HandoffBusError("installation_not_found", f"No Installation {inst_id!r} discovered yet.")
        if existing.get("revoked_at"):
            raise HandoffBusError("installation_revoked", f"Installation {inst_id!r} was revoked.")
        actual_fp = str(existing.get("key_fingerprint") or "")
        if actual_fp != expected_fingerprint.strip().lower():
            raise HandoffBusError(
                "fingerprint_mismatch",
                f"Fingerprint mismatch for {inst_id!r}: expected {expected_fingerprint!r}, got {actual_fp!r}.",
            )
        now = self.clock()
        self._upsert_node("Installation", "installation_id", {
            **existing,
            "trusted": True,
            "outbound_policy": outbound_policy,
            "updated_at": now,
        })
        return self.get_installation(inst_id) or {}

    def set_outbound_policy(self, installation_id: str, outbound_policy: str) -> dict[str, Any]:
        inst_id = validate_installation_id(installation_id)
        if outbound_policy not in OUTBOUND_POLICIES:
            raise HandoffBusError("invalid_policy", f"outbound_policy must be one of {sorted(OUTBOUND_POLICIES)}.")
        existing = self.get_installation(inst_id)
        if existing is None:
            raise HandoffBusError("installation_not_found", f"No Installation {inst_id!r}.")
        if not existing.get("trusted") and outbound_policy != "denied":
            raise HandoffBusError("installation_untrusted", f"Trust {inst_id!r} before enabling outbound delivery.")
        self._upsert_node("Installation", "installation_id", {
            **existing,
            "outbound_policy": outbound_policy,
            "updated_at": self.clock(),
        })
        return self.get_installation(inst_id) or {}

    def revoke_installation(self, installation_id: str) -> dict[str, Any]:
        inst_id = validate_installation_id(installation_id)
        existing = self.get_installation(inst_id)
        if existing is None:
            raise HandoffBusError("installation_not_found", f"No Installation {inst_id!r}.")
        now = self.clock()
        self._upsert_node("Installation", "installation_id", {
            **existing,
            "trusted": False,
            "outbound_policy": "denied",
            "revoked_at": now,
            "updated_at": now,
        })
        return self.get_installation(inst_id) or {}

    def rotate_installation_key(
        self,
        installation_id: str,
        *,
        new_public_key_pem: str,
        signed_rotation: dict[str, Any],
    ) -> dict[str, Any]:
        """Rotate a trusted installation's Ed25519 key when signed by its current pinned key."""
        inst_id = validate_installation_id(installation_id)
        existing = self.get_installation(inst_id)
        if existing is None or not existing.get("trusted") or existing.get("revoked_at"):
            raise HandoffBusError("installation_untrusted", f"Cannot rotate key for untrusted/revoked {inst_id!r}.")
        if signed_rotation.get("installation_id") != inst_id or signed_rotation.get("new_public_key_pem") != new_public_key_pem:
            raise HandoffBusError("invalid_rotation", "Rotation payload does not match installation_id/new_public_key_pem.")
        if not verify_signed_payload(str(existing["public_key_pem"]), signed_rotation):
            raise HandoffBusError("invalid_signature", "Key rotation must be signed by the current pinned key.")
        now = self.clock()
        self._upsert_node("Installation", "installation_id", {
            **existing,
            "previous_public_key_pem": existing["public_key_pem"],
            "public_key_pem": new_public_key_pem,
            "key_fingerprint": public_key_fingerprint(new_public_key_pem),
            "updated_at": now,
        })
        return self.get_installation(inst_id) or {}

    def _verify_from_installation(self, inst_id: str, payload: dict[str, Any]) -> bool:
        """Verify `payload` signature against a trusted, non-revoked Installation (current or grace-window previous key)."""
        inst = self.get_installation(inst_id)
        if inst is None or not inst.get("trusted") or inst.get("revoked_at"):
            return False
        if verify_signed_payload(str(inst.get("public_key_pem") or ""), payload):
            return True
        prev = inst.get("previous_public_key_pem")
        if prev and verify_signed_payload(str(prev), payload):
            return True
        return False

    # ------------------------------------------------------------------
    # Outbound queuing, approval, idempotent publication & crash recovery
    # ------------------------------------------------------------------

    async def queue_outbound_handoff(
        self,
        *,
        handoff_id: str,
        plan_id: str,
        from_agent: str,
        to_global_agent: str,
        summary: str,
        expected_action: str | None = None,
        requested_capability: str = "communication_only",
        reply_to: str | None = None,
        ttl_hours: float = 168.0,
    ) -> dict[str, Any]:
        """Create a signed, scrubbed RemoteDelivery in Oxigraph honoring per-destination outbound policy."""
        to_inst, _to_local = parse_global_agent_id(to_global_agent)
        dest = self.get_installation(to_inst)
        if dest is None or not dest.get("trusted") or dest.get("revoked_at"):
            raise HandoffBusError(
                "destination_untrusted",
                f"Destination installation {to_inst!r} is not trusted (outbound denied).",
                installation_id=to_inst,
            )
        policy = str(dest.get("outbound_policy") or "denied")
        if policy == "denied":
            raise HandoffBusError(
                "outbound_denied",
                f"Outbound policy for {to_inst!r} is 'denied'.",
                installation_id=to_inst,
            )

        now = self.clock()
        message_id = f"msg_{generate_ulid()}"
        clean_summary = scrub_secrets(summary)
        clean_action = scrub_secrets(expected_action) if expected_action else None
        from_global = format_global_agent_id(self.installation_id, from_agent)
        envelope: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "message_id": message_id,
            "handoff_id": handoff_id,
            "plan_id": plan_id,
            "from_agent": from_global,
            "from_installation": self.installation_id,
            "to_agent": to_global_agent,
            "to_installation": to_inst,
            "type": "handoff",
            "summary": clean_summary,
            "expected_action": clean_action,
            "requested_capability": requested_capability,
            "reply_to": reply_to,
            "created_at": _iso(now),
            "expires_at": _iso(now + timedelta(hours=ttl_hours)),
        }
        sig = self.key_pair.sign_payload(envelope)
        envelope["signature"] = sig

        initial_state = "QUEUED" if policy == "auto" else "AWAITING_APPROVAL"
        rd_uri = self._upsert_node("RemoteDelivery", "message_id", {
            "message_id": message_id,
            "handoff_id": handoff_id,
            "plan_id": plan_id,
            "direction": "outbound",
            "from_installation": self.installation_id,
            "to_installation": to_inst,
            "from_global_agent": from_global,
            "to_global_agent": to_global_agent,
            "transport_name": self.transport.name,
            "delivery_state": initial_state,
            "envelope_json": json.dumps(envelope, sort_keys=True),
            "signature_b64": sig,
            "signature_verified": True,
            "attempts": 0,
            "created_at": now,
            "updated_at": now,
        })
        if handoff_id:
            self.db.write_edge("DELIVERED_VIA", mint_uri("Handoff", handoff_id), rd_uri)
        return self.get_delivery(message_id) or {}

    def approve_outbound(self, message_id: str) -> dict[str, Any]:
        rec = self.get_delivery(message_id)
        if rec is None:
            raise HandoffBusError("delivery_not_found", f"No RemoteDelivery {message_id!r}.")
        if rec.get("delivery_state") != "AWAITING_APPROVAL":
            raise HandoffBusError("invalid_state", f"Delivery {message_id!r} is {rec.get('delivery_state')}, not AWAITING_APPROVAL.")
        self._upsert_node("RemoteDelivery", "message_id", {
            **rec,
            "delivery_state": "QUEUED",
            "updated_at": self.clock(),
        })
        return self.get_delivery(message_id) or {}

    async def flush_outbound(self) -> dict[str, Any]:
        """Publish all QUEUED outbound RemoteDelivery records idempotently (with crash-before-save recovery)."""
        rows = list(self.db.execute(
            _PREFIX + """
            SELECT ?mid WHERE {
              ?d a campy:RemoteDelivery ;
                 campy:message_id ?mid ;
                 campy:direction "outbound" ;
                 campy:delivery_state "QUEUED" .
            }
            """
        ) or [])
        published: list[str] = []
        failed: list[dict[str, str]] = []
        for r in rows:
            mid = str(r[0]).strip('"') if not isinstance(r, dict) else str(r["mid"])
            rec = self.get_delivery(mid)
            if not rec or rec.get("delivery_state") != "QUEUED":
                continue
            envelope = json.loads(str(rec["envelope_json"]))
            now = self.clock()
            # Record publish attempt BEFORE the network call so even an uncaught
            # asyncio.CancelledError after GitHub accepted the issue leaves attempts >= 1,
            # allowing subsequent cancel_outbound() / flush_outbound() to reconcile it.
            next_attempts = int(rec.get("attempts") or 0) + 1
            self._upsert_node("RemoteDelivery", "message_id", {
                **rec,
                "attempts": next_attempts,
                "updated_at": now,
            })
            rec = self.get_delivery(mid) or {**rec, "attempts": next_attempts}
            try:
                # Crash-before-save recovery: check if already published on transport before creating duplicate
                existing_ref = await self.transport.find_envelope_by_message_id(mid)
                ext_ref = existing_ref or await self.transport.publish_envelope(envelope)
                # Re-read delivery in case cancel_outbound() ran while publish was in flight
                latest = self.get_delivery(mid) or rec
                if latest.get("delivery_state") == "CANCELLED":
                    self._upsert_node("RemoteDelivery", "message_id", {
                        **latest,
                        "external_ref": ext_ref,
                        "published_at": now,
                        "updated_at": now,
                    })
                    refreshed = self.get_delivery(mid) or {**latest, "external_ref": ext_ref}
                    await self._publish_outbound_cancel_event(
                        refreshed,
                        reason=str(refreshed.get("last_error") or "cancelled_by_sender"),
                    )
                    continue
                self._upsert_node("RemoteDelivery", "message_id", {
                    **latest,
                    "external_ref": ext_ref,
                    "delivery_state": "PUBLISHED",
                    "published_at": now,
                    "last_error": "",
                    "updated_at": now,
                })
                published.append(mid)
            except Exception as exc:
                latest = self.get_delivery(mid) or rec
                self._upsert_node("RemoteDelivery", "message_id", {
                    **latest,
                    "last_error": str(exc)[:240],
                    "updated_at": now,
                })
                failed.append({"message_id": mid, "error": str(exc)})

        # Also retry any outbound CANCELLED deliveries whose cancel event was not yet published
        # (including deliveries where publish_envelope succeeded on GitHub before external_ref was saved).
        cancel_rows = list(self.db.execute(
            _PREFIX + """
            SELECT ?mid WHERE {
              ?d a campy:RemoteDelivery ;
                 campy:message_id ?mid ;
                 campy:direction "outbound" ;
                 campy:delivery_state "CANCELLED" .
            }
            """
        ) or [])
        for r in cancel_rows:
            mid = str(r[0]).strip('"') if not isinstance(r, dict) else str(r["mid"])
            rec = self.get_delivery(mid)
            if not rec:
                continue
            if self.has_processed_event(self._cancel_event_id(mid)):
                continue
            ext_ref = str(rec.get("external_ref") or "").strip()
            if not ext_ref:
                # Only probe transport if a publish was previously attempted (preserves local-only cancel)
                if int(rec.get("attempts") or 0) <= 0:
                    continue
                try:
                    found_ref = await self.transport.find_envelope_by_message_id(mid)
                except Exception as exc:
                    failed.append({"message_id": mid, "error": str(exc)})
                    continue
                if not found_ref:
                    continue
                ext_ref = found_ref
                self._upsert_node("RemoteDelivery", "message_id", {
                    **rec,
                    "external_ref": ext_ref,
                    "updated_at": self.clock(),
                })
                rec = self.get_delivery(mid) or {**rec, "external_ref": ext_ref}
            try:
                await self._publish_outbound_cancel_event(
                    rec,
                    reason=str(rec.get("last_error") or "cancelled_by_sender"),
                )
            except Exception as exc:
                failed.append({"message_id": mid, "error": str(exc)})

        return {"published": published, "failed": failed}

    # ------------------------------------------------------------------
    # Inbound import, replay/tamper rejection & delivery receipt recovery
    # ------------------------------------------------------------------

    async def _poll_envelopes_raw(self, *, unconditional: bool = False) -> tuple[list[dict[str, Any]], str | None]:
        import inspect
        sig = inspect.signature(self.transport.poll_envelopes)
        if "unconditional" in sig.parameters:
            return await self.transport.poll_envelopes(self.installation_id, unconditional=unconditional)
        return await self.transport.poll_envelopes(self.installation_id)

    async def _poll_events_raw(self, external_ref: str, *, unconditional: bool = False) -> tuple[list[dict[str, Any]], str | None]:
        import inspect
        sig = inspect.signature(self.transport.poll_events)
        if "unconditional" in sig.parameters:
            return await self.transport.poll_events(external_ref, unconditional=unconditional)
        return await self.transport.poll_events(external_ref)

    async def poll_inbound(self, *, unconditional: bool = False) -> dict[str, Any]:
        """Poll transport for envelopes addressed to this installation, verify Ed25519 signatures,
        deduplicate by message_id, import into Oxigraph, and publish signed delivery receipts.

        Uses two-phase ETag commit: transport poll state is committed ONLY after durable Oxigraph
        writes succeed, so a crash after HTTP fetch cannot suppress unprocessed messages.
        """
        prev_auto = getattr(self.transport, "auto_commit", None)
        if prev_auto is not None:
            self.transport.auto_commit = False
        try:
            items, _cursor = await self._poll_envelopes_raw(unconditional=unconditional)
            imported: list[str] = []
            skipped_duplicates: list[str] = []
            rejected: list[dict[str, str]] = []
            now = self.clock()

            for item in items:
                ext_ref = str(item["external_ref"])
                env = item["envelope"]
                mid = str(env.get("message_id") or "")
                from_inst = str(env.get("from_installation") or "")
                if not mid or not from_inst:
                    rejected.append({"message_id": mid, "reason": "missing_fields"})
                    continue

                if not self._verify_from_installation(from_inst, env):
                    rejected.append({"message_id": mid, "reason": "untrusted_or_invalid_signature"})
                    continue

                existing = self.get_delivery(mid)
                if existing is not None:
                    if existing.get("delivery_state") == "FAILED":
                        # Retry unpublished delivery_failed event — NEVER emit a positive receipt!
                        if not existing.get("receipt_published_at"):
                            await self._publish_delivery_failed(
                                existing,
                                str(existing.get("last_error") or "delivery_failed"),
                            )
                        skipped_duplicates.append(mid)
                        continue
                    # Repair DELIVERED_VIA edge if a prior crash happened after RemoteDelivery write
                    self._ensure_delivered_via_edge(existing)
                    # Crash-after-import-before-receipt recovery
                    if not existing.get("receipt_published_at"):
                        await self._publish_delivery_receipt(existing)
                    skipped_duplicates.append(mid)
                    continue

                _to_inst, local_to_agent = parse_global_agent_id(str(env["to_agent"]))
                profile = await self.bus.get_profile(local_to_agent)
                plan_id = str(env.get("plan_id") or f"pln_{generate_ulid()}")

                # P0: Validate destination profile exists, is explicitly remote_exposed, and
                # (if require_linked_session) has an active, non-relink_required session binding.
                # Never emit a positive delivery_receipt unless an executable local Handoff is created.
                routing_error: str | None = None
                if profile is None:
                    routing_error = f"destination_agent_not_found: {local_to_agent}"
                elif not profile.get("remote_exposed"):
                    routing_error = f"destination_agent_not_remote_exposed: {local_to_agent}"
                elif profile.get("require_linked_session"):
                    binding = await self.bus.session_binding(local_to_agent, plan_id)
                    if profile.get("session_state") == "relink_required" or not binding or not binding.get("session_id"):
                        routing_error = f"destination_agent_relink_required: {local_to_agent}"

                if routing_error is not None:
                    self._upsert_node("RemoteDelivery", "message_id", {
                        "message_id": mid,
                        "handoff_id": "",
                        "plan_id": plan_id,
                        "direction": "inbound",
                        "from_installation": from_inst,
                        "to_installation": self.installation_id,
                        "from_global_agent": str(env.get("from_agent") or ""),
                        "to_global_agent": str(env.get("to_agent") or ""),
                        "transport_name": self.transport.name,
                        "external_ref": ext_ref,
                        "delivery_state": "FAILED",
                        "envelope_json": json.dumps(env, sort_keys=True),
                        "signature_b64": str(env.get("signature") or ""),
                        "signature_verified": True,
                        "attempts": 1,
                        "last_error": routing_error,
                        "created_at": now,
                        "updated_at": now,
                    })
                    rec = self.get_delivery(mid)
                    if rec:
                        await self._publish_delivery_failed(rec, routing_error)
                    rejected.append({"message_id": mid, "reason": routing_error})
                    continue

                # Ensure local Plan exists and create the executable local Handoff
                if await self.bus.get_plan(plan_id) is None:
                    self.db.write_node("Plan", {
                        "plan_id": plan_id,
                        "goal": str(env.get("summary") or "Remote handoff")[:120],
                        "status": "active",
                        "source": f"remote:{from_inst}",
                        "created_at": now,
                    })

                ho = await self.bus.handoff_to({
                    "from_agent": str(env["from_agent"]),
                    "to_agent": local_to_agent,
                    "plan_id": plan_id,
                    "summary": str(env.get("summary") or ""),
                    "expected_action": env.get("expected_action"),
                    "idempotency_key": mid,
                })
                local_handoff_id = ho["handoff_id"]

                rd_uri = self._upsert_node("RemoteDelivery", "message_id", {
                    "message_id": mid,
                    "handoff_id": local_handoff_id,
                    "plan_id": plan_id,
                    "direction": "inbound",
                    "from_installation": from_inst,
                    "to_installation": self.installation_id,
                    "from_global_agent": str(env.get("from_agent") or ""),
                    "to_global_agent": str(env.get("to_agent") or ""),
                    "transport_name": self.transport.name,
                    "external_ref": ext_ref,
                    "delivery_state": "DELIVERED",
                    "envelope_json": json.dumps(env, sort_keys=True),
                    "signature_b64": str(env.get("signature") or ""),
                    "signature_verified": True,
                    "attempts": 1,
                    "delivered_at": now,
                    "created_at": now,
                    "updated_at": now,
                })
                if local_handoff_id:
                    self.db.write_edge("DELIVERED_VIA", mint_uri("Handoff", local_handoff_id), rd_uri)

                rec = self.get_delivery(mid)
                if rec:
                    await self._publish_delivery_receipt(rec)
                imported.append(mid)

            # Reconcile any previously imported DELIVERED inbound deliveries missing receipt_published_at
            unacked_rows = list(self.db.execute(
                _PREFIX + """
                SELECT ?mid WHERE {
                  ?d a campy:RemoteDelivery ;
                     campy:message_id ?mid ;
                     campy:direction "inbound" ;
                     campy:delivery_state "DELIVERED" .
                  FILTER NOT EXISTS { ?d campy:receipt_published_at ?rp }
                }
                """
            ) or [])
            for r in unacked_rows:
                mid = str(r[0]).strip('"') if not isinstance(r, dict) else str(r["mid"])
                rec = self.get_delivery(mid)
                if rec and not rec.get("receipt_published_at"):
                    self._ensure_delivered_via_edge(rec)
                    await self._publish_delivery_receipt(rec)

            # Commit staged transport poll state ONLY after all durable Oxigraph writes succeeded
            self.transport.commit_poll_state()
            return {"imported": imported, "skipped_duplicates": skipped_duplicates, "rejected": rejected}
        except Exception:
            self.transport.discard_poll_state()
            raise
        finally:
            if prev_auto is not None:
                self.transport.auto_commit = prev_auto

    async def _publish_delivery_receipt(self, rec: dict[str, Any]) -> str:
        """Publish a signed daemon-level `delivery_receipt` (NEVER an agent ack!)."""
        now = self.clock()
        event: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "event_id": f"evt_{generate_ulid()}",
            "event_type": "delivery_receipt",
            "message_id": rec["message_id"],
            "source_installation": self.installation_id,
            "delivered_at": _iso(now),
        }
        event["signature"] = self.key_pair.sign_payload(event)
        ref = await self.transport.publish_event(str(rec["external_ref"]), event)
        self._upsert_node("RemoteDelivery", "message_id", {
            **rec,
            "receipt_published_at": now,
            "updated_at": now,
        })
        return ref

    async def _publish_delivery_failed(self, rec: dict[str, Any], reason: str) -> str:
        """Publish a signed `delivery_failed` event when destination cannot create an executable handoff."""
        now = self.clock()
        event: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "event_id": f"evt_{generate_ulid()}",
            "event_type": "delivery_failed",
            "message_id": rec["message_id"],
            "source_installation": self.installation_id,
            "reason": reason,
            "failed_at": _iso(now),
        }
        event["signature"] = self.key_pair.sign_payload(event)
        ref = await self.transport.publish_event(str(rec["external_ref"]), event)
        self._upsert_node("RemoteDelivery", "message_id", {
            **rec,
            "receipt_published_at": now,
            "updated_at": now,
        })
        return ref

    async def publish_agent_ack(
        self,
        *,
        message_id: str,
        agent_id: str,
        attempt_id: str,
        session_id_out: str | None = None,
        outcome: str | None = None,
        response_summary: str | None = None,
    ) -> str:
        """Publish a signed recipient-agent acknowledgment ONLY after verifying authoritative
        local execution evidence in Oxigraph (assigned agent, completed handoff, completed
        attempt, and session identity)."""
        rec = self.get_delivery(message_id)
        if rec is None or rec.get("direction") != "inbound":
            raise HandoffBusError("delivery_not_found", f"No inbound RemoteDelivery {message_id!r}.")
        hid = str(rec.get("handoff_id") or "").strip()
        if not hid:
            raise HandoffBusError("no_local_handoff", f"RemoteDelivery {message_id!r} has no linked local Handoff.")
        handoff = await self.bus.get_handoff(hid)
        if handoff is None:
            raise HandoffBusError("handoff_not_found", f"Linked local Handoff {hid!r} not found.")
        if handoff.get("to_agent") != agent_id:
            raise HandoffBusError(
                "wrong_agent",
                f"Handoff {hid!r} is assigned to {handoff.get('to_agent')!r}, not {agent_id!r}.",
            )
        if handoff.get("status") != "COMPLETED":
            raise HandoffBusError(
                "handoff_not_completed",
                f"Cannot publish agent ack: Handoff {hid!r} is {handoff.get('status')!r}, not COMPLETED.",
            )
        attempts = await self.bus.gw.run("handoff_bus.get_attempts_for_handoff", {"handoff_id": hid}) or []
        attempt = next((a for a in attempts if a.get("attempt_id") == attempt_id), None)
        if attempt is None:
            raise HandoffBusError(
                "attempt_not_found",
                f"No HandoffAttempt {attempt_id!r} found for Handoff {hid!r}.",
            )
        if attempt.get("attempt_status") != "completed":
            raise HandoffBusError(
                "attempt_not_completed",
                f"Attempt {attempt_id!r} is {attempt.get('attempt_status')!r}, not completed.",
            )
        is_auto_wake = attempt.get("pid") is not None
        profile = await self.bus.get_profile(agent_id) or {}
        if str(handoff.get("completion_source") or "").startswith("file_exchange") and not profile.get("allow_file_exchange_ack"):
            raise HandoffBusError(
                "file_exchange_ack_not_enabled",
                f"Profile {agent_id!r} completed via {handoff.get('completion_source')!r}; "
                "signed remote ACK requires allow_file_exchange_ack=True.",
            )
        if profile.get("require_linked_session"):
            binding = await self.bus.session_binding(agent_id, handoff.get("plan_id") or "")
            expected_sid = (binding or {}).get("session_id")
            if is_auto_wake:
                # P0: For pinned auto-wake executions, NEVER fall back to session_id_in.
                # Require process-exit reconciliation (process_ended_at) AND positively
                # verified session_id_out matching the pinned binding before publishing ack.
                if not attempt.get("process_ended_at"):
                    raise HandoffBusError(
                        "process_still_running",
                        f"Cannot publish remote ack for pinned auto-wake attempt {attempt_id!r} "
                        "before process-exit reconciliation completes.",
                    )
                actual_out = attempt.get("session_id_out")
                if not actual_out:
                    raise HandoffBusError(
                        "session_id_unverified",
                        f"Pinned auto-wake attempt {attempt_id!r} exited without emitting a verified session_id_out.",
                    )
                if not expected_sid or actual_out != expected_sid:
                    raise HandoffBusError(
                        "session_id_mismatch",
                        f"Pinned profile {agent_id!r} requires verified session {expected_sid!r}; "
                        f"attempt emitted {actual_out!r}.",
                    )
                recorded_sid = actual_out
            else:
                # Legitimate Desktop/MCP pull claim (no daemon-spawned CLI pid)
                recorded_sid = attempt.get("session_id_out") or attempt.get("session_id_in")
                if not recorded_sid or not expected_sid or recorded_sid != expected_sid:
                    raise HandoffBusError(
                        "session_id_mismatch",
                        f"Pinned profile {agent_id!r} requires verified session {expected_sid!r}; "
                        f"pull claim recorded {recorded_sid!r}.",
                    )
        else:
            recorded_sid = attempt.get("session_id_out") or attempt.get("session_id_in")
        if session_id_out is not None and recorded_sid and session_id_out != recorded_sid:
            raise HandoffBusError(
                "session_id_mismatch",
                f"Supplied session_id_out {session_id_out!r} does not match attempt session {recorded_sid!r}.",
            )
        auth_sid = recorded_sid or session_id_out
        auth_outcome = str(handoff.get("outcome") or outcome or "done")
        auth_summary = str(handoff.get("response_summary") or response_summary or "")

        now = self.clock()
        event: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "event_id": f"evt_{generate_ulid()}",
            "event_type": "ack",
            "message_id": message_id,
            "source_installation": self.installation_id,
            "agent_id": format_global_agent_id(self.installation_id, agent_id),
            "attempt_id": attempt_id,
            "session_id_out": auth_sid,
            "outcome": auth_outcome,
            "response_summary": scrub_secrets(auth_summary),
            "acknowledged_at": _iso(now),
        }
        event["signature"] = self.key_pair.sign_payload(event)
        ref = await self.transport.publish_event(str(rec["external_ref"]), event)
        self._upsert_node("RemoteDelivery", "message_id", {
            **rec,
            "delivery_state": "ACKNOWLEDGED",
            "acknowledged_at": now,
            "updated_at": now,
        })
        return ref

    async def poll_outbound_events(self, *, unconditional: bool = False) -> dict[str, Any]:
        """Poll transport events for published outbound deliveries; idempotent by event_id
        with two-phase ETag commit after durable Oxigraph persistence."""
        prev_auto = getattr(self.transport, "auto_commit", None)
        if prev_auto is not None:
            self.transport.auto_commit = False
        try:
            rows = list(self.db.execute(
                _PREFIX + """
                SELECT ?mid WHERE {
                  ?d a campy:RemoteDelivery ;
                     campy:message_id ?mid ;
                     campy:direction "outbound" ;
                     campy:external_ref ?ref .
                }
                """
            ) or [])
            processed: list[str] = []
            skipped_replays: list[str] = []
            rejected: list[dict[str, str]] = []

            # Delivery state precedence so out-of-order events never downgrade ACKNOWLEDGED -> DELIVERED
            state_rank = {"QUEUED": 1, "PUBLISHED": 2, "DELIVERED": 3, "ACKNOWLEDGED": 4, "CANCELLED": 5}

            for r in rows:
                mid = str(r[0]).strip('"') if not isinstance(r, dict) else str(r["mid"])
                rec = self.get_delivery(mid)
                if not rec or not rec.get("external_ref"):
                    continue
                events, _cursor = await self._poll_events_raw(str(rec["external_ref"]), unconditional=unconditional)
                for ev in events:
                    eid = str(ev.get("event_id") or "")
                    src_inst = str(ev.get("source_installation") or "")
                    etype = str(ev.get("event_type") or "")
                    if not eid or not src_inst or ev.get("message_id") != mid:
                        rejected.append({"event_id": eid, "reason": "malformed_or_mismatched_event"})
                        continue
                    if self.has_processed_event(eid):
                        skipped_replays.append(eid)
                        continue
                    if src_inst != rec.get("to_installation") or not self._verify_from_installation(src_inst, ev):
                        rejected.append({"event_id": eid, "reason": "untrusted_or_tampered_event"})
                        continue

                    now = self.clock()
                    cur_state = str(rec.get("delivery_state") or "PUBLISHED")
                    updates = dict(rec)
                    if etype == "delivery_receipt":
                        if state_rank.get("DELIVERED", 0) > state_rank.get(cur_state, 0):
                            updates["delivery_state"] = "DELIVERED"
                        updates["delivered_at"] = now
                    elif etype == "delivery_failed":
                        if cur_state not in ("ACKNOWLEDGED", "CANCELLED"):
                            updates["delivery_state"] = "FAILED"
                            updates["last_error"] = str(ev.get("reason") or "delivery_failed")[:240]
                    elif etype in ("ack", "completion"):
                        if state_rank.get("ACKNOWLEDGED", 0) > state_rank.get(cur_state, 0):
                            updates["delivery_state"] = "ACKNOWLEDGED"
                        updates["acknowledged_at"] = now
                    elif etype == "cancel":
                        updates["delivery_state"] = "CANCELLED"
                    updates["updated_at"] = now
                    self._upsert_node("RemoteDelivery", "message_id", updates)
                    rec = self.get_delivery(mid) or updates
                    self._record_event(
                        event_id=eid,
                        message_id=mid,
                        event_type=etype,
                        source_installation=src_inst,
                        signature_verified=True,
                        payload=ev,
                    )
                    processed.append(eid)

            self.transport.commit_poll_state()
            return {"processed": processed, "skipped_replays": skipped_replays, "rejected": rejected}
        except Exception:
            self.transport.discard_poll_state()
            raise
        finally:
            if prev_auto is not None:
                self.transport.auto_commit = prev_auto

    # ------------------------------------------------------------------
    # Phase 3: Bidirectional replies, cross-machine cancellation & auto-ack
    # ------------------------------------------------------------------

    async def queue_remote_reply(
        self,
        *,
        original_message_id: str,
        from_agent: str,
        summary: str,
        expected_action: str | None = None,
        local_handoff_id: str = "",
        requested_capability: str = "communication_only",
    ) -> dict[str, Any]:
        """Queue a cross-machine reply back to the sender of `original_message_id` on the shared plan."""
        orig = self.get_delivery(original_message_id)
        if orig is None or orig.get("direction") != "inbound":
            raise HandoffBusError("delivery_not_found", f"No inbound RemoteDelivery {original_message_id!r}.")
        return await self.queue_outbound_handoff(
            handoff_id=local_handoff_id,
            plan_id=str(orig.get("plan_id") or f"pln_{generate_ulid()}"),
            from_agent=from_agent,
            to_global_agent=str(orig["from_global_agent"]),
            summary=summary,
            expected_action=expected_action,
            requested_capability=requested_capability,
            reply_to=original_message_id,
        )

    def _ensure_delivered_via_edge(self, rec: dict[str, Any]) -> None:
        """Ensure the Handoff -> RemoteDelivery DELIVERED_VIA edge exists (idempotent repair)."""
        hid = str(rec.get("handoff_id") or "").strip()
        mid = str(rec.get("message_id") or "").strip()
        if not hid or not mid:
            return
        h_uri = mint_uri("Handoff", hid)
        rd_uri = mint_uri("RemoteDelivery", mid)
        existing_edge = list(self.db.execute(
            f"SELECT ?t WHERE {{ <{h_uri}> <https://campy.dev/ns#DELIVERED_VIA> ?t . FILTER(?t = <{rd_uri}>) }}"
        ) or [])
        if not existing_edge:
            self.db.write_edge("DELIVERED_VIA", h_uri, rd_uri)

    @staticmethod
    def _cancel_event_id(message_id: str) -> str:
        return f"evt_cancel_{message_id}"

    async def _publish_outbound_cancel_event(self, rec: dict[str, Any], *, reason: str) -> str | None:
        """Publish a single deterministic signed cancel event for an outbound delivery (idempotent)."""
        mid = str(rec["message_id"])
        ext_ref = str(rec.get("external_ref") or "").strip()
        if not ext_ref:
            return None
        eid = self._cancel_event_id(mid)
        if self.has_processed_event(eid):
            return None
        # Crash-after-publish-before-record recovery: check if this deterministic cancel event
        # is already on the transport before posting a duplicate comment. Never swallow read
        # failures as empty — defer retry until lookup succeeds so we never duplicate comments.
        existing_events, _ = await self._poll_events_raw(ext_ref, unconditional=True)
        existing_cancel = next(
            (
                e for e in existing_events
                if str(e.get("event_id") or "") == eid
                and str(e.get("event_type") or "") == "cancel"
                and str(e.get("message_id") or "") == mid
                and str(e.get("source_installation") or "") == self.installation_id
                and verify_signed_payload(self.key_pair.public_key_pem, e)
            ),
            None,
        )
        if existing_cancel is not None:
            self._record_event(
                event_id=eid,
                message_id=mid,
                event_type="cancel",
                source_installation=self.installation_id,
                signature_verified=True,
                payload=existing_cancel,
            )
            return ext_ref
        now = self.clock()
        ev: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "event_id": eid,
            "event_type": "cancel",
            "message_id": mid,
            "source_installation": self.installation_id,
            "reason": reason,
            "cancelled_at": _iso(now),
        }
        ev["signature"] = self.key_pair.sign_payload(ev)
        ref = await self.transport.publish_event(ext_ref, ev)
        self._record_event(
            event_id=eid,
            message_id=mid,
            event_type="cancel",
            source_installation=self.installation_id,
            signature_verified=True,
            payload=ev,
        )
        return ref

    async def cancel_outbound(self, message_id: str, *, reason: str = "cancelled_by_sender") -> dict[str, Any]:
        """Cancel an outbound RemoteDelivery durably in Oxigraph first, then publish one
        idempotent signed cancel event if already published (offline failures retry on next flush)."""
        rec = self.get_delivery(message_id)
        if rec is None or rec.get("direction") != "outbound":
            raise HandoffBusError("delivery_not_found", f"No outbound RemoteDelivery {message_id!r}.")
        now = self.clock()
        self._upsert_node("RemoteDelivery", "message_id", {
            **rec,
            "delivery_state": "CANCELLED",
            "last_error": reason,
            "updated_at": now,
        })
        updated = self.get_delivery(message_id) or {**rec, "delivery_state": "CANCELLED", "last_error": reason}
        if not updated.get("external_ref") and int(updated.get("attempts") or 0) > 0:
            found_ref = await self.transport.find_envelope_by_message_id(message_id)
            if found_ref:
                self._upsert_node("RemoteDelivery", "message_id", {
                    **updated,
                    "external_ref": found_ref,
                    "updated_at": self.clock(),
                })
                updated = self.get_delivery(message_id) or {**updated, "external_ref": found_ref}
        if updated.get("external_ref"):
            await self._publish_outbound_cancel_event(updated, reason=reason)
        return self.get_delivery(message_id) or updated

    async def poll_inbound_cancellations(self, *, unconditional: bool = False) -> dict[str, Any]:
        """Check active or acknowledged inbound deliveries for signed `cancel` events from the
        originating installation."""
        prev_auto = getattr(self.transport, "auto_commit", None)
        if prev_auto is not None:
            self.transport.auto_commit = False
        try:
            rows = list(self.db.execute(
                _PREFIX + """
                SELECT ?mid WHERE {
                  ?d a campy:RemoteDelivery ;
                     campy:message_id ?mid ;
                     campy:direction "inbound" ;
                     campy:delivery_state ?st ;
                     campy:external_ref ?ref .
                  FILTER(?st IN ("DELIVERED", "ACKNOWLEDGED"))
                }
                """
            ) or [])
            cancelled: list[str] = []
            late_conflicts: list[str] = []
            all_finalized = True
            for r in rows:
                mid = str(r[0]).strip('"') if not isinstance(r, dict) else str(r["mid"])
                rec = self.get_delivery(mid)
                if not rec or not rec.get("external_ref"):
                    continue
                events, _cursor = await self._poll_events_raw(str(rec["external_ref"]), unconditional=unconditional)
                for ev in events:
                    eid = str(ev.get("event_id") or "")
                    if ev.get("event_type") != "cancel" or ev.get("message_id") != mid:
                        continue
                    if not eid or self.has_processed_event(eid):
                        continue
                    src = str(ev.get("source_installation") or "")
                    if src != rec.get("from_installation") or not self._verify_from_installation(src, ev):
                        continue

                    hid = str(rec.get("handoff_id") or "")
                    now = self.clock()
                    ho = await self.bus.get_handoff(hid) if hid else None
                    ho_status = (ho or {}).get("status")
                    if ho_status in ("PENDING", "NEEDS_HUMAN"):
                        await self.bus.human_cancel(hid)
                        self._upsert_node("RemoteDelivery", "message_id", {
                            **rec, "delivery_state": "CANCELLED", "last_error": "cancelled_by_sender", "updated_at": now,
                        })
                        cancelled.append(mid)
                    elif ho_status == "CANCELLED":
                        # Local handoff already cancelled (e.g. crash between human_cancel and RemoteDelivery upsert)
                        self._upsert_node("RemoteDelivery", "message_id", {
                            **rec, "delivery_state": "CANCELLED", "last_error": "cancelled_by_sender", "updated_at": now,
                        })
                        cancelled.append(mid)
                    elif ho_status == "DISPATCHED":
                        from campy.brain.brainstem.handoff_dispatcher import handle_admin_call
                        stop_res = await handle_admin_call("handoff_admin.stop", {"handoff_id": hid}, self.db)
                        stop_ok = isinstance(stop_res, dict) and "error" not in stop_res and stop_res.get("status") == "CANCELLED"
                        if not stop_ok:
                            # Unconfirmed stop: keep delivery DELIVERED and leave cancel event unconsumed for retry
                            all_finalized = False
                            continue
                        self._upsert_node("RemoteDelivery", "message_id", {
                            **rec, "delivery_state": "CANCELLED", "last_error": "stopped_by_remote_cancel", "updated_at": now,
                        })
                        cancelled.append(mid)
                    elif ho_status == "COMPLETED":
                        self._upsert_node("RemoteDelivery", "message_id", {
                            **rec, "last_error": "late_cancel_after_completion", "updated_at": now,
                        })
                        late_conflicts.append(mid)
                    self._record_event(
                        event_id=eid, message_id=mid, event_type="cancel",
                        source_installation=src, signature_verified=True, payload=ev,
                    )
            if all_finalized:
                self.transport.commit_poll_state()
            else:
                self.transport.discard_poll_state()
            return {"cancelled": cancelled, "late_conflicts": late_conflicts}
        except Exception:
            self.transport.discard_poll_state()
            raise
        finally:
            if prev_auto is not None:
                self.transport.auto_commit = prev_auto

    async def publish_completed_acks(self) -> dict[str, Any]:
        """Auto-publish signed agent acks for inbound deliveries whose local Handoff is COMPLETED
        and passes full session-verification checks."""
        rows = list(self.db.execute(
            _PREFIX + """
            SELECT ?mid WHERE {
              ?d a campy:RemoteDelivery ;
                 campy:message_id ?mid ;
                 campy:direction "inbound" ;
                 campy:delivery_state "DELIVERED" .
            }
            """
        ) or [])
        published: list[str] = []
        deferred: list[dict[str, str]] = []
        for r in rows:
            mid = str(r[0]).strip('"') if not isinstance(r, dict) else str(r["mid"])
            rec = self.get_delivery(mid)
            if not rec or not rec.get("handoff_id"):
                continue
            hid = str(rec["handoff_id"])
            ho = await self.bus.get_handoff(hid)
            if not ho or ho.get("status") != "COMPLETED":
                continue
            attempts = await self.bus.gw.run("handoff_bus.get_attempts_for_handoff", {"handoff_id": hid}) or []
            comp = [a for a in attempts if a.get("attempt_status") == "completed"]
            if not comp:
                continue
            latest = sorted(comp, key=lambda a: (int(a.get("attempt_no") or 0), str(a.get("started_at") or "")))[-1]
            try:
                await self.publish_agent_ack(
                    message_id=mid,
                    agent_id=str(ho["to_agent"]),
                    attempt_id=str(latest["attempt_id"]),
                )
                published.append(mid)
            except HandoffBusError as exc:
                deferred.append({"message_id": mid, "code": exc.code, "reason": str(exc)})
        return {"published": published, "deferred": deferred}
