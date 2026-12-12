# Antipatterns, counterevidence and applicability

P05/P06/P09/P11 Medium; P10 High; P14 Low, excluded from hard core rules.

| Tempting universal rule | Counterevidence / limit | Decision and test |
|---|---|---|
| Always use few-shot | OpenAI reasoning starts zero-shot; Google general guide says always examples; Claude recommends examples | Model/task ablation. S05/S06/S09 |
| Never give reasoning models steps | Gemini has planning templates; Claude supports worked examples with thinking | Avoid forced hidden CoT; retain fragile procedural order. S05/S06/S09 |
| XML always wins | Markdown also supported; exact syntax may matter less | Consistent delimiters, no XML dogma. S05/S09/S12 |
| Push every description harder | S04 says err pushy; S05 warns older emphatic prompts overtrigger | Evaluate recall AND near-miss precision. |
| More context is better | S26 generated context often hurts and costs more; S27 exhaustive skills near-flat | Minimal sufficient procedural delta; no-skill baseline. |
| Generated skills always harm | S27 one-shot generation negative; S29 feedback optimization positive | Distinguish generation vs externally scored optimization. |
| Self-critique guarantees progress | S28 historical intrinsic correction can degrade | Critique proposes, outcome tests decide; S29 feedback gates. |
| More agents always help | S14 high overhead/dependent-task difficulty | Cost ceiling and serial baseline. |
| Compaction preserves all important rules | S12/S15 describe lossy continuation | Reload authority and test resets. |
| Strict JSON means safe action | Parsing/schema/semantics differ | Application validation and authorization. S18/S19/S20 |
| Local models need end-repeated rules | No universal evidence verified | Low confidence, positional ablation only. |
| temperature=0 ensures reproducibility | Some current APIs ignore/reject sampling controls | Supported settings, pinned environment, repeated trials. S07/S09/S11 |

## What negative studies actually support

S26 v1 uses 138 Python issues/12 repositories plus SWE-bench Lite, one completion per
configuration/task. Generated context often has small negative effects with >20%
average cost increases; human files can help marginally. Removing other documentation
makes generated context more useful. This argues against redundancy, not all policy,
all languages or possible security benefits. Introduction headline percentages and
main-text deltas use different summary wording; avoid one universal effect-size claim.

S27 retrieved v4 main text uses 87 tasks/18 configurations: curated skills average
33.9% → 50.5% (+16.6 percentage points). Self-generated skills are evaluated separately
on three dedicated harness configurations and underperform baseline. Older 84-task/
11-domain summaries are not interchangeable. Deficits include discovery and creator/
solver overhead, not just content quality. Complexity comparisons do not establish
an optimal token count for this package; stronger length-matched controls are needed.

S29 is a positive preprint on externally scored bounded optimization, not independent
replication of this meta-skill or proof that transfer always works. S28 was checked
via abstract and concerns historical intrinsic correction, not all current reasoning.

## Failure-to-layer diagnosis

Absent tool: implement/configure capability, not stronger prompting.
Malformed call: inspect serialization/template/parser/schema before adding prose.
Too many calls: inspect overlap, pagination, truncation, retry wrappers.
Missed goal: specify outcome/scope, not a grander persona.
Late instruction loss: inspect assembled context and recovery.
Good forced-load output but no activation: routing, not body quality.
Activation everywhere: narrow intent boundary, not a stronger core.
Lint passes but outcomes worsen: static checks are not usefulness; roll back.
Exception lists grow every iteration: test deletion or redesign the interface.

## Reject before shipping

Reject fabricated tools/features/results, unverifiable guarantees, hidden-CoT demands,
uncontrolled self-modification, answer leakage, unbounded loops and reference text
that authorizes side effects or overrides policy. Static lint only flags hints;
manual/runtime evaluation remains necessary. Do not prune real safety constraints
just because they use "never".
