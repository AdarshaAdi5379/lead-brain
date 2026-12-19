# Phase 8.2 — Remote and cloud AI: incomplete

## Latest continuation

- As an interim safeguard, `LocalAgentModel` now rejects non-loopback inference endpoints. The host must be the literal `127.0.0.1` or `::1`; DNS names and remote endpoints are rejected. This restricts existing agent configuration and does not implement authorized remote agent inference. It leaves the existing browser isolation architecture intact.
- Agent, provider, credential and AI-free SQLite focused tests: **29 passed** (`/tmp/lead-phase82-agent-final.log`); scoped compilation and whitespace checks passed. A new regression rejects metadata, private and external agent endpoints. No real browser container test was run for this change.
- Consent and revocation, destination-pinned inference transport, data minimization, and actual SaaS security verification remain unimplemented. Extraction and chat still accept remote endpoints without the requested consent and SSRF boundary. Do not treat the interim agent restriction as completing Phase 8.2.

**Phase 8.3 readiness: NO-GO. Production: NO-GO.**

## Changes verified

- `src/llm/openai_responses.py` no longer uses `OPENROUTER_API_KEY` as a fallback credential for Groq, Gemini or another provider. An OpenAI-compatible extraction endpoint now receives `LLM_API_KEY` when explicitly configured. Provider HTTP exception messages no longer include the response body, which can contain secrets or private information.
- `tests/test_phase82_credentials.py` covers credential isolation and error-message redaction. Existing OpenRouter tests now explicitly name the provider when directly testing key resolution.
- Targeted suite: **62 tests passed**, including the credential tests, existing provider and chat tests, and the Phase 8.1 SQLite AI-free fixture (`/tmp/lead-phase82-targeted-final.log`). Compilation and scoped whitespace checks passed. An earlier run failed two direct key-resolution tests that assumed the provider defaulted to OpenRouter; those tests were updated to specify the provider explicitly.

## Required work still outstanding

- Provider/model/task/workspace consent, durable revocation and enforcement at every extraction, chat, visual and agent dispatch path have not been implemented.
- Administrator endpoint allowlisting, connection-level DNS pinning, redirect control and SSRF protection for inference transports have not been implemented. The current provider health checks alone do not establish network safety.
- Existing remote and cloud-compatible transport paths have not been comprehensively integrated or verified for consent, isolation, revocation, authentication, rate-limit and quota behavior. Data minimization and scoped workspace authorization are not established.
- The real SaaS AI-free and browser-agent security integration tests were not rerun for this work. Existing Phase 8.1 evidence is historical and does not establish Phase 8.2 acceptance.

Do not use this partial change as evidence that configuring an external provider provides the requested data-sharing or SSRF protections. No paid inference or model download was performed.
