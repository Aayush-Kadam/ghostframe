# Replay and fork contract

Playback does not call `DocumentDriver`, `Sandbox.call`, a model or an external API.

Offline replay does call `DocumentDriver.action` and `observe`. At each action it checks the expected tool signature. Read-ticket and approval observations come from persisted completion/error records; virtual mutation and list tools execute against an isolated copy. Every agent state, action, tool result, failure, denial, side effect and final outcome enters the semantic comparison. IDs, wall-clock timestamps, durations, hash metadata and fresh checkpoint identifiers are excluded. A semantic mismatch is detected before successful run finalization. Failed runtime records use RUN_FAILED/DIVERGED and return a typed error with the earliest detected mismatch and failed run ID.

Only a successful `read_ticket` response can be replaced. The fork validates Ticket and virtual path constraints, restores that response's pre-call checkpoint, records one intervention and invokes the same downstream driver. Subsequent tools execute freshly in the virtual sandbox. No downstream source observations are reused. Shared prefix ancestry is explicitly referenced, not copied and relabeled as executed.

The original evidence digest must remain equal before and after fork. A no-op replacement can produce unchanged actions/state and is displayed as such. Alignments use exact tool signatures and sequence-aware matching; uncertain replacements are sequence-only. First observed divergence is an observation about this experiment, not proof of uniquely established cause.

Arbitrary SDK functions, unknown driver versions, incomplete/redacted captures, branch-of-branch and branch replay fail closed. Neural-model continuation is not implemented. The logical step cap is 64, not a general wall-clock timeout for arbitrary SDK functions.


## M8-R update

See [privacy policy](privacy_policy.md), [retention lifecycle](retention_policy.md), [enforced resource budgets](resource_limits.md), and [security self-review](security_review_M8-R.md). These define the hardened behavior and supersede preview statements about missing capture allowlists, retention and resource bounds. Historical milestone reports remain historical evidence.

## Scripted ancestry verification

Offline exported bundles now cross-check the selected parent response and its request checkpoint/step, the parent pre-call state, the child request checkpoint state, shared-prefix claims, and the intervention marker and captured result. A recorded replacement must match the result's canonical JSON digest (boolean and numeric JSON values are distinct). Contradictory captured references fail closed even if the bundle's event hashes have been recomputed. Fork selection also validates the original request/response checkpoint and step before creating a child.

The verifier reports `ledger_complete` for a terminal ledger with matched requests/completions and `content_complete` when all recorded capture-completeness flags are also true. For scripted branches, legacy `complete` additionally requires captured content; ordinary/SDK records retain their legacy ledger-completeness meaning. Neither completeness flag is independent evidence of task success or authenticity. No driver version, replay execution semantics, virtual sandbox policy or UI changed in this correction.

A causal comparison is defined only between a completed scripted intervention branch and its direct original parent. Ordinary recordings, deterministic replays used as the branch, unrelated runs, and self-comparisons are refused. The comparison validates the exported structural lineage and requires complete recorded branch content (subject to the existing export budget) before reporting action alignment or observed divergence. This is structural consistency, not authenticated provenance or proof of a unique cause.

If the child has already been recorded but a later parent verification or comparison fails, fork returns the original typed refusal with the existing child identifier, original identifier and recovery instruction. It is not a branch-comparison success. Inspect the existing child; after resolving the reported refusal, compare that same child to its parent rather than repeating the fork. This is explicit recovery from a completed child, not automatic request idempotency.
The local API exposes the same recovery instruction and opaque validated run IDs only on the corresponding fork-error route. It never exposes the underlying error payload, raw capture data, or other error details; ordinary refusals retain generic redaction.
