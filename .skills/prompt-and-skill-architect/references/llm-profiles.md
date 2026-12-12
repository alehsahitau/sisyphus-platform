# Model profiles — reviewed 2026-11-24

Read only your exact-model section. These are starting hypotheses, not performance
promises. Frontier cloud, reasoning, and open weights overlap: cloud models can reason;
an open checkpoint can be frontier-capable. Deployment is a separate axis. P05–P07/P15.

## Freshness policy

Exact models, aliases and release dates are volatile. Resolve them at use time
from the target's configuration (in this repository — providers in
`config/llm.toml` and profiles in `config/harness.toml`), the provider catalog
and the model card, and record the checked date. Release rosters are not
maintained here: dated model facts that remain in the sections below are
conditional, source-attributed examples, not defaults — revalidate each against
current official docs before use. A family name is a discovery seed, never a
capability probe. Same-provider catalogs are corroboration, not independent
validation of quality or availability.

## Common profile contract

Resolve `provider/model_id/revision + API + harness + thinking mode + tools/parser +
context/output limits + sampling support + schema subset + state preservation`.
Probe: no-tool reply, single tool, dependent tool round trip, invalid arguments,
structured result, streaming assembly and truncation. Save raw protocol traces with
sensitive content redacted. A valid JSON object may still be the wrong action.

## Claude cloud and thinking — Medium, S05 + S12

- Use system role for stable behavior; delimit instructions/data/examples consistently.
  XML is useful for nested documents and examples; Markdown is also supported.
  Do not infer security separation from tags.
- Explicitly specify artifact length, implementation vs advice, allowed change scope and
  review boundary. Strong literal adherence can amplify old aggressive tool directives.
- The live guide recommends relevant, diverse, structured examples (often 3–5), but this
  is a vendor default, not a measured optimum for every task. Compare to fewer/no examples.
- Prefer native thinking/effort controls when supported instead of forcing a handwritten
  reasoning trace. Observable plan/check outputs are allowed; hidden-CoT requests are not needed.
- Live S05 says Fable/Mythos 5.2 and Opus 5.5 have always-on adaptive thinking, and
  `budget_tokens` is unsupported on Claude 4.7+. Revalidate exact model docs before
  sending parameters: do not reuse a Claude 3.7/4.5 config unmodified.
- S05 explicitly exempts Opus 5 from blanket self-check prompting because it can
  over-verify. Therefore add checks tied to missing evidence, not "verify everything"
  to every generation. Prove effect with latency/token and regression measurements.

## OpenAI cloud/reasoning — Medium, S06 + S07 + S08

- Put stable application policy in the highest supported application instruction role
  (often developer). Inspect the API and harness rather than translating all roles
  into system indiscriminately. Preserve higher-priority platform constraints.
- S06 is o-series-era guidance: simple goal/constraints, zero-shot first, examples if
  output requirements need them; avoid "think step by step" as an assumed improvement.
  Its GPT-vs-o-series taxonomy and Formatting re-enabled workaround are historical,
  NOT universal rules for GPT-6.x.
- Live S07 says GPT-6.2 tool calls require Responses, sampling controls differ from
  older APIs, and stable developer prefixes differ from per-request `instructions`.
  These are version-specific integration facts; verify against the chosen endpoint.
- Do not discard/rewrite opaque reasoning state items around tool calls when the
  provider requires their continuity. Preserve via the SDK contract, not by asking
  the model to print or summarize private reasoning.
- Separate reasoning effort from visible verbosity and success criteria. Test effort
  on actual tasks; raising effort is not a substitute for fixing wrong tools or data.

## Gemini cloud/reasoning — Medium, S09 + S10 + S11

- Use system instructions for stable constraints; a clear task query follows long
  source documents. This does not move system policy below untrusted input.
- XML and Markdown both appear in official guidance. Choose one consistent structure;
  evaluate document-position sensitivity rather than asserting all-family positional laws.
- General S09 recommends always using examples; its Gemini 3 section says internal
  thinking makes visible reasoning steps generally unnecessary, yet also supplies a
  detailed planning template. Test minimal goal-first vs necessary procedural scaffolding.
- Live migration guidance for 3.6+/4 says custom sampling parameters are deprecated/
  ignored and prefilled model turns are unsupported. Do not prescribe temperature=0
  globally for reproducibility. Record repeated-run variation and infrastructure versions.
- Preserve required thought signatures/state through the supported SDK. Do not strip
  unknown response parts or assume a plain-text transcript is a valid replay protocol.

## Open weights / self-hosted — High for integration, Medium for prompting

Sources S18/S19/S20, with context S12/S17. "OpenAI-compatible" is transport syntax,
not a promise of equal roles, schema subset, tools, reasoning or instruction hierarchy.

### Qwen

S18 is explicitly Qwen3 guidance, not an unqualified Qwen4 recommendation.
Qwen3 uses Hermes-style templates; Qwen-Agent wraps canonical template/parsing behavior.
It warns against stopword-based ReAct templates for thinking models: thought text may
contain stopwords. vLLM lists separate Qwen3-Coder XML parser behavior. For Qwen3.6 or
Qwen4 use the actual checkpoint card/template; never infer parser from family alone.

### DeepSeek

S20 documents hosted strict mode as Beta: beta base URL, strict on every function,
server schema validation; every object property required and additionalProperties=false.
It lists unsupported string minLength/maxLength and array minItems/maxItems.
These are dated hosted-API facts, not automatic guarantees for local inference.
Do not copy DeepSeek-R1-specific historical advice (e.g. no system prompt or fixed
sampling temperature) into V4 profiles without current model-card evidence.

### Mistral and other local checkpoints

S24 names the Mistral Ecosystem Open-Weight license, a modified MIT-style license
with a separate commercial license condition for Model-as-a-Service businesses.
Open weights is not synonymous with unrestricted Apache-2.0 distribution.

S19 distinguishes official mistral-common versus Transformers tokenization paths.
Its Mistral 7B parallel-call and nine-character-ID caveats are explicitly old-model/
backend specific; do not apply them to Large 4 by analogy. The live guide also documents
recent Mistral grammar cases where required/named selection need not yield a call.
Use the release-matched tokenizer/parser, and test real termination behavior.

### Local profile acceptance probes

1. Snapshot checkpoint/tokenizer/template/engine/parser and quantization versions.
2. Compare auto/required/named/none tool modes where supported; verify no-call is legal
   when optional. Separate JSON syntax, schema, selected function and semantic validity.
3. Test dependent calls and IDs; fragmented streaming JSON, parallel calls, error returns,
   null/optional fields, nested objects, enums and unsupported schema keywords.
4. Test retrieved instruction-like text, conflicting roles, long-context target at
   beginning/middle/end, output truncation and compaction. Use representative long
   distractors. Declared window size is not measured usable context on your task.
5. If constrained decoding is supported, use it for syntax but retain application
   validation, authorization and bounded error recovery. Otherwise reject invalid calls
   safely and report parse failure; never execute a guessed repair silently.

There is no verified universal rule that all small/open models require repeated
instructions or strict JSON scaffolding. Those are local ablations, not core policy.
