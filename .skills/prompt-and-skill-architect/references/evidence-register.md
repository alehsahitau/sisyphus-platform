# Evidence register and source locators

Reviewed 2026-11-24. Confidence is within scope, not predicted performance lift.
Normative claims need the owning spec; same-provider pages are not independent empirical triangulation.

## Principles

### P01 — High — Normative
Use name+description, valid limits, matching directory; keep portable ASCII naming.
Sources: S01. Limits: Unicode wording ambiguous; ASCII is this package interoperability profile.

### P02 — High — Triangulated practice
Keep minimal sufficient core and load focused resources on demand.
Sources: S01, S02, S12, S17, S27. Limits: Not a universal shortest-is-best claim; benchmark content-size comparisons can be confounded.

### P03 — High — Triangulated practice
Inspect actual runtime, tools and failure traces before choosing an intervention.
Sources: S02, S13, S16, S18. Limits: Discovery gate is package policy derived from these sources, not Agent Skills schema.

### P04 — High — Triangulated practice
Compare matched baseline and candidate in isolated trials; protect held-out tests.
Sources: S03, S04, S16, S27, S29. Limits: Small pilot does not prove production reliability.

### P05 — Medium — Model-scoped
Do not impose visible chain-of-thought on reasoning models; test goal/constraint prompting first.
Sources: S06, S05, S09. Limits: Claude worked examples and Gemini planning templates are explicit counterexamples to a blanket ban on steps.

### P06 — Medium — Conflicting vendor defaults
Few-shot is a model/task-specific hypothesis, not a universal requirement.
Sources: S05, S06, S09. Limits: OpenAI zero-shot first vs Google always examples vs Claude 3-5; test locally.

### P07 — High — Triangulated practice
Tool templates, parsers and schema enforcement require explicit integration tests.
Sources: S18, S19, S20. Limits: Hosted and local serving guarantees differ; no format guarantees semantic correctness.

### P08 — High — Triangulated practice
Delegate independent work with objective, boundaries, tools and output contract.
Sources: S14, S17, S16. Limits: Isolation of context does not imply sandbox or permission isolation.

### P09 — Medium — Triangulated synthesis
Persist goal, decisions and verified artifacts; rehydrate authoritative constraints after compaction.
Sources: S12, S15, S17. Limits: No prose can guarantee preservation; runtime reload and tests required.

### P10 — High — Triangulated practice
Prefer minimal change or no-skill outcome over untested skill proliferation.
Sources: S02, S13, S26, S27. Limits: Negative automatic-authoring results do not prove no authored skill can help.

### P11 — Medium — Triangulated synthesis
Bound refinement and accept only externally evaluated improvements.
Sources: S03, S16, S28, S29. Limits: Historical intrinsic-self-correction evidence is not a universal prohibition.

### P12 — Medium — Operational synthesis
Define goal, invariants, review boundary and observable Definition of Done.
Sources: S06, S15, S16. Limits: Goal engineering and loop engineering are operating labels, not one normative scientific standard.

### P13 — Medium — Implementation policy
Enforce security and budgets in harness, not merely prose or allowed-tools.
Sources: S01, S16, S19. Limits: Skills are guidance, not a security boundary; policy numbers configurable.

### P14 — Low — Rejected claim (not an active principle)
XML always beats Markdown; all local models need instructions repeated at end.
Sources: S05, S09, S19. Limits: Rejected from core: no universal evidence.

### P15 — Medium — Live observation
Use live provider catalog only as a discovery seed; verify exact endpoint and tenant capabilities.
Sources: S07, S08, S10, S21, S22, S30. Limits: Catalog corroboration within provider is not independent model evaluation; aliases drift.

## Source locators

### S01 — Agent Skills specification
URL: https://agentskills.io/specification
Type: normative. Checked 2026-11-24. Scope: name description limits; progressive disclosure; experimental allowed-tools.

### S02 — Skill creator best practices
URL: https://agentskills.io/skill-creation/best-practices
Type: official guidance. Checked 2026-11-24. Scope: real artifacts, moderate detail, calibrated control.

### S03 — Skill output evaluations
URL: https://agentskills.io/skill-creation/evaluating-skills
Type: official guidance. Checked 2026-11-24. Scope: with/without skill; clean contexts; evidence-based assertions.

### S04 — Optimizing skill descriptions
URL: https://agentskills.io/skill-creation/optimizing-descriptions
Type: official guidance. Checked 2026-11-24. Scope: positive/negative triggers; repeated runs; split selection.

### S05 — Claude prompting best practices
URL: https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/claude-prompting-best-practices
Type: live official documentation. Checked 2026-11-24. Scope: XML, examples, adaptive thinking, model-specific exceptions; extraction truncated near end.

### S06 — OpenAI reasoning best practices
URL: https://platform.openai.com/docs/guides/reasoning-best-practices
Type: official legacy-scoped guidance. Checked 2026-11-24. Scope: zero-shot first; avoid eliciting CoT; o-series scope, not current catalog.

### S07 — OpenAI latest model guide
URL: https://developers.openai.com/api/docs/guides/latest-model
Type: live official documentation. Checked 2026-11-24. Scope: GPT-6.2 API changes; no independent dated release verified.

### S08 — OpenAI model catalog
URL: https://developers.openai.com/api/docs/models
Type: live official documentation. Checked 2026-11-24. Scope: current advertised model IDs, not tenant availability.

### S09 — Gemini prompt design
URL: https://ai.google.dev/gemini-api/docs/prompting-strategies
Type: live official documentation. Checked 2026-11-24. Scope: few-shot and Gemini 3 guidance; internally mixed legacy/new advice.

### S10 — Gemini latest catalog
URL: https://aistudio.google.com/docs/latest-model
Type: live official documentation. Checked 2026-11-24. Scope: Gemini 4 Carbon/Neon/Hydrogen; not independently dated release verified.

### S11 — Gemini migration guide
URL: https://ai.google.dev/gemini-api/docs/gemini-3
Type: live official documentation. Checked 2026-11-24. Scope: 3.6+ sampling and prefill changes; redirects/relabels older route.

### S12 — Effective context engineering
URL: https://www.anthropic.com/research/effective-context-engineering-for-ai-agents
Type: official engineering. Checked 2026-11-24. Scope: 2025-09-29; minimal sufficient context, compaction and isolation.

### S13 — Writing effective tools
URL: https://www.anthropic.com/research/writing-tools-for-agents
Type: official engineering. Checked 2026-11-24. Scope: 2025-09-11; ergonomic tools, traces, held-out evaluation.

### S14 — Multi-agent research system
URL: https://www.anthropic.com/research/multi-agent-research-system
Type: official engineering. Checked 2026-11-24. Scope: 2025-06-13; delegation, artifacts; 15x compared with CHAT, not single agents.

### S15 — Long-running harnesses
URL: https://www.anthropic.com/research/effective-harnesses-for-long-running-agents
Type: official engineering. Checked 2026-11-24. Scope: 2025-11-26; incremental progress and recovery.

### S16 — Demystifying agent evals
URL: https://www.anthropic.com/research/demystifying-evals-for-ai-agents
Type: official engineering. Checked 2026-11-24. Scope: 2026-01-09; outcomes, isolation, balanced sets; extraction tail truncated.

### S17 — LangChain context engineering
URL: https://blog.langchain.com/context-engineering-for-agents/
Type: official engineering. Checked 2026-11-24. Scope: 2025-07-02; write select compress isolate.

### S18 — Qwen function calling
URL: https://qwen.readthedocs.io/en/latest/framework/function_call.html
Type: official implementation guide. Checked 2026-11-24. Scope: Qwen3 specific; Hermes template; avoid stopword ReAct in thinking mode.

### S19 — vLLM tool calling
URL: https://docs.vllm.ai/en/latest/features/tool_calling/
Type: official implementation guide. Checked 2026-11-24. Scope: page 2026-11-20; parser/backend/strict-specific behavior.

### S20 — DeepSeek tool calls
URL: https://api-docs.deepseek.com/guides/tool_calls
Type: official API documentation. Checked 2026-11-24. Scope: strict beta endpoint, schema subset, required fields.

### S21 — DeepSeek changelog
URL: https://api-docs.deepseek.com/updates/
Type: official release log. Checked 2026-11-24. Scope: full changelog read; current Flash update 2026-10-17 and application APIs 2026-11-13.

### S22 — Qwen4-Max release
URL: https://qwen.ai/blog?id=qwen4-max
Type: official release. Checked 2026-11-24. Scope: body dated 2026-11-16; hosted; smaller open models forthcoming.

### S23 — Qwen3.6-27B release
URL: https://qwen.ai/blog?id=qwen3.6-27b
Type: official release. Checked 2026-11-24. Scope: 2026-04-22; open weights; search excerpt.

### S24 — Mistral Large 4 weights
URL: https://mistral.ai/news/mistral-large-4-oss/
Type: official release. Checked 2026-11-24. Scope: full release read; open weights; date 2026-10-29 crosschecked RSS; modified MIT-style Mistral Ecosystem Open-Weight license.

### S25 — AGENTS.md standard
URL: https://agents.md/
Type: official format. Checked 2026-11-24. Scope: project instructions; runtime hierarchy still authoritative.

### S26 — Evaluating AGENTS.md v1
URL: https://arxiv.org/html/2602.11988v1
Type: empirical preprint. Checked 2026-11-24. Scope: 138 Python instances/12 repos + SWE-bench Lite; single trial; main text read, references tail truncated.

### S27 — SkillsBench v4
URL: https://arxiv.org/html/2602.12670
Type: empirical preprint. Checked 2026-11-24. Scope: 87 tasks/18 configurations; main sections read; long appendices not fully retrieved.

### S28 — Intrinsic self-correction limitations
URL: https://arxiv.org/abs/2310.01798
Type: ICLR 2024 paper, abstract checked. Checked 2026-11-24. Scope: historical reasoning-model scope; not proof for 2026 models.

### S29 — SkillOpt v1
URL: https://arxiv.org/html/2605.23904v1
Type: empirical preprint. Checked 2026-11-24. Scope: bounded edits, train/selection/test, positive evidence for feedback optimization; extraction truncated after methods/results.

### S30 — Claude model announcements
URL: https://www.anthropic.com/news/models
Type: official release index. Checked 2026-11-24. Scope: full release index read; Fable/Mythos 5.2 dated 2026-11-09.

### S31 — Mistral official RSS
URL: https://mistral.ai/news/rss
Type: official release feed. Checked 2026-11-24. Scope: confirms Large 4 weights 2026-10-29; search excerpt.

## Revalidation
Stable mechanisms guide diagnosis; volatile model/API facts need exact-target revalidation.
Some long source extractions truncate appendices/endings; only retrieved sections are
used. Search-only release observations are labeled and need reopening for API decisions.
Downgrade disputed claims; record changed dates and material diffs. P14 is a rejected
generalization. State labels, manifest checks, lint profile, pilot caps and packaging
are explicit engineering policies, not research-proven optimal constants.

## Short evidence excerpts

- S01, Progressive disclosure: "Keep your main `SKILL.md` under 500 lines." Normative owner; distinguish format from recommended budgets.
- S02, Start from real expertise: "The key is feeding domain-specific context into the creation process."
- S06, Prompting: "Try zero shot first, then few shot if needed" — o-series guide, not universal GPT rule.
- S09, Zero-shot vs few-shot: "We recommend to always include few-shot examples in your prompts." This conflicts with S06 as a universal default.
- S14, delegation: "Each subagent needs an objective, an output format, guidance on the tools and sources to use, and clear task boundaries."
- S16, graders: "it's often better to grade what the agent produced, not the path it took." Mandatory policy gates still need process checks.
- S27, Finding 1: "Skill efficacy is therefore an empirical property of a specific agent stack rather than a universal constant."
- S29, Validation Gate: "plausible textual diagnoses can still hurt the actual target model."
