# Multi-agent / subagent contracts

P08 High in scope; P09/P13 Medium. Sources S12, S14, S16, S17.
Use independent context/specialist tools to fix a demonstrated bottleneck, not merely
because a task has multiple headings.

## Architecture choices

- Single agent + tools: default for coupled changes/shared state.
- Orchestrator + workers: independent searches, reviews or experiments.
- Pipeline: staged transformations with verifiable artifact contracts.
- Handoff: transfer ownership explicitly, including user interaction/completion.
- Reviewer: separately scoped adversarial check, not an automatic seal of approval.

Separate context is not automatically separate process, workspace, credentials or
sandbox. Discover actual isolation. S14 reports ~15x tokens compared with CHAT in its
research system, not compared with a single agent and not a cost forecast here.

## Delegation packet

Give each worker:
1. Narrow objective and its relationship to the parent outcome.
2. Included/excluded questions; owned sources/files; dependencies and handoff points.
3. Relevant authoritative excerpts with origin/version, not full parent history.
4. Allowed tools/sources and side-effect limits; no authority beyond parent grant.
5. Budget and stop/escalation conditions; permission limits also enforced in code.
6. Output fields/evidence and durable artifact destination.
7. The parent-facing tool description that triggers delegation: what the caller
   must put into the task argument for the worker to succeed. A perfect worker
   contract behind an unclear trigger description never delegates, or delegates
   the wrong subtasks.

Keep strict contracts for machine parsing, provenance and ownership; leave presentation
flexible for human-facing review when a machine format is unnecessary.

Example return (not a hidden reasoning transcript):
```json
{
  "task_id": "schema-compatibility",
  "status": "complete",
  "findings": [{"claim": "Endpoint rejects keyword X", "evidence": "trace:test-17", "confidence": "High"}],
  "artifacts": [{"path": "runs/schema/report.json", "sha256": "ACTUAL_HASH"}],
  "covered": ["tool schema subset"],
  "not_covered": ["semantic task quality"],
  "blockers": [],
  "checks": [{"name": "schema-probe", "status": "passed", "trace": "test-17"}],
  "usage": {"total_tokens": null, "duration_ms": null}
}
```
Null means unmeasured. A path is valid only if the parent can read it; otherwise use
an accessible artifact service and resolved object ID.

## Parent integration

Maintain a coverage/ownership table before spawning. Check adjacent boundaries so
"not mine" leaves no gaps. Workers flag overlaps but cannot redefine scope or fan out
without permission/budget. Wait for required reviews. On timeout report incomplete
coverage and cancel/close using actual harness support. Never fabricate subagent runs;
use serial review if delegation is unavailable.
Read primary evidence behind consequential claims. Verify hashes/version/schema/tests.
Pass artifact references rather than repeated paraphrases. A worker summary is not
primary evidence. Reconcile disagreement explicitly, not by voting among dependent LLMs.
For concurrent edits use disjoint ownership/worktrees or serialized writes and a merge
owner. Test the merged result, not only individual branches.
Give reviewers objectives, constraints and evidence, and ask for counterexamples;
preloading the author's conclusions can anchor their review.

## Effort scaling

Start with the least costly configuration meeting measured quality, not blindly the
smallest model. Increase effort for uncertain/high-impact/verifiable work. A global
budget covers child fan-out and retries. Compare serial/parallel pilots on latency,
cost, coverage and merge errors. S14's tool/agent-count examples are workload-specific,
not universal constants.
