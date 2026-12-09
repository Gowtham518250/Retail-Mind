# Real-audio voice-billing staging fixtures

This directory intentionally contains no fabricated recordings. Add real, manually
reviewed shop-floor clips only after the speaker has given informed permission.

## Requirements

- Record a cashier/owner speaking naturally in the selected language.
- Include a mix of regional accents, brand names, compound product names, quantities,
  units, per-item prices and line totals.
- Include a few code-switching examples (for example Telugu product names with English
  brand names).
- Do not record customer names, phone numbers, addresses, payment details or private
  conversations. Keep clips limited to product/quantity/price utterances.
- Label every clip against the shop's actual canonical English catalogue product name
  and the expected numeric values before running the evaluator.
- Use a dedicated staging shop seeded with the products needed by the manifest. Never
  point the evaluator at production; the URL safety check rejects known production hosts.

## Manifest format

Create manifest.json with a non-empty cases array. audio_file is repository-relative.
audio_duration_ms is optional but recommended for Sarvam cost telemetry.

Example shape (illustrative metadata only; it is not an audio sample):

    {
      "cases": [
        {
          "id": "te_brand_compound_001",
          "audio_file": "tests/fixtures/voice_billing_audio/te_brand_compound_001.wav",
          "language_code": "te-IN",
          "audio_duration_ms": 6200,
          "expected_detected_language": "te",
          "expected_items": [
            {
              "product_name_en": "Nandini GoodLife Milk",
              "quantity": 2,
              "unit_price": 40,
              "product_identity_status": "verified_catalog",
              "display_name_contains": "పాలు"
            }
          ]
        }
      ]
    }

The evaluator verifies exact expected line count, canonical product identity, quantity,
unit and price grounding, optional localized display name, and optional detected language.
It only calls the voice parse endpoint; it does not create invoices or change stock.

The workflow fails when the manifest is absent or any labelled case fails. A successful
workflow is evidence only for the specific supplied clips and staging catalogue, not a
guarantee across all accents or shops.
