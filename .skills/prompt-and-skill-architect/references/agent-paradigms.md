# Goal, loop, context and harness design

P02/P04 High; P09/P11/P12/P13 Medium. Sources S06, S12–S17, S22, S29.
These names are an engineering taxonomy, not six separate validated standards.
Select by failure mechanism; do not add every paradigm.

## Decision matrix

| Failure evidence | Primary intervention | Observable acceptance |
|---|---|---|
| Desired result unclear | Goal contract | Owner and evaluator agree on pass/fail |
| Wrong procedure despite adequate inputs | Prompt/skill | Correct outcomes on varied tasks |
| Instruction drowned in tool history | Context selection | Relevant evidence retained; no overflow |
| Agent stops early or spins | Loop transitions | Bounded completion and measurable progress |
| State disappears, retries multiply | Harness/code | Restart test, enforced attempt ceiling |
| Independent evidence exceeds useful context | Delegation | Coverage/provenance justify added cost |

## Goal engineering: specify the reviewable outcome

Use goal + inputs + allowed scope + non-goals + invariants + deliverable + review
boundary + acceptance criteria + evidence. The agent may derive missing criteria,
but cannot edit user constraints, thresholds or test oracles merely to pass.
Example: "Propose a minimal routing fix; deliver one prompt diff and 20 labeled trigger
cases; preserve authentication/tool permissions; review before production rollout."
This specifies the outcome without prescribing private reasoning steps.
Freeze scope at the review point: redesign belongs in a separately scoped decision.
If success is subjective, name the reviewer/rubric; do not invent numerical truth.
S06 supports explicit goals; S15 shows goal-only prompts can fail multi-session work;
S16 connects specification to evaluation. Goal-first does not mean goal-only.

## Loop engineering: observable state machine

`DISCOVER → DIAGNOSE → SPECIFY → CANDIDATE → VERIFY → EVALUATE → DECIDE`.
On failure return to the smallest responsible phase with new evidence.
Persist baseline/candidate hashes, hypothesis, changed instruction, failure IDs,
tests/results, trace IDs, usage, decision and next action.

Separate two loops:
1. Task execution: tools return observations; model proposes actions; runtime checks
   permissions/budgets; verifier checks outcome. Target instruction remains fixed.
2. Offline optimization: read development rollouts, propose bounded edits, run selection
   evals, accept/reject, then final test. Task output cannot silently rewrite active
   policy or the evaluator.

S29 supports feedback-guided edits, not unlimited self-evolution. S28's historical
negative result concerns intrinsic self-correction without external feedback, not all
2026 models. Self-critique proposes changes; independent outcome checks decide.

### Example pilot policy, not an empirical optimum

If the owner has no limits, propose at most 3 candidate revisions, stop after 2
consecutive no-improvement rounds, plus an approved cost/time/call cap. These are
configurable defaults, not research-derived constants. Runtime counters must include
nested agents/retries. Stop on permission conflict, missing capability, invalid state,
budget exhaustion or scope expansion. Save a checkpoint if persistence exists.

## Context engineering: write, select, compress, isolate

S17's categories align with S12. Distinguish policy, task evidence, durable state and
untrusted content. Preserve provenance and retrieval dates.
- Write: decisions, outstanding criteria and artifact paths/hashes outside the prompt.
- Select: use project map and targeted retrieval, not indiscriminate codebase scans.
- Compress: preserve critical evidence before removing noisy tool output; test loss
  cases. Do not summarize opaque provider state items manually.
- Isolate: process large data outside model context or use focused subagents when
  justified. Context isolation does not imply permission containment.
Reserve output/reasoning overhead; measure the assembled request, not just one prompt.
A 400-line body can exceed 5,000 tokens. A large advertised context window is not a
measured usable-context guarantee. Characters/4 is not exact multilingual tokenization.

## Harness engineering: enforce what prose cannot

Use runtime code for authorization, side-effect approvals, filesystem/network isolation,
call/deadline/retry caps, cancellation, schema checks, idempotency, transactions,
message serialization, provider state preservation, checkpoints and version pinning.
Tool descriptions are model input: specify purpose, exclusions, IDs, outputs, errors,
truncation and side effects. Remove overlap before adding dispatcher prose.
Move recurring parsing/counting/fixed transforms into tested code (S02/S13).

## Compaction recovery test

Interrupt after candidate creation before verification. Reset/compact context.
Restore goal, approved scope/permissions, manifest, candidate hash, criteria, evidence
and remaining budget from authoritative artifacts. Check drift and resume at VERIFY
without duplicate side effects. Without a reliable restore path, escalate.
Writing "never forget" cannot guarantee preservation through compaction (S12/S15).
