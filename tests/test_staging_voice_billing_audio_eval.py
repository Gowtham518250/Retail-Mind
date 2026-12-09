import pytest

from tools.run_staging_voice_billing_eval import (
    _load_manifest,
    evaluate_response_payload,
)


def _payload(**item_overrides):
    item = {
        "product_name_en": "Nandini GoodLife Milk",
        "quantity": 2,
        "unit_price": 40,
        "quantity_grounded": True,
        "unit_grounded": True,
        "price_grounded": True,
        "product_identity_status": "verified_catalog",
        "display_name": "నందిని గుడ్ లైఫ్ పాలు",
    }
    item.update(item_overrides)
    return {"success": True, "items": [item], "detected_language": "te-IN"}


def _case(**overrides):
    case = {
        "expected_items": [{
            "product_name_en": "Nandini GoodLife Milk",
            "quantity": 2,
            "unit_price": 40,
            "product_identity_status": "verified_catalog",
            "display_name_contains": "పాలు",
        }],
        "expected_detected_language": "te",
    }
    case.update(overrides)
    return case


def test_staging_audio_evaluator_accepts_correct_labelled_result():
    assert evaluate_response_payload(_payload(), _case()) == []


@pytest.mark.parametrize(
    "overrides, expected_reason",
    [
        ({"quantity": 1}, "quantity_mismatch"),
        ({"unit_price": 35}, "unit_price_mismatch"),
        ({"quantity_grounded": False}, "quantity_not_grounded"),
        ({"unit_grounded": False}, "unit_not_grounded"),
        ({"price_grounded": False}, "price_not_grounded"),
        ({"product_identity_status": "needs_confirmation"}, "product_identity_status_mismatch"),
    ],
)
def test_staging_audio_evaluator_flags_independent_identity_and_numeric_failures(
    overrides, expected_reason
):
    assert expected_reason in evaluate_response_payload(_payload(**overrides), _case())


def test_staging_audio_evaluator_rejects_unexpected_extra_product():
    payload = _payload()
    payload["items"].append({
        "product_name_en": "Tomato",
        "quantity": 1,
        "unit_price": 20,
        "quantity_grounded": True,
        "unit_grounded": True,
        "price_grounded": True,
    })
    failures = evaluate_response_payload(payload, _case())
    assert "item_count_mismatch" in failures
    assert "unexpected_items_returned" in failures


def test_manifest_requires_non_empty_real_audio_fixture_dataset(tmp_path, monkeypatch):
    from tools import run_staging_voice_billing_eval as evaluator

    monkeypatch.setattr(evaluator, "ROOT", tmp_path)
    manifest = tmp_path / "manifest.json"
    manifest.write_text('{"cases": []}', encoding="utf-8")
    with pytest.raises(ValueError, match="non-empty"):
        _load_manifest(manifest)
