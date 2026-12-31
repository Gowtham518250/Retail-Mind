import asyncio
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from inventory import (
    _voice_billing_catalog_candidates,
    _voice_billing_normalize_spoken_scales,
    _voice_billing_normalize,
    _voice_billing_is_exact_family_alias,
    _voice_billing_product_has_evidence,
    _voice_billing_should_translate,
    _voice_billing_rank_prompt_names,
    _voice_billing_expand_shop_aliases,
    _voice_billing_validate_alias_text,
    _voice_billing_alias_conflicts_with_catalog,
    _voice_billing_product_identity_status,
    _voice_billing_cache_prompt_names,
    _voice_billing_estimated_sarvam_cost,
    _voice_billing_validate_audio_duration_ms,
    router,
    VoiceBillingAliasCorrectionRequest,
    record_voice_billing_alias,
)


def _product(product_id: int, name: str, sku: str = ""):
    return SimpleNamespace(id=product_id, product_name=name, sku=sku)


def test_voice_billing_prompt_vocabulary_prioritizes_confirmed_aliases_before_catalog():
    names = _voice_billing_rank_prompt_names(
        ["Bubt", "Boost"],
        ["Soap", "Sugar", "Tea", "Toothpaste"],
        limit=5,
    )
    assert names == [
        "Bubt",
        "Boost",
        "Soap",
        "Sugar",
        "Tea",
    ]





def test_voice_billing_shop_aliases_expand_exact_words_without_pack_size():
    expanded, applied = _voice_billing_expand_shop_aliases(
        "2 kg Bubt, 50",
        [{"alias_text": "bubt", "product_name": "Boost 500g"}],
    )
    assert expanded == "2 kg boost 50"
    assert applied == ["bubt"]
    assert "500g" not in expanded


def test_voice_billing_shop_aliases_do_not_replace_substrings():
    expanded, applied = _voice_billing_expand_shop_aliases(
        "bubtish 2 kg bubt",
        [{"alias_text": "bubt", "product_name": "Boost 1kg"}],
    )
    assert expanded == "bubtish 2 kg boost"
    assert applied == ["bubt"]


def test_voice_billing_alias_rejects_quantity_and_pack_size_tokens():
    assert _voice_billing_validate_alias_text("Bubt") == "bubt"
    for unsafe in ("Boost 500g", "two kg", "₹50", "500 gm boost"):
        with pytest.raises(HTTPException):
            _voice_billing_validate_alias_text(unsafe)


def test_voice_billing_alias_must_be_distinct_from_other_catalog_names():
    selected = _product(1, "Sunflower Oil 1L")
    other = _product(2, "Mustard Oil 1L")
    different = _product(3, "Bubt Special Drink 500g")

    assert _voice_billing_alias_conflicts_with_catalog(
        "oil", selected.id, [selected, other, different]
    )
    assert not _voice_billing_alias_conflicts_with_catalog(
        "bubt", different.id, [selected, other, different]
    )


def test_voice_billing_alias_expansion_does_not_choose_between_pack_sizes():
    from voice_billing_core import resolve_catalog_product

    products = [
        _product(101, "Boost 500g", "BOOST-500"),
        _product(102, "Boost 1kg", "BOOST-1000"),
    ]
    expanded, applied = _voice_billing_expand_shop_aliases(
        "2 kg bubt 50",
        [{"alias_text": "bubt", "product_name": "Boost 500g"}],
    )
    result = resolve_catalog_product(
        ["Boost 500g"],
        expanded,
        products,
        normalize=_voice_billing_normalize,
        expand_tokens=lambda value: set(_voice_billing_normalize(value).split()),
    )
    assert applied == ["bubt"]
    assert result.status == "ambiguous"
    assert result.product is None


class _AliasReplayQuery:
    def __init__(self, model, rows):
        self.model = model
        self.rows = rows

    def filter(self, *conditions):
        return self

    def first(self):
        return self.rows.get(self.model.__name__)

    def all(self):
        value = self.rows.get(self.model.__name__)
        return value if isinstance(value, list) else []


class _AliasReplayDb:
    def __init__(self, rows):
        self.rows = rows

    def query(self, model):
        return _AliasReplayQuery(model, self.rows)


def test_replayed_invoice_line_does_not_increment_alias_confirmation_count():
    from models import Invoice, InvoiceLineItem, Product, ProductVoiceAlias, ProductVoiceAliasConfirmationEvent

    product = SimpleNamespace(id=5, product_name="Boost 500g", is_active=True)
    alias = SimpleNamespace(id=9, confirmation_count=2, is_active=False)
    rows = {
        Invoice.__name__: SimpleNamespace(id=10, user_id=7),
        InvoiceLineItem.__name__: SimpleNamespace(id=22, invoice_id=10, product_id=5),
        Product.__name__: [product],
        ProductVoiceAliasConfirmationEvent.__name__: SimpleNamespace(
            alias_id=9,
            product_id=5,
            normalized_alias="bubt",
            language_code="en",
        ),
        ProductVoiceAlias.__name__: alias,
    }
    request = VoiceBillingAliasCorrectionRequest(
        alias_text="bubt",
        product_name="Boost 500g",
        language_code="en",
        invoice_id=10,
        invoice_line_item_id=22,
    )
    result = asyncio.run(
        record_voice_billing_alias(request, user_id=7, db=_AliasReplayDb(rows))
    )
    assert result["duplicate"] is True
    assert result["confirmation_count"] == 2
    assert alias.confirmation_count == 2


def test_alias_confirmation_without_a_saved_invoice_line_does_not_count():
    request = VoiceBillingAliasCorrectionRequest(
        alias_text="bubt",
        product_name="Boost 500g",
        language_code="en",
    )
    result = asyncio.run(
        record_voice_billing_alias(request, user_id=7, db=object())
    )
    assert result["recorded"] is False
    assert result["confirmation_count"] == 0
    assert "invoice_line_item_id" in result["reason"]


def test_voice_billing_parse_endpoints_are_registered():
    paths = {
        (getattr(route, "path", ""), frozenset(getattr(route, "methods", set())))
        for route in router.routes
    }
    assert ("/api/inventory/voice-billing/parse", frozenset({"POST"})) in paths
    assert ("/api/inventory/voice-billing/parse-audio", frozenset({"POST"})) in paths
    assert ("/api/inventory/voice-billing/aliases", frozenset({"POST"})) in paths
    assert ("/api/inventory/voice-billing/aliases", frozenset({"POST"})) in paths


def test_voice_billing_normalization_preserves_indian_script_numbers_and_rupee_symbol():
    assert _voice_billing_normalize("రెండు kg rice 50") == "రెండు kg rice 50"
    assert _voice_billing_normalize("  RICE,   50 ") == "rice 50"
    assert _voice_billing_normalize("₹50 rice") == "₹50 rice"


def test_spoken_scale_phrases_normalize_roman_telugu_and_telugu_script():
    assert _voice_billing_normalize_spoken_scales("3 vandalu biyyam") == "300 biyyam"
    assert _voice_billing_normalize_spoken_scales("moodu vandalu biyyam") == "300 biyyam"
    assert _voice_billing_normalize_spoken_scales("మూడు వందలు బియ్యం") == "300 బియ్యం"


def test_spoken_scale_phrases_can_include_a_remainder():
    assert _voice_billing_normalize_spoken_scales("3 vandalu yabhai rupees") == "350 rupees"


def test_spoken_scale_phrases_do_not_treat_homophones_as_numbers():
    assert _voice_billing_normalize_spoken_scales("tree vandalu soap") == "tree vandalu soap"


def test_catalog_shortlisting_matches_transliterated_product_alias():
    products = [
        _product(index, f"Unrelated product {index}", f"SKU-{index}")
        for index in range(1, 110)
    ]
    expected = _product(999, "Sona Masoori Rice", "RICE-01")
    products.append(expected)

    candidates = _voice_billing_catalog_candidates(
        "రెండు kilo biyyam 50",
        products,
        limit=80,
    )

    assert len(candidates) <= 80
    assert any(product.id == expected.id for product in candidates)
    assert candidates[0].id == expected.id


def test_native_script_telugu_rice_shortlists_catalog_product():
    products = [
        _product(index, f"Unrelated household item {index}", f"SKU-{index}")
        for index in range(1, 110)
    ]
    expected = _product(999, "Sona Masoori Rice", "RICE-01")
    products.append(expected)

    candidates = _voice_billing_catalog_candidates(
        "రెండు కిలోల బియ్యం 50",
        products,
        limit=80,
    )

    assert candidates
    assert candidates[0].id == expected.id


def test_native_script_hindi_sugar_shortlists_catalog_product():
    products = [
        _product(index, f"Unrelated household item {index}", f"SKU-{index}")
        for index in range(1, 110)
    ]
    expected = _product(999, "White Sugar", "SUGAR-01")
    products.append(expected)

    candidates = _voice_billing_catalog_candidates(
        "दो किलो चीनी 60",
        products,
        limit=80,
    )

    assert candidates
    assert candidates[0].id == expected.id


def test_native_script_chicken_biryani_shortlists_english_catalog_item():
    products = [
        _product(index, f"Unrelated household item {index}", f"SKU-{index}")
        for index in range(1, 110)
    ]
    expected = _product(999, "Chicken Biryani", "FOOD-01")
    products.append(expected)

    candidates = _voice_billing_catalog_candidates(
        "చికెన్ బిర్యానీ 60 రూపాయలు",
        products,
        limit=80,
    )

    assert candidates
    assert candidates[0].id == expected.id


def test_small_catalog_is_filtered_by_spoken_product_evidence():
    products = [
        _product(1, "Rice", "RICE"),
        _product(2, "Milk", "MILK"),
    ]
    candidates = _voice_billing_catalog_candidates("two rice", products, limit=80)
    assert [product.id for product in candidates] == [1]


def test_large_catalog_does_not_return_random_candidates_for_unknown_product():
    products = [
        _product(index, f"Unrelated household item {index}", f"SKU-{index}")
        for index in range(1, 110)
    ]
    assert _voice_billing_catalog_candidates("dragonfruit 17", products, limit=80) == []


def _run_voice_billing_endpoint(
    monkeypatch,
    model_items,
    *,
    transcript="2 kg rice 50",
    language_code="en-IN",
    catalog_products=None,
    translated_text="2 kg Dragon Fruit 30",
    fast_path=False,
    needs_clarification=False,
    clarification_question="",
):
    import asyncio
    import json
    import inventory as inventory_module

    monkeypatch.setenv("GROQ_API_KEY", "unit-test-key")
    # These harness tests validate the safety net applied to LLM output, so the
    # deterministic fast path is off unless a test opts in with fast_path=True.
    monkeypatch.setenv("VOICE_BILLING_FAST_PATH", "1" if fast_path else "0")
    product = SimpleNamespace(
        id=42,
        product_name="Sona Masoori Rice",
        sku="RICE-01",
        category="Grains",
        unit_price=50,
        current_stock=20,
        user_id=7,
        is_active=True,
        unit="kg",
    )
    products = [product] if catalog_products is None else catalog_products
    # Older regression fixtures used a catalog ID as if it were part of the
    # model response. The new extractor is catalog-blind, so simulate its
    # required product-name output in the fixture before returning the mock AI
    # payload. Production code ignores model-supplied IDs.
    for model_item in model_items:
        if not isinstance(model_item, dict):
            continue
        if not any(str(model_item.get(key) or "").strip() for key in
                   ("product_name_en", "product_name_local", "product_name")):
            try:
                legacy_id = int(model_item.get("product_id") or 0)
            except (TypeError, ValueError):
                legacy_id = 0
            matched_fixture = next(
                (candidate for candidate in products if int(getattr(candidate, "id", 0) or 0) == legacy_id),
                None,
            )
            if matched_fixture is not None:
                model_item["product_name_en"] = str(matched_fixture.product_name or "")

    class FakeQuery:
        def __init__(self):
            self.filters = []

        def filter(self, *criteria):
            self.filters.extend(criteria)
            return self

        def order_by(self, *criteria):
            return self

        def all(self):
            api_capture["call_order"].append("catalog")
            return products

    class FakeDb:
        def __init__(self):
            self.query_obj = FakeQuery()

        def query(self, model):
            assert model is inventory_module.Product
            return self.query_obj

    api_capture = {"requests": [], "call_order": []}
    response_content = json.dumps({
        "items": model_items,
        "needs_clarification": needs_clarification,
        "clarification_question": clarification_question,
    })

    class FakeResponse:
        status_code = 200

        def __init__(self, content):
            self.content = content

        def raise_for_status(self):
            return None

        def json(self):
            return {"choices": [{"message": {"content": self.content}}]}

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            api_capture["timeout"] = kwargs.get("timeout")

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, *, headers, json):
            api_capture["url"] = url
            api_capture["headers"] = headers
            api_capture["requests"].append(json)
            user_prompt = str((json.get("messages") or [{}, {}])[1].get("content", ""))
            if "Original utterance:" in user_prompt:
                api_capture["call_order"].append("translation")
                return FakeResponse(json_module.dumps({"english_search_text": translated_text}))
            api_capture["request"] = json
            api_capture["call_order"].append("extraction")
            return FakeResponse(response_content)

    import json as json_module
    monkeypatch.setattr(inventory_module.httpx, "AsyncClient", FakeAsyncClient)
    db = FakeDb()
    result = asyncio.run(inventory_module.parse_voice_billing(
        inventory_module.VoiceBillingParseRequest(
            transcript=transcript,
            language_code=language_code,
        ),
        user_id=7,
        db=db,
    ))
    return result, api_capture, db, products

def test_ai_extracts_names_before_server_side_catalog_resolution(monkeypatch):
    result, api_capture, db, products = _run_voice_billing_endpoint(
        monkeypatch,
        [{
            "product_id": 42,
            "product_name_en": "Sona Masoori Rice",
            "product_name_local": "rice",
            "quantity": 2,
            "spoken_unit": "kg",
            "spoken_price_amount": 75,
            "spoken_price_kind": "unit",
            "confidence": 0.98,
        }],
        transcript="2 kg rice 75",
        translated_text="2 kg rice 75",
    )

    assert result["success"] is True
    assert len(result["items"]) == 1
    assert result["items"][0]["product_id"] == 42
    assert result["items"][0]["product_name"] == "Sona Masoori Rice"
    assert result["items"][0]["quantity"] == 2.0
    assert result["items"][0]["unit_price"] == 75.0
    assert result["items"][0]["price_source"] == "spoken_unit"
    extraction_prompt = api_capture["request"]["messages"][1]["content"]
    assert '"product_id"' not in extraction_prompt
    assert "Sona Masoori Rice" not in extraction_prompt
    assert api_capture["request"]["response_format"] == {"type": "json_object"}
    assert api_capture["headers"]["Authorization"] == "Bearer unit-test-key"
    # The endpoint's SQLAlchemy query must scope inventory to the authenticated account.
    assert db.query_obj.filters
    assert any("user_id" in str(clause) for clause in db.query_obj.filters)



def test_non_catalog_product_is_not_stock_linked_from_model_product_id(monkeypatch):
    result, _, _, _ = _run_voice_billing_endpoint(
        monkeypatch,
        [{
            "product_id": 42,
            "product_name_en": "Black Rice",
            "product_name_local": "black rice",
            "quantity": 2,
            "spoken_unit": "pcs",
            "spoken_price_amount": 75,
            "spoken_price_kind": "unit",
            "confidence": 0.99,
        }],
        transcript="2 pcs black rice 75",
        catalog_products=None,
    )
    assert result["success"] is True
    assert len(result["items"]) == 1
    item = result["items"][0]
    assert item["product_name"] == "Black Rice"
    assert item["product_id"] is None
    assert item["catalog_matched"] is False
    assert item["quantity"] == 2.0
    assert item["unit_price"] == 75.0
    assert item["price_grounded"] is True

def test_catalog_current_price_is_used_when_cashier_speaks_no_price(monkeypatch):
    rice = SimpleNamespace(
        id=42,
        product_name="Sona Masoori Rice",
        sku="RICE-01",
        category="Grains",
        unit_price=62,
        current_stock=20,
        user_id=7,
        is_active=True,
        unit="kg",
    )
    result, _, _, _ = _run_voice_billing_endpoint(
        monkeypatch,
        [{
            "product_id": 42,
            "product_name_en": "Sona Masoori Rice",
            "quantity": 2,
            "spoken_unit": "kg",
            "spoken_price_kind": "none",
            "confidence": 0.98,
        }],
        transcript="2 kg sona masoori rice",
        catalog_products=[rice],
    )

    item = result["items"][0]
    assert item["product_id"] == 42
    assert item["quantity"] == 2.0
    assert item["unit_price"] == 62.0
    assert item["price_source"] == "catalog"


def test_weighted_quantity_bare_amount_is_line_total(monkeypatch):
    chicken = SimpleNamespace(
        id=42,
        product_name="Chicken",
        sku="CHICKEN-01",
        category="Meat",
        unit_price=100,
        current_stock=20,
        user_id=7,
        is_active=True,
        unit="kg",
    )
    result, _, _, _ = _run_voice_billing_endpoint(
        monkeypatch,
        [{
            "product_id": 42,
            "product_name_en": "Chicken",
            "quantity": 2,
            "spoken_unit": "kg",
            "spoken_price_amount": 200,
            # Simulate the extraction model incorrectly calling the bare amount a unit price.
            "spoken_price_kind": "unit",
            "confidence": 0.98,
        }],
        transcript="2 kg chicken 200",
        catalog_products=[chicken],
    )

    item = result["items"][0]
    assert item["quantity"] == 2.0
    assert item["unit_price"] == 100.0
    assert item["price_source"] == "spoken_line_total"


def test_weighted_quantity_recovers_unit_omitted_by_extractor(monkeypatch):
    chicken = SimpleNamespace(
        id=42,
        product_name="Chicken",
        sku="CHICKEN-01",
        category="Meat",
        unit_price=100,
        current_stock=20,
        user_id=7,
        is_active=True,
        unit="kg",
    )
    result, _, _, _ = _run_voice_billing_endpoint(
        monkeypatch,
        [{
            "product_id": 42,
            "product_name_en": "Chicken",
            "quantity": 2,
            "spoken_price_amount": 200,
            "spoken_price_kind": "unit",
            "confidence": 0.98,
        }],
        transcript="2 kg chicken 200",
        catalog_products=[chicken],
    )

    item = result["items"][0]
    assert item["quantity"] == 2.0
    assert item["unit_price"] == 100.0
    assert item["price_source"] == "spoken_line_total"


def test_explicit_per_kg_price_remains_unit_price(monkeypatch):
    chicken = SimpleNamespace(
        id=42,
        product_name="Chicken",
        sku="CHICKEN-01",
        category="Meat",
        unit_price=100,
        current_stock=20,
        user_id=7,
        is_active=True,
        unit="kg",
    )
    result, _, _, _ = _run_voice_billing_endpoint(
        monkeypatch,
        [{
            "product_id": 42,
            "product_name_en": "Chicken",
            "quantity": 2,
            "spoken_unit": "kg",
            "spoken_price_amount": 100,
            "spoken_price_kind": "line_total",
            "confidence": 0.98,
        }],
        transcript="2 kg chicken 100 per kg",
        catalog_products=[chicken],
    )

    item = result["items"][0]
    assert item["quantity"] == 2.0
    assert item["unit_price"] == 100.0
    assert item["price_source"] == "spoken_unit"


def test_groq_cannot_inject_product_id_not_in_shop_catalog(monkeypatch):
    result, _, _, _ = _run_voice_billing_endpoint(
        monkeypatch,
        [{
            "product_id": 999999,
            "quantity": 2,
            "spoken_price_amount": 50,
            "spoken_price_kind": "unit",
            "confidence": 0.99,
        }],
    )

    assert result["items"] == []
    assert result["success"] is False
    assert result["needs_clarification"] is True
    assert "unrecognized product name" in result["clarification_question"].lower()
    assert "product id" not in result["clarification_question"].lower()


def test_unknown_product_is_added_as_custom_sale_line_without_stock_id(monkeypatch):
    result, _, _, products = _run_voice_billing_endpoint(
        monkeypatch,
        [{
            "product_id": None,
            "product_name_en": "Dragon Fruit",
            "quantity": 2,
            "spoken_price_amount": 30,
            "spoken_price_kind": "unit",
            "confidence": 0.98,
        }],
        transcript="2 kg dragon fruit 30",
    )

    assert result["success"] is True
    assert len(result["items"]) == 1
    item = result["items"][0]
    assert item["product_id"] is None
    assert item["catalog_matched"] is False
    assert item["product_name"] == "Dragon Fruit"
    assert item["quantity"] == 2.0
    # For a weight-based line, an unqualified trailing amount is the
    # complete line total; 30 / 2 kg = 15 per kg.
    assert item["unit_price"] == 15.0
    assert item["price_source"] == "spoken_line_total"
    assert item["stock_warning"] is False
    # Parsing only prefills a draft; it never deducts inventory.
    assert products[0].current_stock == 20


def test_unknown_product_with_no_price_still_returns_editable_draft_line(monkeypatch):
    result, _, _, _ = _run_voice_billing_endpoint(
        monkeypatch,
        [{
            "product_id": None,
            "product_name_en": "Dragon Fruit",
            "quantity": 1,
            "spoken_price_kind": "none",
            "confidence": 0.98,
        }],
        transcript="dragon fruit",
    )

    assert result["success"] is True
    assert len(result["items"]) == 1
    assert result["items"][0]["product_id"] is None
    assert result["items"][0]["price_missing"] is True
    assert result["items"][0]["unit_price"] == 0.0
    assert result["needs_clarification"] is True
    assert "price missing" in result["clarification_question"].lower()


def test_empty_inventory_can_still_parse_custom_sale_item(monkeypatch):
    result, _, _, _ = _run_voice_billing_endpoint(
        monkeypatch,
        [{
            "product_id": None,
            "product_name_en": "Chicken Biryani",
            "quantity": 2,
            "spoken_price_amount": 80,
            "spoken_price_kind": "unit",
            "confidence": 0.96,
        }],
        transcript="2 chicken biryani 80",
        catalog_products=[],
    )

    assert result["success"] is True
    assert result["catalog_candidates"] == 0
    assert result["items"][0]["product_id"] is None
    assert result["items"][0]["product_name"] == "Chicken Biryani"
    assert result["items"][0]["product_identity_status"] == "custom_untracked"
    assert result["items"][0]["identity_requires_confirmation"] is False
    assert result["items"][0]["unit_price"] == 80.0


def test_non_english_speech_is_translated_before_catalog_and_extraction(monkeypatch):
    import inventory as inventory_module

    def forbidden_shop_alias_lookup(*args, **kwargs):
        raise AssertionError("shop aliases must not rewrite the transcript before AI extraction")

    monkeypatch.setattr(inventory_module, "_voice_billing_active_alias_rows", forbidden_shop_alias_lookup)
    result, capture, _, _ = _run_voice_billing_endpoint(
        monkeypatch,
        [{
            "product_id": None,
            "product_name_en": "Dragon Fruit",
            "product_name_local": "డ్రాగన్ ఫ్రూట్",
            "quantity": 2,
            "spoken_price_amount": 30,
            "spoken_price_kind": "unit",
            "confidence": 0.96,
        }],
        transcript="రెండు కిలోల డ్రాగన్ ఫ్రూట్ ముప్పై",
        language_code="te-IN",
        translated_text="2 kg Dragon Fruit 30",
    )

    assert capture["call_order"] == ["translation", "extraction", "catalog"]
    extraction_prompt = capture["request"]["messages"][1]["content"]
    assert "Sarvam direct audio-to-English translation (secondary evidence only; may mistranslate product names or numbers): not available" in extraction_prompt
    assert "English normalization used for extraction (never override the original source transcript): 2 kg Dragon Fruit 30" in extraction_prompt
    assert "Original ASR transcript (authoritative for names and all numeric values)" in extraction_prompt
    assert "Do not output product IDs, SKUs, catalog names, catalog prices" in extraction_prompt
    assert '"product_id"' not in extraction_prompt
    assert "Authenticated shop catalog candidates" not in extraction_prompt
    assert "రెండు కిలోల డ్రాగన్ ఫ్రూట్ ముప్పై" in extraction_prompt
    assert "2 kg Dragon Fruit 30" in extraction_prompt
    assert result["interpreted_text_en"] == "2 kg Dragon Fruit 30"
    assert result["voice_aliases_applied"] is False
    assert result["items"][0]["product_id"] is None
    assert result["items"][0]["product_name"] == "Dragon Fruit"


def test_spoken_modifier_must_match_before_catalog_stock_id_is_used():
    sona_masoori = _product(42, "Sona Masoori Rice", "RICE-01")
    soap = _product(43, "Soap", "SOAP-01")

    assert _voice_billing_product_has_evidence("2 kg rice 50", sona_masoori) is True
    assert _voice_billing_product_has_evidence("2 kg sona masoori rice 50", sona_masoori) is True
    assert _voice_billing_product_has_evidence("2 kg black rice 50", sona_masoori) is False
    assert _voice_billing_product_has_evidence("2 pieces soup 50", soap) is False


def test_voice_parser_requires_english_normalization_when_language_is_auto():
    assert _voice_billing_should_translate("rendu kilo biyyam 50", "auto") is True
    assert _voice_billing_should_translate("2 kg rice 50", "auto") is True
    assert _voice_billing_should_translate("2 kg rice 50", "en-IN") is False
    assert _voice_billing_should_translate("2 kg rice 50", "english") is False
    assert _voice_billing_should_translate("రెండు kg rice 50", "auto") is True



def test_audio_endpoint_ignores_short_client_duration_for_long_media(monkeypatch):
    import asyncio
    import io
    import wave
    import inventory as inventory_module
    from fastapi import UploadFile
    from starlette.datastructures import Headers

    wav_buffer = io.BytesIO()
    with wave.open(wav_buffer, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(8000)
        wav_file.writeframes(b"\x00\x00" * (31 * 8000))
    audio = UploadFile(
        filename="long.wav",
        file=io.BytesIO(wav_buffer.getvalue()),
        headers=Headers({"content-type": "audio/wav"}),
    )
    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            inventory_module.parse_voice_billing_audio(
                audio=audio,
                language_code="en",
                audio_duration_ms=1000,
                user_id=7,
                db=object(),
            )
        )
    assert exc.value.status_code == 422
    assert "30 seconds" in exc.value.detail


def test_audio_endpoint_retries_sarvam_once_on_transient_provider_busy(monkeypatch):
    import asyncio
    import io
    import inventory as inventory_module
    from fastapi import UploadFile
    from starlette.datastructures import Headers
    from sarvam_speech import SarvamSpeechError

    monkeypatch.setenv("SARVAM_API_KEY", "unit-test-key")
    calls = {"codemix": 0, "transcribe": 0, "parse": 0}

    def fake_transcribe(**kwargs):
        mode = kwargs.get("mode", "transcribe")
        calls[mode] += 1
        if mode == "codemix" and calls[mode] == 1:
            raise SarvamSpeechError(429)
        return {
            "transcript": "2 kg rice 50",
            "language_code": "en-IN",
            "request_id": f"retry-ok-{mode}-{calls[mode]}",
            "model": "saaras:v4",
            "provider": "Sarvam AI",
            "mode": mode,
        }

    def fake_assess(payload, **kwargs):
        return SimpleNamespace(
            accepted=True, reason="ok_unscored", text=payload["text"],
            kept_segments=0, dropped_segments=0, public=lambda: {"accepted": True},
        )

    async def fake_parse(request, *, user_id, db):
        calls["parse"] += 1
        return {"success": True, "items": [], "needs_clarification": False}

    monkeypatch.setattr(inventory_module, "transcribe_with_sarvam", fake_transcribe)
    monkeypatch.setattr(inventory_module, "_assess_transcription", fake_assess)
    monkeypatch.setattr(inventory_module, "parse_voice_billing", fake_parse)

    import wave
    wav_buffer = io.BytesIO()
    with wave.open(wav_buffer, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(8000)
        wav_file.writeframes(b"\x00\x00" * 8000)
    audio = UploadFile(
        filename="voice-billing.wav",
        file=io.BytesIO(wav_buffer.getvalue()),
        headers=Headers({"content-type": "audio/wav"}),
    )
    result = asyncio.run(
        inventory_module.parse_voice_billing_audio(
            audio=audio, language_code="auto", audio_duration_ms=None,
            user_id=7, db=object(),
        )
    )

    assert result["success"] is True
    assert calls == {"codemix": 2, "transcribe": 1, "parse": 1}
    assert result["usage_metrics"]["sarvam_api_call_count"] == 3
    assert result["usage_metrics"]["sarvam_modes_attempted"] == [
        "codemix", "codemix", "transcribe"
    ]


def test_audio_endpoint_uses_sarvam_then_passes_transcript_to_parser(monkeypatch):
    import asyncio
    import io
    import inventory as inventory_module
    from fastapi import UploadFile
    from starlette.datastructures import Headers
    from types import SimpleNamespace

    monkeypatch.setenv("SARVAM_API_KEY", "unit-test-key")
    captured = {}

    def fake_transcribe(**kwargs):
        mode = kwargs.get("mode", "transcribe")
        captured.setdefault("sarvam_modes", []).append(mode)
        captured[f"{mode}_args"] = kwargs
        return {
            "transcript": (
                "2 kg rice 50"
                if mode == "translate"
                else "రెండు కిలోల బియ్యం 50"
            ),
            "language_code": "te-IN",
            "request_id": f"test-request-{mode}",
            "model": "saaras:v4",
            "provider": "Sarvam AI",
            "mode": mode,
        }

    def fake_assess(payload, **kwargs):
        captured["assessed_text"] = payload["text"]
        captured["assess_kwargs"] = kwargs
        return SimpleNamespace(
            accepted=True, reason="ok_unscored", text=payload["text"],
            kept_segments=0, dropped_segments=0, public=lambda: {"accepted": True},
        )

    async def fake_parse(request, *, user_id, db):
        captured["transcript"] = request.transcript
        captured["language_code"] = request.language_code
        captured["english_translation"] = request.english_translation
        captured["user_id"] = user_id
        return {"success": True, "items": [], "needs_clarification": False}

    monkeypatch.setattr(inventory_module, "transcribe_with_sarvam", fake_transcribe)
    monkeypatch.setattr(inventory_module, "_assess_transcription", fake_assess)
    monkeypatch.setattr(inventory_module, "parse_voice_billing", fake_parse)

    import wave
    wav_buffer = io.BytesIO()
    with wave.open(wav_buffer, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(8000)
        wav_file.writeframes(b"\x00\x00" * 8000)
    audio = UploadFile(
        filename="voice-billing.wav",
        file=io.BytesIO(wav_buffer.getvalue()),
        headers=Headers({"content-type": "audio/wav"}),
    )
    result = asyncio.run(
        inventory_module.parse_voice_billing_audio(
            audio=audio,
            language_code="auto",
            audio_duration_ms=None,
            user_id=7,
            db=object(),
        )
    )

    assert captured["codemix_args"]["api_key"] == "unit-test-key"
    assert captured["codemix_args"]["keyterms"] == []
    assert captured["sarvam_modes"] == ["codemix", "transcribe"]
    assert "translate_args" not in captured
    assert captured["assess_kwargs"].get("catalog_names") == []
    assert captured["codemix_args"]["language_code"] == "auto"
    assert captured["assessed_text"] == "రెండు కిలోల బియ్యం 50"
    assert captured["transcript"] == "రెండు కిలోల బియ్యం 50"
    assert captured["english_translation"] is None
    assert captured["language_code"] == "te"
    assert captured["user_id"] == 7
    assert result["transcription_provider"] == "Sarvam AI"
    assert result["transcription_model"] == "saaras:v4"
    assert result["verification_model"] == "saaras:v4"
    assert result["accuracy_verification"]["status"] == "matched"
    assert result["usage_metrics"]["sarvam_api_call_count"] == 2
    assert result["speech_translation_provider"] is None
    assert result["detected_language"] == "te"


def test_spoken_unit_repair_recognizes_telugu_number_words():
    import inventory as inventory_module

    assert inventory_module._vb_repair_spoken_unit(
        ["మూడు కేజీలు వంకాయలు"], inventory_module._VOICE_BILLING_NUMBER_WORDS
    ) == "కేజీలు"
    assert inventory_module._VOICE_BILLING_NUMBER_WORDS["ఒక"] == 1
    assert inventory_module._VOICE_BILLING_NUMBER_WORDS["ఒక్క"] == 1


def test_telugu_pappu_weighted_item_preserves_spoken_unit_price_with_missing_confidence(monkeypatch):
    dal = SimpleNamespace(
        id=205, product_name="Dal", sku="DAL-01", category="Pulses",
        unit_price=100, current_stock=20, user_id=7, is_active=True, unit="kg",
    )
    result, _, _, _ = _run_voice_billing_endpoint(
        monkeypatch,
        [{
            "product_name_en": "Dal",
            "product_name_local": "పప్పు",
            # Model output may include the spoken unit in its quantity value.
            "quantity": "2 కేజీలు",
            "spoken_unit": "కేజీలు",
            # Some Groq model responses omit confidence and add currency
            # punctuation to the numeric price value.
            "spoken_price_amount": "₹50.",
            "spoken_price_kind": "unit",
        }],
        transcript="2 కేజీల పప్పు ₹50.",
        language_code="te-IN",
        catalog_products=[dal],
        translated_text="2 kg Dal ₹50",
    )

    assert result["success"] is True
    assert len(result["items"]) == 1
    item = result["items"][0]
    assert item["product_name"] == "Dal"
    assert item["product_name_local"] == "పప్పు"
    assert item["product_id"] == 205
    assert item["catalog_matched"] is True
    assert item["quantity"] == 2.0
    assert item["quantity_grounded"] is True
    assert item["spoken_unit"] == "kg"
    assert item["unit"] == "kg"
    # This cashier shorthand follows the existing POS contract: ₹50 is the
    # spoken selling rate for the weighted item. Preserve it exactly.
    assert item["unit_price"] == 50.0
    assert item["price_source"] == "spoken_unit"
    assert item["price_grounded"] is True
    assert item["confidence"] >= 0.72
    assert item["confidence_inferred"] is True
    assert item["price_role_inferred"] is False
    assert item["needs_confirmation"] is True


def test_missing_quantity_is_recovered_only_from_telugu_number_unit_phrase(monkeypatch):
    dal = SimpleNamespace(
        id=206, product_name="Dal", sku="DAL-02", category="Pulses",
        unit_price=100, current_stock=20, user_id=7, is_active=True, unit="kg",
    )
    result, _, _, _ = _run_voice_billing_endpoint(
        monkeypatch,
        [{
            "product_name_en": "Dal",
            "product_name_local": "పప్పు",
            # Groq omitted quantity, unit and confidence in this response.
            "spoken_price_amount": "₹50.",
            "spoken_price_kind": "unit",
        }],
        transcript="2 కేజీల పప్పు ₹50.",
        language_code="te-IN",
        catalog_products=[dal],
        translated_text="2 kg Dal ₹50",
    )

    assert result["success"] is True
    assert len(result["items"]) == 1
    item = result["items"][0]
    assert item["product_id"] == 206
    assert item["quantity"] == 2.0
    assert item["quantity_grounded"] is True
    assert item["spoken_unit"] == "kg"
    assert item["unit"] == "kg"
    assert item["unit_price"] == 50.0
    assert item["price_grounded"] is True
    assert item["quantity_inferred"] is True
    assert item["confidence_inferred"] is True
    assert item["needs_confirmation"] is True


def test_voice_model_numeric_fields_accept_telugu_digits_and_currency_symbols():
    import inventory as inventory_module

    assert inventory_module._voice_billing_parse_model_decimal("౨ కేజీలు") == Decimal("2")
    assert inventory_module._voice_billing_parse_model_decimal("₹५०.", currency=True) == Decimal("50")
    assert inventory_module._voice_billing_parse_model_decimal("యాభై రూపాయలు", currency=True) == Decimal("50")
    assert inventory_module._voice_billing_parse_model_decimal("fifty five rupees", currency=True) == Decimal("55")
    assert inventory_module._voice_billing_parse_model_decimal("one hundred twenty five", currency=True) == Decimal("125")
    assert inventory_module._voice_billing_parse_confidence("high") == 0.85
    assert inventory_module._voice_billing_parse_confidence(None) is None


def test_multiline_telugu_billing_keeps_each_quantity_unit_and_line_total(monkeypatch):
    tomatoes = SimpleNamespace(
        id=101, product_name="Tomatoes", sku="TOM-01", category="Vegetables",
        unit_price=20, current_stock=30, user_id=7, is_active=True, unit="kg",
    )
    brinjals = SimpleNamespace(
        id=102, product_name="Brinjals", sku="BRI-01", category="Vegetables",
        unit_price=20, current_stock=30, user_id=7, is_active=True, unit="kg",
    )
    result, _, _, _ = _run_voice_billing_endpoint(
        monkeypatch,
        [
            {
                "product_id": 101, "product_name_en": "Tomatoes",
                "product_name_local": "టమాటాలు", "quantity": 1,
                "spoken_price_amount": 20, "spoken_price_kind": "unit",
                "confidence": 0.99,
            },
            {
                "product_id": 102, "product_name_en": "Brinjals",
                "product_name_local": "వంకాయలు", "quantity": 3,
                "spoken_price_amount": 60, "spoken_price_kind": "unit",
                "confidence": 0.99,
            },
        ],
        transcript="ఒక కేజీ టమాటాలు ఇరవై రూపాయలు మూడు కేజీలు వంకాయలు అరవై రూపాయలు",
        language_code="te-IN",
        catalog_products=[tomatoes, brinjals],
        translated_text="1 kg Tomatoes 20 rupees 3 kg Brinjals 60 rupees",
    )

    assert len(result["items"]) == 2
    first, second = result["items"]
    assert first["quantity"] == 1.0
    assert first["spoken_unit"] == "kg"
    assert first["unit"] == "kg"
    assert first["unit_price"] == 20.0
    assert first["price_source"] == "spoken_line_total"
    assert second["quantity"] == 3.0
    assert second["spoken_unit"] == "kg"
    assert second["unit"] == "kg"
    assert second["unit_price"] == 20.0
    assert second["price_source"] == "spoken_line_total"
    assert first["quantity_grounded"] is True
    assert second["quantity_grounded"] is True


def test_telugu_catalog_product_local_name_falls_back_when_extractor_returns_english(monkeypatch):
    brinjals = SimpleNamespace(
        id=103, product_name="Brinjals", sku="BRI-02", category="Vegetables",
        unit_price=20, current_stock=30, user_id=7, is_active=True, unit="kg",
    )
    result, _, _, _ = _run_voice_billing_endpoint(
        monkeypatch,
        [{
            "product_id": 103, "product_name_en": "Brinjals",
            "product_name_local": "Brinjals", "quantity": 2,
            "spoken_unit": "kg", "spoken_price_amount": 40,
            "spoken_price_kind": "line_total", "confidence": 0.99,
        }],
        transcript="రెండు కేజీలు వంకాయలు నలభై రూపాయలు",
        language_code="te-IN",
        catalog_products=[brinjals],
        translated_text="2 kg Brinjals 40 rupees",
    )

    assert result["items"][0]["product_name"] == "Brinjals"
    assert result["items"][0]["product_name_local"] == "వంకాయలు"


def test_spoken_weight_unit_does_not_silently_become_catalog_pieces(monkeypatch):
    brinjals = SimpleNamespace(
        id=104, product_name="Brinjals", sku="BRI-PCS", category="Vegetables",
        unit_price=20, current_stock=30, user_id=7, is_active=True, unit="pcs",
    )
    result, _, _, _ = _run_voice_billing_endpoint(
        monkeypatch,
        [{
            "product_id": 104, "product_name_en": "Brinjals",
            "product_name_local": "వంకాయలు", "quantity": 2,
            "spoken_price_amount": 40, "spoken_price_kind": "line_total",
            "confidence": 0.99,
        }],
        transcript="రెండు కేజీలు వంకాయలు నలభై రూపాయలు",
        language_code="te-IN",
        catalog_products=[brinjals],
        translated_text="2 kg Brinjals 40 rupees",
    )

    item = result["items"][0]
    assert item["product_id"] is None
    assert item["catalog_matched"] is False
    assert item["unit"] == "kg"
    assert item["spoken_unit"] == "kg"
    print("WEIGHT_UNIT_MISMATCH_DEBUG", result)
    assert item["unit_mismatch"] is True, result
    assert item["needs_confirmation"] is True


@pytest.mark.parametrize(
    ("spoken_name", "catalog_names", "expected_name", "wrong_name"),
    [
        ("బెండకాయలు", ["Lady Finger", "Bottle Gourd"], "Lady Finger", "Bottle Gourd"),
        ("సొరకాయ", ["Bottle Gourd", "Lady Finger"], "Bottle Gourd", "Lady Finger"),
        ("వంకాయలు", ["Brinjal", "Bottle Gourd"], "Brinjal", "Bottle Gourd"),
        ("టమాటాలు", ["Tomatoes", "Brinjal"], "Tomatoes", "Brinjal"),
    ],
)
def test_telugu_vegetable_aliases_match_the_correct_catalog_product(
    spoken_name, catalog_names, expected_name, wrong_name
):
    products = [
        _product(index + 1, name, f"SKU-{index + 1}")
        for index, name in enumerate(catalog_names)
    ]

    candidates = _voice_billing_catalog_candidates(
        f"రెండు కిలోల {spoken_name} 200",
        products,
        limit=80,
    )

    assert candidates
    assert candidates[0].product_name == expected_name
    assert all(product.product_name != wrong_name for product in candidates)


def test_product_outside_ai_shortlist_resolves_against_full_active_catalog(monkeypatch):
    import inventory as inventory_module

    product = SimpleNamespace(
        id=9876,
        product_name="Nandini GoodLife Milk",
        sku="ND-GOODLIFE-1L",
        category="Dairy",
        unit="l",
        unit_price=75,
        current_stock=25,
        user_id=7,
        is_active=True,
    )
    # Simulate a long-tail product that did not enter the compact LLM prompt.
    monkeypatch.setattr(
        inventory_module,
        "_voice_billing_catalog_candidates",
        lambda transcript, products, limit=80: [],
    )

    result, capture, _, _ = _run_voice_billing_endpoint(
        monkeypatch,
        [{
            "product_id": None,
            "product_name_en": "Nandini GoodLife Milk",
            "product_name_local": "",
            "quantity": 2,
            "spoken_unit": "litre",
            "spoken_price_amount": 80,
            "spoken_price_kind": "unit",
            "confidence": 0.98,
        }],
        transcript="2 litre Nandini GoodLife Milk 80",
        language_code="en-IN",
        catalog_products=[product],
    )

    assert result["items"][0]["product_id"] == 9876
    assert result["items"][0]["catalog_candidate_id"] == 9876
    assert result["items"][0]["catalog_matched"] is True
    assert result["items"][0]["product_identity_status"] == "verified_catalog"
    assert result["items"][0]["identity_requires_confirmation"] is False
    assert result["items"][0]["product_name"] == "Nandini GoodLife Milk"
    assert result["items"][0]["quantity"] == 2.0
    assert result["items"][0]["unit_price"] == 80.0
    assert capture["request"]["messages"]


def test_telugu_bendakaya_is_okra_not_brinjal_when_llm_translation_is_wrong(monkeypatch):
    okra = SimpleNamespace(
        id=71, product_name="Okra", sku="OKRA-01", category="Vegetables",
        unit="kg", unit_price=30, current_stock=25, user_id=7, is_active=True,
    )
    brinjal = SimpleNamespace(
        id=72, product_name="Brinjal", sku="BRINJAL-01", category="Vegetables",
        unit="kg", unit_price=35, current_stock=25, user_id=7, is_active=True,
    )
    tomato = SimpleNamespace(
        id=73, product_name="Tomato", sku="TOMATO-01", category="Vegetables",
        unit="kg", unit_price=25, current_stock=25, user_id=7, is_active=True,
    )
    result, capture, _, _ = _run_voice_billing_endpoint(
        monkeypatch,
        [
            {
                "product_name_en": "Tomatoes",
                "product_name_local": "టమాటాలు",
                "quantity": 2,
                "spoken_unit": "kg",
                "spoken_price_amount": 40,
                "spoken_price_kind": "line_total",
                "confidence": 0.99,
            },
            {
                # The LLM mistranslates both fields. The source speech is authoritative.
                "product_name_en": "Brinjals",
                "product_name_local": "వంకాయలు",
                "quantity": 3,
                "spoken_unit": "kg",
                "spoken_price_amount": 60,
                "spoken_price_kind": "line_total",
                "confidence": 0.99,
            },
        ],
        transcript="2 kg టమాటాలు 40, 3 kg బెండకాయలు 60",
        language_code="te-IN",
        translated_text="2 kg tomatoes 40; 3 kg brinjals 60",
        catalog_products=[tomato, okra, brinjal],
    )

    tomato_line, okra_line = result["items"]
    assert tomato_line["product_name"] == "Tomato"  # canonical catalogue display name
    assert tomato_line["product_id"] == tomato.id
    assert okra_line["product_name"] == "Okra"
    assert okra_line["product_name_local"] == "బెండకాయలు"
    assert okra_line["display_name"] == "బెండకాయలు"
    assert okra_line["display_language"] == "te"
    assert okra_line["product_id"] == okra.id
    assert okra_line["catalog_matched"] is True
    assert okra_line["quantity"] == 3.0
    assert okra_line["unit_price"] == 20.0
    assert okra_line["needs_confirmation"] is False
    assert "బెండకాయలు" in capture["request"]["messages"][1]["content"]
    assert "Okra" in capture["request"]["messages"][1]["content"]


def test_voice_billing_source_glossary_keeps_vegetable_families_distinct():
    from inventory import _voice_billing_spoken_product_glossary

    okra = _voice_billing_spoken_product_glossary("3 kg బెండకాయలు 60")
    brinjal = _voice_billing_spoken_product_glossary("2 kg వంకాయలు 40")
    tamarind = _voice_billing_spoken_product_glossary("చింతపండు 30")

    assert [(row["canonical_key"], row["canonical_product_name"]) for row in okra] == [
        ("okra", "Okra")
    ]
    assert [(row["canonical_key"], row["canonical_product_name"]) for row in brinjal] == [
        ("brinjal", "Brinjal")
    ]
    assert tamarind[0]["canonical_key"] == "tamarind"
    assert tamarind[0]["canonical_product_name"] == "Tamarind"


def test_source_alias_inference_preserves_spoken_modifiers():
    from inventory import _voice_billing_source_alias_for_item

    almond = _voice_billing_source_alias_for_item(
        "బాదం పాలు",
        ("2 litres బాదం పాలు 120",),
        allow_inferred=True,
    )
    sona_masoori = _voice_billing_source_alias_for_item(
        "సోనా మసూరి బియ్యం",
        ("2 kg సోనా మసూరి బియ్యం 120",),
        allow_inferred=True,
    )
    ungrounded_modifier = _voice_billing_source_alias_for_item(
        "సోనా మసూరి బియ్యం",
        ("2 kg బియ్యం 120",),
        allow_inferred=True,
    )

    from inventory import _voice_billing_product_family_for_name

    assert almond == ("milk", "బాదం పాలు")
    assert sona_masoori == ("rice", "సోనా మసూరి బియ్యం")
    assert _voice_billing_product_family_for_name("Almond Milk") == "milk"
    assert _voice_billing_product_family_for_name("Sona Masoori Rice") == "rice"
    # Keep the complete extracted phrase visible, but the caller must mark
    # it unverified and must not authorize a stock link from the base alias.
    assert ungrounded_modifier == ("rice", "సోనా మసూరి బియ్యం")



def test_family_localization_requires_exact_full_product_alias():
    # A family word inside a compound product must never collapse its display
    # name to the generic family translation (e.g. Milk Soda -> పాలు).
    assert _voice_billing_is_exact_family_alias("పాలు", "milk")
    assert _voice_billing_is_exact_family_alias("paalu", "milk")
    assert not _voice_billing_is_exact_family_alias("Milk Soda", "milk")
    assert not _voice_billing_is_exact_family_alias("బాదం పాలు", "milk")
    assert not _voice_billing_is_exact_family_alias("Milk Powder", "milk")


def test_family_localization_does_not_treat_compound_names_as_base_products():
    assert _voice_billing_is_exact_family_alias("బియ్యం", "rice")
    assert not _voice_billing_is_exact_family_alias("సోనా మసూరి బియ్యం", "rice")


def test_compound_product_does_not_link_to_generic_catalog_family(monkeypatch):
    generic_milk = SimpleNamespace(
        id=77,
        product_name="Milk",
        sku="MILK-01",
        category="Dairy",
        unit_price=30,
        current_stock=20,
        user_id=7,
        is_active=True,
        unit="bottle",
    )
    result, _, _, _ = _run_voice_billing_endpoint(
        monkeypatch,
        [{
            "product_name_en": "Milk",
            "product_name_local": "milk soda",
            "quantity": 2,
            "spoken_unit": "bottle",
            "spoken_price_amount": 40,
            "spoken_price_kind": "unit",
            "confidence": 0.98,
        }],
        transcript="2 bottles milk soda 40",
        language_code="en-IN",
        catalog_products=[generic_milk],
        translated_text="2 bottles milk soda 40",
    )

    assert result["success"] is True
    item = result["items"][0]
    assert item["product_name"].casefold() == "milk soda"
    assert item["product_id"] is None
    assert item["catalog_matched"] is False


def test_compound_local_name_does_not_link_to_base_family_catalog_item(monkeypatch):
    generic_milk = SimpleNamespace(
        id=78,
        product_name="Milk",
        sku="MILK-01",
        category="Dairy",
        unit_price=60,
        current_stock=20,
        user_id=7,
        is_active=True,
        unit="litre",
    )
    result, _, _, _ = _run_voice_billing_endpoint(
        monkeypatch,
        [{
            "product_name_en": "Milk",
            "product_name_local": "బాదం పాలు",
            "quantity": 2,
            "spoken_unit": "litre",
            "spoken_price_amount": 120,
            "spoken_price_kind": "unit",
            "confidence": 0.98,
        }],
        transcript="2 litres బాదం పాలు 120",
        language_code="te-IN",
        catalog_products=[generic_milk],
        translated_text="2 litres almond milk 120",
    )

    assert result["success"] is True
    item = result["items"][0]
    assert item["product_id"] is None
    assert item["catalog_matched"] is False
    assert item["display_name"] == "బాదం పాలు"
    assert item["name_needs_confirmation"] is True
    assert item["product_identity_status"] == "needs_confirmation"
    assert item["identity_requires_confirmation"] is True
    assert item["needs_confirmation"] is True


def test_unlisted_product_keeps_its_complete_source_name_without_family_glossary(monkeypatch):
    # This deliberately uses a product absent from the curated alias map.
    generic_fruit = SimpleNamespace(
        id=91,
        product_name="Fruit",
        sku="FRUIT-01",
        category="Produce",
        unit_price=25,
        current_stock=10,
        user_id=7,
        is_active=True,
        unit="kg",
    )
    result, _, _, _ = _run_voice_billing_endpoint(
        monkeypatch,
        [{
            "product_name_en": "Nungu Fruit",
            "product_name_local": "నుంగు పండు",
            "quantity": 2,
            "spoken_unit": "kg",
            "spoken_price_amount": 80,
            "spoken_price_kind": "unit",
            "confidence": 0.98,
        }],
        transcript="2 kg నుంగు పండు 80",
        language_code="te-IN",
        catalog_products=[generic_fruit],
        translated_text="2 kg ice apple 80",
    )

    assert result["success"] is True
    item = result["items"][0]
    assert item["product_name"] == "Nungu Fruit"
    assert item["product_name_local"] == "నుంగు పండు"
    assert item["display_name"] == "నుంగు పండు"
    assert item["product_id"] is None
    assert item["catalog_matched"] is False
    assert item["name_needs_confirmation"] is True
    assert item["needs_confirmation"] is True


def test_all_grounded_modifiers_survive_family_alias_resolution():
    from inventory import _voice_billing_source_alias_for_item

    phrase = "సేంద్రీయ కొబ్బరి నూనె"
    resolved = _voice_billing_source_alias_for_item(
        phrase,
        (f"1 litre {phrase} 180",),
        allow_inferred=True,
    )
    assert resolved == ("oil", phrase)


def test_compound_family_translation_cannot_authorize_stock_from_shared_word(monkeypatch):
    base_water = SimpleNamespace(
        id=92,
        product_name="Water",
        sku="WATER-01",
        category="Beverages",
        unit_price=20,
        current_stock=10,
        user_id=7,
        is_active=True,
        unit="bottle",
    )
    result, _, _, _ = _run_voice_billing_endpoint(
        monkeypatch,
        [{
            "product_name_en": "Water",
            "product_name_local": "కొబ్బరి నీళ్లు",
            "quantity": 2,
            "spoken_unit": "bottle",
            "spoken_price_amount": 40,
            "spoken_price_kind": "unit",
            "confidence": 0.98,
        }],
        transcript="2 bottles కొబ్బరి నీళ్లు 40",
        language_code="te-IN",
        catalog_products=[base_water],
        translated_text="2 bottles coconut water 40",
    )

    assert result["success"] is True
    item = result["items"][0]
    assert item["product_name_local"] == "కొబ్బరి నీళ్లు"
    assert item["display_name"] == "కొబ్బరి నీళ్లు"
    assert item["product_id"] is None
    assert item["catalog_matched"] is False
    assert item["name_needs_confirmation"] is True


def test_family_alias_verification_checks_the_entire_spoken_product_phrase():
    from inventory import _voice_billing_source_line_is_exact_family_alias

    assert _voice_billing_source_line_is_exact_family_alias(
        ("2 kg పాలు 40",), "milk"
    )
    assert not _voice_billing_source_line_is_exact_family_alias(
        ("2 kg బాదం పాలు 120",), "milk"
    )
    assert not _voice_billing_source_line_is_exact_family_alias(
        ("1 litre అమూల్ పాలు 60",), "milk"
    )
    assert _voice_billing_source_line_is_exact_family_alias(
        ("3 kg biyyam 90",), "rice"
    )
    assert not _voice_billing_source_line_is_exact_family_alias(
        ("3 kg black rice 90",), "rice"
    )


def test_truncated_english_name_cannot_match_a_shorter_catalog_product(monkeypatch):
    generic_fruit = SimpleNamespace(
        id=93,
        product_name="Fruit",
        sku="FRUIT-02",
        category="Produce",
        unit_price=20,
        current_stock=10,
        user_id=7,
        is_active=True,
        unit="kg",
    )
    result, _, _, _ = _run_voice_billing_endpoint(
        monkeypatch,
        [{
            "product_name_en": "Fruit",
            "product_name_local": "dragon fruit",
            "quantity": 2,
            "spoken_unit": "kg",
            "spoken_price_amount": 80,
            "spoken_price_kind": "unit",
            "confidence": 0.98,
        }],
        transcript="2 kg dragon fruit 80",
        language_code="en-IN",
        catalog_products=[generic_fruit],
        translated_text="2 kg dragon fruit 80",
    )

    assert result["success"] is True
    item = result["items"][0]
    assert item["product_name"].casefold() == "dragon fruit"
    assert item["product_id"] is None
    assert item["catalog_matched"] is False


def test_truncated_native_script_name_displays_complete_source_phrase_for_any_product(monkeypatch):
    generic_fruit = SimpleNamespace(
        id=94,
        product_name="Fruit",
        sku="FRUIT-03",
        category="Produce",
        unit_price=20,
        current_stock=10,
        user_id=7,
        is_active=True,
        unit="kg",
    )
    result, _, _, _ = _run_voice_billing_endpoint(
        monkeypatch,
        [{
            "product_name_en": "Fruit",
            "product_name_local": "పండు",
            "quantity": 2,
            "spoken_unit": "kg",
            "spoken_price_amount": 80,
            "spoken_price_kind": "unit",
            "confidence": 0.98,
        }],
        transcript="2 kg నుంగు పండు 80",
        language_code="te-IN",
        catalog_products=[generic_fruit],
        translated_text="2 kg ice apple 80",
    )

    assert result["success"] is True
    item = result["items"][0]
    assert item["spoken_product_name"] == "నుంగు పండు"
    assert item["display_name"] == "నుంగు పండు"
    assert item["product_id"] is None
    assert item["catalog_matched"] is False
    assert item["name_needs_confirmation"] is True
    assert item["needs_confirmation"] is True



def test_source_phrase_display_preserves_brand_casing():
    from inventory import (
        _voice_billing_display_case_spoken_phrase,
        _voice_billing_source_line_product_tokens,
    )

    assert _voice_billing_source_line_product_tokens(
        ("2 litre Nandini GoodLife Milk 80",), preserve_case=True
    ) == ("Nandini", "GoodLife", "Milk")
    assert _voice_billing_display_case_spoken_phrase("dragon fruit") == "Dragon Fruit"
    assert _voice_billing_display_case_spoken_phrase("Nandini GoodLife Milk") == "Nandini GoodLife Milk"
    assert _voice_billing_display_case_spoken_phrase("టమాటాలు") == "టమాటాలు"

def test_general_identity_token_matching_handles_plural_variants_and_case():
    from inventory import _voice_billing_expanded_tokens, _voice_billing_product_identity_tokens

    assert _voice_billing_product_identity_tokens("Tomatoes") == _voice_billing_product_identity_tokens("Tomato")
    assert _voice_billing_product_identity_tokens("Brinjals") == _voice_billing_product_identity_tokens("Brinjal")
    assert _voice_billing_product_identity_tokens("Nandini GoodLife Milk") == _voice_billing_product_identity_tokens("Nandini Goodlife Milk")
    assert "tomato" in _voice_billing_expanded_tokens("Tomatoes")


def test_source_phrase_extraction_ignores_attached_quantity_units():
    from inventory import _voice_billing_source_line_product_tokens

    assert _voice_billing_source_line_product_tokens(("500g rice 60",)) == ("rice",)
    assert _voice_billing_source_line_product_tokens(("1.5l coconut water 90",)) == ("coconut", "water")



@pytest.mark.parametrize(
    "kwargs, expected",
    [
        (
            {
                "catalog_matched": True,
                "name_needs_confirmation": False,
                "ambiguous_candidates": [],
                "source_phrase_not_preserved": False,
                "custom_name_grounded": False,
            },
            "verified_catalog",
        ),
        (
            {
                "catalog_matched": False,
                "name_needs_confirmation": False,
                "ambiguous_candidates": [],
                "source_phrase_not_preserved": False,
                "custom_name_grounded": True,
            },
            "custom_untracked",
        ),
        (
            {
                "catalog_matched": True,
                "name_needs_confirmation": True,
                "ambiguous_candidates": [],
                "source_phrase_not_preserved": False,
                "custom_name_grounded": False,
            },
            "needs_confirmation",
        ),
        (
            {
                "catalog_matched": True,
                "name_needs_confirmation": False,
                "ambiguous_candidates": [{"name": "Milk 500ml"}],
                "source_phrase_not_preserved": False,
                "custom_name_grounded": False,
            },
            "needs_confirmation",
        ),
        (
            {
                "catalog_matched": False,
                "name_needs_confirmation": False,
                "ambiguous_candidates": [],
                "source_phrase_not_preserved": False,
                "custom_name_grounded": False,
            },
            "needs_confirmation",
        ),
    ],
)
def test_product_identity_decision_uses_evidence_not_only_llm_confidence(kwargs, expected):
    assert _voice_billing_product_identity_status(**kwargs) == expected


def test_prompt_vocabulary_cache_is_shop_and_language_scoped_bounded_and_ttl_expired():
    cache = {}
    _voice_billing_cache_prompt_names(cache, (101, "te"), ["Boost Telugu"], now=100.0)
    _voice_billing_cache_prompt_names(cache, (202, "te"), ["Boost Hindi"], now=100.0)

    assert cache[(101, "te")][1] == ("Boost Telugu",)
    assert cache[(202, "te")][1] == ("Boost Hindi",)

    # An expired first shop entry is removed on the next cache write.
    _voice_billing_cache_prompt_names(cache, (303, "hi"), ["Milk"], now=401.0)
    assert (101, "te") not in cache
    assert (202, "te") not in cache
    assert cache[(303, "hi")][1] == ("Milk",)


def test_prompt_vocabulary_cache_evicts_oldest_entry_at_capacity():
    from inventory import _VOICE_BILLING_PROMPT_VOCAB_CACHE_MAX_ENTRIES

    cache = {
        (index, "en"): (100.0 + (index / 10000.0), (f"Product {index}",))
        for index in range(_VOICE_BILLING_PROMPT_VOCAB_CACHE_MAX_ENTRIES)
    }
    _voice_billing_cache_prompt_names(cache, (99999, "te"), ["Boost"], now=200.0)

    assert len(cache) == _VOICE_BILLING_PROMPT_VOCAB_CACHE_MAX_ENTRIES
    assert (0, "en") not in cache
    assert cache[(99999, "te")][1] == ("Boost",)


def test_sarvam_cost_estimate_requires_real_duration_and_configured_rates():
    rates = {
        "SARVAM_VOICE_BILLING_STT_COST_PER_MINUTE_INR": "0.60",
        "SARVAM_VOICE_BILLING_TRANSLATION_COST_PER_MINUTE_INR": "0.25",
    }
    cost, status = _voice_billing_estimated_sarvam_cost(
        audio_duration_ms=60000,
        modes_attempted=["transcribe", "translate"],
        environ=rates,
    )
    assert cost == pytest.approx(0.85)
    assert status == "configured_per_minute_rates"

    missing_cost, missing_status = _voice_billing_estimated_sarvam_cost(
        audio_duration_ms=None,
        modes_attempted=["transcribe"],
        environ=rates,
    )
    assert missing_cost is None
    assert missing_status == "duration_not_provided"

    unconfigured_cost, unconfigured_status = _voice_billing_estimated_sarvam_cost(
        audio_duration_ms=60000,
        modes_attempted=["transcribe"],
        environ={},
    )
    assert unconfigured_cost is None
    assert unconfigured_status == "rates_not_configured"


def test_sarvam_cost_estimate_rejects_invalid_rate_configuration():
    cost, status = _voice_billing_estimated_sarvam_cost(
        audio_duration_ms=60000,
        modes_attempted=["transcribe"],
        environ={"SARVAM_VOICE_BILLING_STT_COST_PER_MINUTE_INR": "-1"},
    )
    assert cost is None
    assert status == "invalid_rate_configuration"



@pytest.mark.parametrize(
    "duration, expected",
    [
        (None, None),
        (1, None),
        (30000, None),
        (0, "Audio duration must be greater than zero."),
        (-1, "Audio duration must be greater than zero."),
        (30001, "This voice-billing recording is longer than 30 seconds. Please record a shorter phrase."),
        ("not-a-number", "Audio duration must be a whole number of milliseconds."),
        (True, "Audio duration must be a whole number of milliseconds."),
    ],
)
def test_sarvam_rest_audio_duration_validation(duration, expected):
    assert _voice_billing_validate_audio_duration_ms(duration) == expected


def test_audio_endpoint_preserves_english_locale_alias(monkeypatch):
    import asyncio
    import inventory as inventory_module
    from types import SimpleNamespace

    monkeypatch.setenv("SARVAM_API_KEY", "unit-test-key")
    captured = {}

    async def fake_read(*_args, **_kwargs):
        return b"fake-audio", "audio.wav", "audio/wav", 1000

    def fake_transcribe(**kwargs):
        captured["sarvam_language_code"] = kwargs["language_code"]
        return {
            "transcript": "one rice",
            "language_code": "en-IN",
            "model": "saaras:v4",
            "provider": "Sarvam AI",
        }

    def fake_assess(payload, **_kwargs):
        return SimpleNamespace(
            accepted=True,
            reason="ok_unscored",
            text=payload["text"],
            kept_segments=1,
            dropped_segments=0,
            public=lambda: {"accepted": True},
        )

    async def fake_parse(request, *, user_id, db):
        captured["parsed_language_code"] = request.language_code
        return {"success": True, "items": [], "needs_clarification": False}

    monkeypatch.setattr(inventory_module, "read_validated_audio_upload", fake_read)
    monkeypatch.setattr(inventory_module, "transcribe_with_sarvam", fake_transcribe)
    monkeypatch.setattr(inventory_module, "_assess_transcription", fake_assess)
    monkeypatch.setattr(inventory_module, "parse_voice_billing", fake_parse)

    result = asyncio.run(
        inventory_module.parse_voice_billing_audio(
            audio=object(),
            language_code="english",
            audio_duration_ms=None,
            user_id=9,
            db=object(),
        )
    )

    assert captured["sarvam_language_code"] == "en"
    assert captured["parsed_language_code"] == "en"
    assert result["detected_language"] == "en"


def test_mixed_script_product_name_does_not_trigger_telugu_rate_prefix():
    import inventory as inv

    raw_item = {
        "product_name_en": "Pratibha Rice",
        "product_name_local": "ప్రతిభ rice",
        "product_name": "ప్రతిభ rice",
    }
    product = SimpleNamespace(product_name="ప్రతిభ rice", sku="")

    assert inv._voice_billing_has_explicit_rate_cue(
        raw_item,
        product,
        ("2 kg ప్రతిభ rice 100",),
    ) is False


def test_complete_telugu_rate_cue_after_product_name_is_recognized():
    import inventory as inv

    raw_item = {
        "product_name_en": "Pratibha Rice",
        "product_name_local": "ప్రతిభ rice",
        "product_name": "ప్రతిభ rice",
    }
    product = SimpleNamespace(product_name="ప్రతిభ rice", sku="")

    assert inv._voice_billing_has_explicit_rate_cue(
        raw_item,
        product,
        ("2 kg ప్రతిభ rice ప్రతి కిలో 100",),
    ) is True


def test_hyphenated_product_name_preserves_each_source_subtoken():
    import inventory as inv

    assert inv._voice_billing_source_line_product_tokens(
        ("2 Coca-Cola 30",),
        preserve_case=True,
    ) == ("Coca", "Cola")


@pytest.mark.parametrize(
    "raw_item, product_name, transcript, expected",
    [
        (
            {"product_name_en": "Sugar", "product_name_local": "Sugar"},
            "Sugar",
            "2 kg Sugar 100/kg",
            True,
        ),
        (
            {"product_name_en": "Sugar", "product_name_local": "Sugar"},
            "Sugar",
            "2 kg Sugar ₹50/kg",
            True,
        ),
        (
            {"product_name_en": "Eggs", "product_name_local": "Eggs"},
            "Eggs",
            "12 Eggs 72 एक-एक",
            True,
        ),
        (
            {"product_name_en": "एक-एक", "product_name_local": "एक-एक"},
            "एक-एक",
            "2 kg एक-एक 100",
            False,
        ),
    ],
)
def test_punctuation_bearing_rate_cues_are_checked_before_normalization(
    raw_item, product_name, transcript, expected
):
    import inventory as inv

    product = SimpleNamespace(product_name=product_name, sku="")
    assert inv._voice_billing_has_explicit_rate_cue(
        raw_item,
        product,
        (transcript,),
    ) is expected



@pytest.mark.parametrize(
    "language_code",
    [
        "or", "od", "as", "ne", "ur", "sd", "sat", "ks",
        "brx", "doi", "kok", "mai", "mni", "sa",
    ],
)
def test_voice_billing_audio_accepts_all_shared_sarvam_locales(language_code):
    from inventory import _voice_billing_supported_sarvam_language_code

    assert _voice_billing_supported_sarvam_language_code(language_code) == language_code


def test_voice_billing_audio_locale_normalization_preserves_aliases_and_rejects_unknown():
    from inventory import _voice_billing_supported_sarvam_language_code

    assert _voice_billing_supported_sarvam_language_code("english") == "en"
    assert _voice_billing_supported_sarvam_language_code("or-IN") == "or"
    assert _voice_billing_supported_sarvam_language_code("auto") == "auto"
    assert _voice_billing_supported_sarvam_language_code("und") == "und"
    assert _voice_billing_supported_sarvam_language_code("xx") is None


def test_voice_billing_item_evidence_matches_singular_product_names_in_plural_speech():
    from inventory import _voice_billing_item_evidence_transcripts

    rows = [
        {"product_name_en": "Soap", "product_name_local": "Soap"},
        {"product_name_en": "Tea", "product_name_local": "Tea"},
    ]
    evidence = _voice_billing_item_evidence_transcripts(
        rows[0],
        None,
        "2 soaps 30, 1 tea 20",
        "",
        item_count=2,
        all_raw_items=rows,
    )

    assert evidence == ("2 soaps 30",)


def test_code_mixed_telugu_asr_is_sent_to_llm_without_preparsing(monkeypatch):
    raw = "10 kg-లు బంగారం ₹100-లో, 2 kg chicken ₹300-లో, 4 kg mutton ₹400-లో, 1 kg sugar ₹60-లో, 8 గుడ్లు ₹90-కి, 1 kg బియ్యం ₹10-లో"
    _, captured, _, _ = _run_voice_billing_endpoint(
        monkeypatch,
        [{
            "product_name_en": "Gold",
            "product_name_local": "బంగారం",
            "quantity": 10,
            "spoken_unit": "kg",
            "spoken_price_amount": 100,
            "spoken_price_kind": "line_total",
            "confidence": 0.95,
        }],
        transcript=raw,
        language_code="te-IN",
        catalog_products=[],
        translated_text="10 kg gold 100, 2 kg chicken 300, 4 kg mutton 400, 1 kg sugar 60, 8 eggs 90, 1 kg rice 10",
    )
    prompt = captured["request"]["messages"][1]["content"]
    assert f"Original ASR transcript (authoritative for names and all numeric values): {raw}" in prompt
    assert "kg-లు" in prompt
    assert "₹100-లో" in prompt
    assert "Treat the original ASR transcript as a natural code-mixed sentence" in prompt


def test_voice_billing_explicit_comma_lines_preserve_grouped_prices_and_all_products():
    from inventory import _voice_billing_parse_explicit_comma_lines

    transcript = (
        "one charger 500, one phone Oppo K10 5G 17,500, "
        "one headset 1,500, one Bluetooth vibe 200."
    )
    items = _voice_billing_parse_explicit_comma_lines(transcript)

    assert items is not None
    assert [item["product_name_local"] for item in items] == [
        "charger", "phone Oppo K10 5G", "headset", "Bluetooth vibe"
    ]
    assert [item["quantity"] for item in items] == ["1", "1", "1", "1"]
    assert [item["spoken_price_amount"] for item in items] == [
        "500", "17500", "1500", "200"
    ]


def test_voice_billing_explicit_comma_recovery_fails_closed_on_ambiguous_segment():
    from inventory import _voice_billing_parse_explicit_comma_lines

    assert _voice_billing_parse_explicit_comma_lines(
        "one charger 500, phone Oppo K10 5G"
    ) is None
