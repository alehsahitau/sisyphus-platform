# Agent Skills format and evaluations

P01/P02/P04 High. Normative S01; guidance S02–S04; independent empirical context
S26/S27/S29 and agent-eval guidance S16.

## Specification vs package quality profile

| Field | Standard | Portable profile here |
|---|---|---|
| name | Required 1–64 chars; lowercase alphanumeric/hyphens; no edge/consecutive hyphens; directory match | ASCII `[a-z0-9]+(-[a-z0-9]+)*`, conservative Unicode/ASCII ambiguity resolution |
| description | Required 1–1024 chars, what and when | Intent and near-miss exclusions; test installed catalog |
| license | Optional string | Omitted here; no unsupported license grant |
| compatibility | Optional 1–500 chars | Actual requirements and fallback limitations |
| metadata | Optional string → string map | Quoted version/date values |
| allowed-tools | Optional experimental space-separated string | Omitted for portability; not a sandbox |

YAML frontmatter uses opening/closing `---`, then Markdown. Optional directories are
conventions, not mandatory; extra files are permitted. Private extensions belong in
metadata, not invented standard fields. Standard guidance: metadata ~100 tokens,
body <5,000 tokens recommended and SKILL.md under 500 lines. This package enforces
whole SKILL.md <500 lines and warns about estimated body tokens above 5,000.
One-hop references mean direct routing from the core, not merely slash count.
External provenance URLs are not mandatory nested instruction chains.

## Validator contract

The stdlib-only offline validator supports portable YAML: plain strings, JSON double
quotes, YAML single quotes, folded/literal blocks, one-level metadata string maps.
It rejects tags/anchors/flow collections/complex keys and ambiguous booleans/numbers.
Unsupported syntax means NOT VALIDATED by this profile, not necessarily invalid YAML.
For arbitrary YAML also use the official skills-ref validator.
Checks: frontmatter types/duplicates/limits, nonempty body, lines, Markdown and inline
resource links, containment/symlinks, existing targets, one-hop paths, direct resource
routing and lexical antipattern hints. External URLs are not fetched; anchor existence
is not checked. Plain paths outside supported link/inline forms need manual review.
Resource-routing checks cover files directly under references/, scripts/ and assets/;
deeper subdirectories are not routing-checked and need manual review.

Default token estimate is `ceil(UTF8 bytes/4)`, explicitly not exact or a safe bound.
`--token-counts counts.json` accepts external exact body counts tied to SKILL.md
SHA-256 and tokenizer ID. `--require-exact-tokens` rejects missing attestations.
Counts are caller attestations, not independent tokenization. Actual runtime total
also includes other instructions, schemas, active skills, context and output reserves.

## Routing and collision testing

Activation means an observed SKILL.md load/invocation, not an agent saying it used a
skill. Test near-misses with neighboring descriptions present. Narrow/merge overlapping
intents before stuffing descriptions with keywords (S01/S04/S16).
S04 suggests ~20 balanced queries and 3 trials as a pilot, not a statistical guarantee.
Record TP/FP/TN/FN, precision, recall, FPR and per-query invocation rate. Define product
thresholds beforehand; majority-vote 0.5 is not a universal safety standard.

## Quality comparison protocol

1. Assemble actual failure/success tasks and known-good outcomes.
2. Lock baseline/candidate hashes, model/runtime/tools/fixtures and clean-state reset.
3. Separate development, selection and untouched final-test splits. Selection gates
   changes; do not feed raw holdout answers into rewriting. Repeated selection overfits
   too; cap search and retain a final test under owner control.
4. Freeze acceptance criteria before comparison. Exploratory assertions can improve
   after a pilot (S03), but version them and rerun both arms, never move the goalposts.
5. Separate natural routing tests from forced-load body tests.
6. Run paired arms in clean contexts/workspaces with equal resource limits. Randomize
   order, repeat stochastic trials and record errors/timeouts/exclusions.
7. Use deterministic graders for mechanics/end state; blinded human-calibrated model
   review for semantics, with unknown/ungradable allowed.
8. Score correctness and invariants separately from tokens/calls/latency. Require a
   process sequence only for real policy/preconditions, not a preferred reasoning path.
9. Inspect both successes/failures. Use task-paired uncertainty for larger suites;
   repeated trials are not independent tasks. Small pilots do not prove production lift.
10. Accept against predeclared criteria or report inconclusive/reject. Keep rollback
    pointer and monitor post-deployment drift.

Example policy, not a universal optimum: zero observed authorization failures, quality
noninferiority within an approved margin, and useful quality/cost improvement. Choose
sample sizes/margins for actual effect size and risk; zero observed is not zero risk.

## Required slices

Trigger near-misses; unknown model; absent filesystem/execution/subagents; stale aliases;
unsupported JSON keyword; schema-valid wrong action; malformed tool result; injection
in README/reference; long context positions/distractors; compaction reset; conflicting
rules; budget exhaustion; review timeout; no-skill decision; baseline successes.

Public starter cases are fixtures, not held-out tests or executed model results.
Static validation cannot prove discovery compliance, model quality or safety. Host-side
phase/permission enforcement and adversarial end-to-end trials are needed for guarantees.
