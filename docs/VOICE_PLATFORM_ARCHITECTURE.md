# Retail Mind Voice Platform — Accuracy-First Architecture

## Decision

Voice checkout accuracy is more important than shaving a few seconds off a recording. Saaras v4 remains the speech provider. Voice billing, owner assistant voice and AI Query voice use two sequential renderings of the same recording:

1. `codemix` is the primary transcript for Telugu-English and other code-mixed speech.
2. `transcribe` is a standard, number-normalized verification rendering. The backend compares detected language and numeric evidence before it invokes extraction.

These are two modes of the same Saaras model, **not two independent recognition providers**. Agreement is a useful consistency signal, not a calibrated confidence score, word-error-rate measurement, or guarantee that every product name is correct. The real-audio evaluation process below remains mandatory.

## Request architecture

```mermaid
flowchart TD
    A[Mobile / Web voice capture] --> B[Authenticated FastAPI upload]
    B --> C[Media validation: type, bytes, duration]
    C --> D[Saaras v4 codemix]
    D --> E[Transcript sanity guard]
    E --> F[Saaras v4 transcribe]
    F --> G[Transcript sanity guard]
    G --> H[Language + numeric evidence agreement]
    H -->|Mismatch / provider error| I[Fail closed: ask user to record again]
    H -->|Agreement| J[Multilingual extraction model]
    J --> K[Shop-scoped catalogue resolution]
    K --> L[Quantity / unit / price grounding]
    L --> M[Bill preview + clarification state]
    M --> N[Explicit owner review and confirmation]
    N --> O[Existing invoice + stock transaction]
```

## Processing stages and trust boundaries

### 1. Authenticated capture and media validation

- Owner/customer authentication and shop scoping are enforced by the existing route dependencies.
- The backend validates media type, actual file size, and parsed media duration before spending provider tokens.
- The synchronous REST path remains limited to short recordings (the existing 30-second ceiling). Longer recordings need a separately designed batch/realtime path; they are not silently truncated.

### 2. Speech recognition and verification

- Saaras v4 `codemix` is the primary transcript format for code-mixed speech.
- The original audio is then sent to Saaras v4 `transcribe`. Standard transcription normalizes spoken numbers, making the numeric comparison less sensitive to word-versus-digit formatting. The backend does not inject the shop catalogue as ASR keyterms: this avoids biasing the recognizer toward a product that the speaker did not say.
- Both outputs pass the existing text-level guard for empty speech, known silence hallucinations, repetition loops, and prompt echoes.
- A deterministic number parser normalizes supported spoken number forms (including Telugu number words and common ASR variants) into an ordered numeric sequence. It preserves repeated values and catches reordered numeric phrases, but does not independently assign each value to a quantity/price role or prove the utterance's full structure matched.
- Both modes must return the same non-empty detected language code. If either language is missing, the codes differ, or the ordered numeric evidence differs, voice billing returns `needs_clarification=true` and **does not call the bill extractor**. Agent voice and AI Query return HTTP 422 clarification errors before the chat model or query-generation pipeline executes.
- A provider error in the verification stage is fail-closed. There is no one-pass downgrade that would skip the second check.

The Saaras REST response does not expose reliable word-level acoustic confidence values in this integration. A returned `language_probability` is a language-detection signal, not a confidence score for quantities, prices, or product names.

### 3. Extraction and data grounding

- The multilingual extraction model interprets the agreed primary transcript. Translation may help catalogue search, but the original transcript remains the source of truth for numeric grounding.
- Each proposed product is resolved independently against the authenticated shop's catalogue. Ambiguous matches remain unresolved; a candidate product ID is not a stock identity.
- Quantities, units, and spoken prices are checked against the source utterance. Incompatible package conversions are not guessed.
- The deterministic parser is conservative: unsupported or ambiguous content is surfaced as a question rather than silently rewritten.

### 4. Draft and financial commit boundary

- The voice parse endpoint creates a draft/preview only. It does not create an invoice or deduct stock.
- Financial writes remain behind the existing explicit owner confirmation path and server-generated preview hash.
- The existing invoice/stock transaction, idempotency protections, audit records, and persisted-result verification remain the only commit path.
- Replaying a voice upload cannot itself create a second invoice because the ASR endpoint is not a financial write endpoint.

## AI assistant voice settings

- The agent's default voice reasoning model is `openai/gpt-oss-120b`.
- A smaller voice model is not selected automatically on a transient failure. This avoids silently trading answer/tool-selection quality for availability. A deployment may explicitly configure `RETAIL_MIND_AGENT_VOICE_FALLBACK_MODEL` only after evaluating that fallback against its own voice tasks.
- Non-voice chat keeps its existing model and fallback configuration.
- Sarvam Bulbul TTS remains a separate speech-output service. Changing ASR mode or the reasoning model does not change TTS model/speaker configuration.

## Reliability, security, and observability

- Each ASR request is bounded by the existing audio size/duration limits and provider timeout.
- Provider errors are mapped to safe client statuses; provider authentication failures are not presented as user-login failures.
- The service never logs raw audio, transcripts, spoken customer details, prompt contents, API keys, or provider response bodies.
- Stage telemetry records durations, selected model/mode, status, call count, and sanitized agreement statistics.
- ASR failure, mode disagreement, or verification unavailability stops the pipeline before extraction or financial mutation.
- Shop-specific catalogue lookup and persisted business actions remain inside existing authenticated server-side tools; the language model does not receive direct database, arbitrary HTTP, or shell access.

## Cost and latency impact

Voice billing intentionally performs two Saaras calls per accepted recording. This adds provider usage and latency, and the estimate is calculated using the deployment's configured Saaras per-minute rate for each attempted mode. No provider price is hard-coded. Missing rates produce an explicit unavailable estimate rather than a fabricated amount.

This is an accuracy-oriented trade-off. Measure p50/p95 ASR, verification, extraction, and total request duration after deployment; do not infer latency improvement from CI results.

## Accuracy evaluation and rollout gates

Before enabling broad production traffic:

1. Collect speaker-consented, privacy-reviewed shop-floor recordings across Telugu, English, Telugu-English code-mix, and other supported shop languages.
2. Label the exact spoken products, quantities, units, unit prices/line totals, and expected language for each clip.
3. Run the dedicated staging voice-billing audio workflow against a dedicated staging deployment.
4. Track word error rate and, more importantly, product-identity accuracy, quantity exact-match, price exact-match, false bill-line rate, clarification rate, and end-to-end draft correctness.
5. Inspect false accepts and false rejects manually. Do not tune the guard to optimize latency at the expense of false bill lines.
6. Promote only after the labelled corpus passes the agreed business thresholds and the financial confirmation flow remains green.

The existing workflow requires `STAGING_BASE_URL`, `STAGING_TEST_EMAIL`, and `STAGING_TEST_PASSWORD` Actions secrets plus a reviewed fixture manifest/recordings. The workflow is designed to call the voice parse endpoint only; it must not create invoices or mutate stock.

## Configuration

| Variable | Default / behavior |
|---|---|
| `SARVAM_STT_MODEL` | `saaras:v4` |
| `SARVAM_API_KEY` | Required provider credential; store in AWS SSM SecureString and reference it from EB secrets |
| `RETAIL_MIND_AGENT_VOICE_MODEL` | `openai/gpt-oss-120b` |
| `RETAIL_MIND_AGENT_VOICE_FALLBACK_MODEL` | Empty (no silent downgrade); configure only after accuracy evaluation |
| `SARVAM_VOICE_BILLING_STT_COST_PER_MINUTE_INR` | Optional; set to the actual account rate to estimate both ASR passes |

## Explicit non-goals

- This change does not claim that two modes are independent ASR engines.
- It does not claim a measured word-error rate or guaranteed transcription accuracy.
- It does not replace Sarvam or change the configured Bulbul TTS voice.
- It does not make long recordings asynchronous or add a queue. The current REST route remains short-audio synchronous.
- It does not change invoice/stock write semantics or bypass owner confirmation.
