# Decision evidence

D1 — Inventory/update-first:
[P] https://github.com/sentient-agi/meta-skill-creator/blob/main/skill-creator/SKILL.md

D2 — Instructions versus task skills:
[E] https://code.visualstudio.com/docs/copilot/customization/agent-skills

D3 — Portable format versus host extensions:
[S] https://agentskills.io/specification
[E] https://code.claude.com/docs/en/skills

D4 — Conditional resources and progressive disclosure:
[S] https://agentskills.io/specification
[P] https://github.com/openai/skills/blob/main/skills/.system/skill-creator/SKILL.md

D5 — Deterministic reusable scripts:
[P] https://github.com/openai/skills/blob/main/skills/.system/skill-creator/SKILL.md
[P] https://github.com/sentient-agi/meta-skill-creator/blob/main/skill-creator/SKILL.md

D6 — Static validity is not task utility:
[R] https://www.skillsbench.ai/skillsbench.pdf
[P] https://github.com/anthropics/skills/blob/main/skills/skill-creator/SKILL.md

D7 — Routing and execution are separate:
[E] https://code.visualstudio.com/docs/copilot/customization/agent-skills
[P] https://github.com/anthropics/skills/blob/main/skills/skill-creator/SKILL.md

D8 — Comparative baselines:
[R] https://www.skillsbench.ai/skillsbench.pdf
[P] https://github.com/anthropics/skills/blob/main/skills/skill-creator/SKILL.md

D9 — Execution evidence and traces:
[R] https://arxiv.org/abs/2607.05297
[P] https://github.com/anthropics/skills/blob/main/skills/skill-creator/SKILL.md

D10 — Draft/promotion separation:
Local safety policy. Not a requirement of Agent Skills.
Motivation: format, permissions and execution are different contracts.
[S] https://developers.cloudflare.com/agents/concepts/agent-skills/index.md

D11 — Separate task and meta improvement loops:
[R] https://arxiv.org/abs/2607.05297
[R] https://ar5iv.labs.arxiv.org/html/2601.21557
[P] https://github.com/taowangcheng/Skill-Infinity

D12 — Contract-preserving refactor:
Local engineering procedure, not a formal equivalence proof.
[R] https://www.skillsbench.ai/skillsbench.pdf
[P] https://github.com/anthropics/skills/blob/main/skills/skill-creator/SKILL.md

Evidence strength:

- Specification constrains syntax.
- Repository instructions demonstrate an implementation.
- Paper results apply to its reported experiments.
- Local policy is a proposed operational choice.

Do not silently upgrade one kind of evidence into another.
