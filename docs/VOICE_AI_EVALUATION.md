# Voice billing and AI Query reliability review

## Speech-to-text guard

The customer/owner voice-billing audio endpoint currently transcribes with
Sarvam Saaras v4. The adapter returns transcript text and the provider's
detected language, but does not expose per-segment
`no_speech_prob`, `avg_logprob`, or `compression_ratio` values. Therefore
the voice-billing audio endpoint currently runs the text-level ASR guard in
unscored mode; it rejects empty/known hallucinated phrases, repetition loops,
and suspicious vocabulary or prompt echoes when those signals are present.
The segment-level thresholds in `voice_asr_guard.py` are available when an
ASR provider supplies those segment fields, but must not be described as
measured confidence for Saaras transcripts.

This is a conservative heuristic, not an accuracy guarantee. Its defaults
must be calibrated against labelled recordings from actual shops. No real-audio
false-accept, false-reject, or word-error-rate results are claimed. The mobile
app's voice-activity gate is not included in this backend change.

The Saaras keyterm list is capped at 50 entries by the adapter. Cashier-confirmed
shop pronunciation aliases are therefore prioritized ahead of the alphabetical
catalog fallback so approved pronunciations are not silently omitted from larger
shop catalogs.

## Voice billing post-processing

The deterministic layer checks whether proposed custom product names and
quantities are supported by the transcript, resolves each line independently
against the authenticated shop catalog, reports ambiguous catalog matches,
converts compatible mass/volume/count units, and refuses to link incompatible
package units to stock. Packet/box/bottle conversions require explicit pack-size
configuration; no package size is guessed.

The included tests are regression aids. They do not measure Whisper accuracy,
Groq LLM quality, or real checkout correctness. Validate with manually reviewed
shop-floor recordings before production release.

## AI Query date resolution

The added date resolver coverage exercises explicit dates, named months,
relative periods, and requests that should trigger clarification instead of
silently running without a date filter. The tests validate deterministic date
resolution only; they do not prove SQL generation, tenant isolation,
translation, or answer quality.

## Deliberately excluded

A process-local response cache is not used as idempotency protection: it
cannot coordinate concurrent requests, multiple Uvicorn workers, or multiple
Render instances. Reliable cross-instance replay protection needs a shared
Redis/database-backed idempotency record and client-generated request IDs.
The parse endpoint only creates a draft, not an invoice or stock movement,
so idempotency should be designed around the actual invoice/stock commit path
if retry protection is required.


## Multi-item translation and price validation

The translation and structured-extraction output budgets scale with transcript
length, while remaining capped. This avoids using a short single-item output
budget for a long spoken bill. The complete translated search text is retained
for catalog candidate retrieval rather than being clipped to a short UI-summary
length.

Leading INR symbols are preserved through normalization so a phrase such as
`₹50 rice` retains its currency cue for price grounding. A model-declared
ambiguous price falls back to the current catalog price only as a draft value
and now raises an explicit confirmation requirement. When a spoken line total
cannot be represented exactly as a two-decimal per-unit price, the server marks
the line for confirmation instead of silently changing the spoken total.

These are deterministic contract improvements. They do not measure live ASR
word error rate or prove end-to-end cashier accuracy; those require reviewed
recordings and checkout outcome labels.

### Telugu inflected measurement forms

Telugu speech can attach grammatical endings to spoken units. The same kilogram
unit may appear as `కేజీ`, `కేజీలు`, or `కేజీల`; gram and kilogram forms
also occur with inflected endings. These forms must be canonicalized before
per-line quantity evidence is segmented. Regression coverage includes a
multi-item utterance with a quantity and line total on each product line.


## Voice product identity states

Every parsed line exposes a categorical `product_identity_status`:

- `verified_catalog`: complete product identity has sufficient transcript/catalogue evidence.
- `custom_untracked`: the full custom product name is supported by the source transcript but no catalogue product is linked.
- `needs_confirmation`: identity is ambiguous or its translation/source phrase is not verified.

`identity_requires_confirmation` mirrors the third state. When identity is unresolved, `product_id` is deliberately null; `catalog_candidate_id` is only a candidate and must not be used for stock deduction until the cashier explicitly reviews the product name. Quantity/unit grounding and price grounding remain separate fields and must be reviewed independently.

## Shop alias cache and correction learning

Shop pronunciation aliases remain scoped by authenticated shop ID and language. An alias is activated only after three matching owner/cashier confirmations and only if it does not conflict with another active catalogue name. The in-process prompt-vocabulary cache is TTL-bound and size-bounded; it is a performance cache, not a source of truth. The database alias record remains authoritative.

The Flutter sales-entry flow should submit an alias correction only after a sale containing that reviewed line has successfully saved. The request must include the server-returned `invoice_id` and `invoice_line_item_id`; both invoice create and offline-sync responses now return those IDs on every line. The backend verifies the invoice and stock-linked line belong to the authenticated shop and that the line product matches the requested catalogue product. A unique database event is recorded per saved invoice line, so repeated requests and concurrent retries cannot increase the counter twice. Requests without these server-issued IDs are safely ignored for learning. On migration, legacy alias counters are reset and existing phrases are retained but deactivated, because older counters have no auditable event history. Each alias must therefore earn three new, distinct saved-sale confirmations before activation. Failed or abandoned drafts must not teach the recognizer. Alias sync is best-effort and must never roll back a completed sale.

## Sarvam latency and cost telemetry

The audio parse response includes `timing_ms` and `usage_metrics` with audio byte count, duration measured from the uploaded media, attempted Sarvam modes and call count. Client-supplied `audio_duration_ms` is ignored for security and accounting; duration is parsed from the media container before any provider request. Cost is estimated only when the deployment configures the applicable per-minute rates:

- `SARVAM_VOICE_BILLING_STT_COST_PER_MINUTE_INR`
- `SARVAM_VOICE_BILLING_TRANSLATION_COST_PER_MINUTE_INR`

These values must be copied from the shop owner's current Sarvam plan/invoice configuration. The application deliberately contains no assumed provider prices. Without a duration or the required configured rate, the response reports a null estimate and an explicit status instead of manufacturing a cost.

The `audio_duration_ms` multipart field is optional for older clients. Updated Flutter voice recording sends the recorded duration when it has it. Metrics exclude transcripts, audio contents, filenames and customer identifiers.

## Real-audio staging evaluation

Run the dedicated manual workflow `.github/workflows/staging-voice-billing-audio.yml` only against a dedicated staging deployment. Set `STAGING_BASE_URL`, `STAGING_TEST_EMAIL`, and `STAGING_TEST_PASSWORD` as Actions secrets. The URL guard rejects known production hosts.

Before the workflow can pass, add a reviewed manifest and recording files under `tests/fixtures/voice_billing_audio/`. Each manifest case defines its language, clip file, expected canonical product names, quantities and spoken prices, plus optional expected display names and identity states. The evaluator calls only the voice parse endpoint, not invoice or stock mutation endpoints. It compares each returned line to the labelled expected lines and uploads only sanitized case IDs and pass/fail metrics.

Do not include customer names, phone numbers, payment data, or other private conversation content in fixture recordings. Use recordings made with the speaker's informed permission. No sample recordings are fabricated or included by this change. Until a real labelled dataset and staging credentials are supplied and the workflow passes, real-audio accuracy remains unverified.


## Accuracy-first Saaras verification

Voice billing, owner assistant voice and AI Query voice now call Saaras v4 sequentially in `codemix`
and standard `transcribe` modes. For billing, the code-mixed transcript is the extraction source and the number-normalized standard transcription is used as a consistency check. Agent and AI Query voice requests apply the same gate before agent reasoning or query execution. Before extraction, the service
compares the two detected language codes and normalized numeric evidence using
the existing multilingual number vocabulary. A language or number disagreement,
or a failed verification call, stops the request and returns a clarification
instead of creating a bill draft or running an assistant/query action.

The two modes are outputs from the same Saaras model, not independent ASR
providers. Agreement is not an acoustic confidence score and does not prove that
product names or quantities are correct. The existing per-line source-transcript
grounding, catalogue resolution and explicit owner confirmation remain required.
The endpoint sends no catalogue keyterms to Saaras. Two ASR calls are made per
recording, and the configured STT cost rate is applied to both attempts.

## Synchronous recording length

The voice-billing, Ask Query transcribe/voice, and agent voice upload routes inspect the uploaded media and enforce the 30-second ceiling before calling Sarvam. The limit is based on the parsed media duration, not a client-reported form value. The shared validator also enforces each endpoint's existing byte-size limit and rejects files whose media duration cannot be verified. Longer audio is not silently truncated or sent through an unsupported REST request; it requires a separately implemented Batch or Realtime integration before the UI should offer longer recordings.

## Extractor resilience

Voice billing uses tolerant JSON extraction, a single guided retry, optional explicitly configured model fallback and a hard 40-second end-to-end request deadline. Five prompt examples cover price interpretation, missing quantities, Romanized Hindi, Telugu and missing product names. These examples are not measured accuracy gains; evaluate using consented and reviewed recordings.
