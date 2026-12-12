# Prompt / instruction / delegation specification

Status: BLOCKED | PROVISIONAL | DELIVERED_UNEVALUATED | ACCEPTED | REJECTED | INCONCLUSIVE
Remove unused alternatives after filling; no placeholders in final artifacts.

## Environment evidence
Manifest location/hash; target model ID/revision, API and harness; checked date;
applicable project contracts; actual tool schemas; known gaps and blockers.

## Goal and scope
Outcome; user; non-goals; invariants; permitted changes; reviewable deliverable.
Review boundary; reviewer; decisions the agent may make vs must escalate.
Definition of Done: each criterion → verifier/evidence → failure handling.
Proposed missing criteria require review if consequential; never weaken supplied ones.

## Diagnosis and hypothesis
Observed failures AND successes, trace IDs; primary layer; alternative explanation.
Falsifiable hypothesis and refuting outcome; selected intervention vs simpler no-skill fix.

## Instruction placement
Actual system/developer/project/skill/user/tool loading hierarchy and path scopes.
Which stable rules stay where; what data is untrusted; what needs runtime enforcement.
Choose one delimiter style; explicit output length/structure; minimal relevant examples.

## Versioning and traceability
Registered template name and version (target prompt registry or config key); model
ID and harness profile in effect; prompt trace context fields; how variables are
redacted when content capture is disabled; rollback target version.

## Draft artifact
Insert the minimal prompt or diff here; do not emit a deployment-ready artifact before
clearing discovery blockers. Bind tools and model options to real capabilities.
Ask for observable decisions, evidence and tests, not hidden reasoning transcripts.

## Loop contract if applicable
States, transitions, verifier feedback, maximum iterations/calls/time/cost, no-progress
stop, approval conditions, checkpoint and recovery. State where code enforces ceilings.

## Worker contract if applicable
Task ID; narrow objective; owned/excluded questions/files; dependencies; authoritative
context/evidence; permitted tools/sources; side-effect restrictions; output/artifact
contract; unknown handling; budget/deadline; escalation; parent acceptance/merge owner.

## Evaluation and decision
Immutable baseline/candidate; disjoint dev/selection/test IDs; actual runtime adapter;
clean-state reset; trigger/capability slices; graders and predeclared thresholds;
actual outcomes and trace references; token/count method; NOT_RUN limitations;
accept/reject/inconclusive; rollback artifact/version; residual risk and owner signoff.
