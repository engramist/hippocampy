# Handoff preparation

Every claim resolves the exact plan and same-plan predecessor using the registered review.assignment query. It includes the plan goal, linked quest, review graph, previous status and outcome when present. Ambiguous plans stop before lease creation. The graph update checks the recipient, plan ID, domain and skill list again. A changed plan requires fresh preparation.

The assignment includes brief Campy handoff and memory instructions. Built-in skill names include campy-graph, tdd and modern-web-guidance. Additional skill names and exact domain matches come from the daemon user's optional ~/.campy/handoff-skills.json. Keep that file private. Its plain text can be sent to the selected provider. Do not put secrets there. A card can request an installed name. It cannot supply a path, execute a skill script, change a runtime permission or install a tool.

An example catalog entry follows.

```json
{
  "evidence-review": {
    "domains": ["Evidence review"],
    "tools": ["complete_handoff"],
    "text": "Identify the source of each claim. Record any missing evidence."
  }
}
```

The board and A2A metadata.campyReview accept domain and skills. The A2A skill field is an array of names. Domains match after trimming and case folding. Unclassified work gets the base instructions. A requested name without a definition puts the card in NEEDS_HUMAN. Correct the metadata or local catalog before retrying. Review the catalog after updating source skills. Instructions are snapshots.

For ordinary file-dependent cards, select Requires local file access or use requires_file_read on create. Campy rechecks that requirement after a profile change or transfer. The conservative file_read check accepts Codex read-only or workspace-write and Claude with explicit Read. It does not open a file to verify filesystem access. No permissions are added.

CLI and MCP pull assignments check the server-side handoff_status and complete_handoff handlers. Pull workers consume assignment, summary and expected_action from claim_handoff. Runtime registration and client availability remain separate requirements. File exchange uses file_exchange in place of MCP. Supported Copilot work requests carry the instructions as quoted context inside expected_action. Connectivity PINGs retain their empty action. Oversized requests stop at the 4096-byte native limit.

The managed review graph validates task roles, pinned session output, completion source and the ACK prefix. It cannot determine whether a model followed every instruction or returned a correct answer. Remote execution ownership is separate. Never replay uncertain external effects on another machine just because an acknowledgment is late.
