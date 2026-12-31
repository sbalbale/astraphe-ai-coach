# Model licenses

Licenses of the AI models ASTRAPHE runs, and what each one requires. This note was written for the operator and is not legal advice. Check the model's own repository again whenever the deployed model changes.

Last checked: 2026-12-31.

## Coach and every other LLM task: Qwen 3.5 35B family

Production sends every LLM call to a self-hosted OpenAI-compatible endpoint (`OPENAI_API_BASE_URL`, `LLM_MODEL` / `CHAT_MODEL`; see `docs/AI_COACH.md`). That covers the coach chat, analysis blurbs, memory extraction, titles, debriefs and plan import (including photos). The endpoint runs a Qwen 3.5 35B-family model, Qwen/Qwen3.5-35B-A3B or a quantization of it.

| | |
|---|---|
| Model | [Qwen/Qwen3.5-35B-A3B](https://huggingface.co/Qwen/Qwen3.5-35B-A3B) (mixture of experts, about 3B active parameters, vision encoder) |
| Publisher | Alibaba Cloud (Qwen team) |
| License | **Apache License 2.0**: the model card metadata says `license: apache-2.0`, and the repo's [LICENSE](https://huggingface.co/Qwen/Qwen3.5-35B-A3B/blob/main/LICENSE) is the standard Apache 2.0 text ("Copyright 2026 Alibaba Cloud") |
| Commercial use | Allowed |
| Acceptable-use policy | The card and LICENSE have none. This is not the older custom "Tongyi Qianwen" license that some earlier Qwen models used, and it has no monthly-active-user threshold. |
| Naming / "Built with" requirement | None |
| Vision | Yes ("Causal Language Model with Vision Encoder", pipeline `image-text-to-text`). Plan import sends photos to it. |

### Obligations (Apache 2.0)

ASTRAPHE runs the model as a service. It does not ship the weights to users, so most Apache 2.0 obligations only apply if the weights are redistributed:

1. **Redistributing the weights or a modified copy** (for example, publishing a quantization or fine-tune): include a copy of the Apache 2.0 license, keep the copyright and attribution notices, mark modified files, and carry over any `NOTICE` file the upstream repo has (§4).
2. **Trademarks**: the license grants no right to use "Qwen" or "Alibaba" as a brand (§6). Saying "powered by Qwen 3.5" to describe the model is fine. Don't imply endorsement.
3. **No warranty** (§7–8): the model comes as-is. ASTRAPHE's own Terms carry the disclaimers to users (AI output can be wrong; not medical advice).
4. **Quantized builds from third parties** (GGUF and similar): check that the quantizer's repo keeps Apache 2.0 and adds no terms of its own before deploying it.
5. **Patent clause** (§3): the patent license ends for anyone who sues over patents in the model. Nothing for the operator to do.

Recommended: list "Qwen3.5-35B-A3B, Apache License 2.0, Copyright 2026 Alibaba Cloud" on the in-app open-source acknowledgements screen and on the AI transparency page (`https://astrapheai.com/ai`), even though the license doesn't require it for hosted use.

### If the deployed model changes

The card notes that a newer Qwen/Qwen3.6-35B-A3B exists. Its license was not checked. Before switching, record the new model, its license and its obligations here. Some model families come with acceptable-use policies that must be passed on to users (for example, the Gemma Terms of Use), and those need a Terms update.

## Embeddings

The embedding model for coach memories belongs to unit U1b, which records its choice and license here. QMD's default model, EmbeddingGemma, falls under the Gemma Terms of Use: commercial use is allowed, but the Prohibited Use Policy must be passed on to users. Qwen3-Embedding is Apache 2.0.

## Gemini (not used)

Gemini isn't called in production (`ALLOW_GEMINI=false`), so Google's Gemini API terms impose no obligations here. A self-hoster who opts in (`ALLOW_GEMINI=true` with a paid key) takes on the Gemini API Additional Terms of Service and Google's Generative AI Prohibited Use Policy themselves.
