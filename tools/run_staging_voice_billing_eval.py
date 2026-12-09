"""Evaluate voice-billing parsing against manually labelled staging recordings.

This tool calls only /api/inventory/voice-billing/parse-audio. It does not create
invoices, update inventory, or commit stock movements. Output is transcript-free.
"""
from __future__ import annotations

import argparse
import json
import math
import mimetypes
import os
import re
import statistics
import sys
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import requests

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.staging_config import validate_staging_base_url


def _normalized(value: Any) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", str(value or "").casefold())).strip()


def _decimal(value: Any) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError("missing_or_non_numeric")
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError("missing_or_non_numeric")
    if not parsed.is_finite():
        raise ValueError("non_finite_number")
    return parsed


def _line_name(item: dict[str, Any]) -> str:
    return str(item.get("product_name_en") or item.get("product_name") or "").strip()


def evaluate_response_payload(payload: dict[str, Any], case: dict[str, Any]) -> list[str]:
    """Return machine-readable failure reasons without exposing speech contents."""
    failures: list[str] = []
    actual = payload.get("items")
    expected = case.get("expected_items")
    if payload.get("success") is not True:
        failures.append("parse_not_successful")
    if not isinstance(actual, list):
        failures.append("items_missing")
        return failures
    if not isinstance(expected, list) or not expected:
        failures.append("expected_items_missing")
        return failures
    if len(actual) != len(expected):
        failures.append("item_count_mismatch")

    unused = [dict(item) for item in actual if isinstance(item, dict)]
    for expected_item in expected:
        expected_name = str(
            expected_item.get("product_name_en") or expected_item.get("product_name") or ""
        ).strip()
        if not expected_name:
            failures.append("expected_product_name_missing")
            continue
        expected_key = _normalized(expected_name)
        match_index = next(
            (index for index, item in enumerate(unused)
             if _normalized(_line_name(item)) == expected_key),
            None,
        )
        if match_index is None:
            failures.append("expected_product_not_found")
            continue
        item = unused.pop(match_index)

        for actual_key, expected_key_name, reason in (
            ("quantity", "quantity", "quantity_mismatch"),
            ("unit_price", "unit_price", "unit_price_mismatch"),
        ):
            try:
                actual_number = _decimal(item.get(actual_key))
                expected_number = _decimal(expected_item.get(expected_key_name))
                if abs(actual_number - expected_number) > Decimal("0.01"):
                    failures.append(reason)
            except ValueError:
                failures.append(reason)

        if item.get("quantity_grounded") is not True:
            failures.append("quantity_not_grounded")
        if item.get("unit_grounded") is not True:
            failures.append("unit_not_grounded")
        if item.get("price_grounded") is not True:
            failures.append("price_not_grounded")

        expected_identity = expected_item.get("product_identity_status")
        if expected_identity is not None and item.get("product_identity_status") != expected_identity:
            failures.append("product_identity_status_mismatch")

        display_fragment = str(expected_item.get("display_name_contains") or "").strip()
        if display_fragment and _normalized(display_fragment) not in _normalized(item.get("display_name")):
            failures.append("localized_display_name_mismatch")

    if unused:
        failures.append("unexpected_items_returned")

    expected_language = str(case.get("expected_detected_language") or "").strip().lower()
    actual_language = str(payload.get("detected_language") or "").strip().lower()
    if expected_language and not actual_language.startswith(expected_language):
        failures.append("detected_language_mismatch")

    expected_fragments = case.get("expected_transcript_fragments") or []
    if expected_fragments:
        transcript = str(payload.get("transcript") or "").casefold()
        if any(str(fragment).casefold() not in transcript for fragment in expected_fragments):
            failures.append("transcript_fragment_mismatch")

    return list(dict.fromkeys(failures))


def _load_manifest(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        raise ValueError(
            f"Fixture manifest not found: {path}. Add reviewed real recordings and manifest first."
        )
    payload = json.loads(path.read_text(encoding="utf-8"))
    cases = payload.get("cases") if isinstance(payload, dict) else None
    if not isinstance(cases, list) or not cases:
        raise ValueError("Manifest must contain a non-empty 'cases' array.")
    seen_ids: set[str] = set()
    for case in cases:
        if not isinstance(case, dict):
            raise ValueError("Each manifest case must be an object.")
        case_id = str(case.get("id") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", case_id) or case_id in seen_ids:
            raise ValueError("Each case needs a unique, safe id.")
        seen_ids.add(case_id)
        language = str(case.get("language_code") or "").strip()
        if not language or len(language) > 16:
            raise ValueError(f"Case {case_id} needs a language_code.")
        audio_path = (ROOT / str(case.get("audio_file") or "")).resolve()
        try:
            audio_path.relative_to(ROOT.resolve())
        except ValueError as exc:
            raise ValueError(f"Case {case_id} audio_file must stay inside the repository.") from exc
        if not audio_path.is_file():
            raise ValueError(f"Audio file missing for case {case_id}.")
        if not isinstance(case.get("expected_items"), list) or not case["expected_items"]:
            raise ValueError(f"Case {case_id} needs expected_items.")
        for expected in case["expected_items"]:
            if not isinstance(expected, dict) or not (
                expected.get("product_name_en") or expected.get("product_name")
            ):
                raise ValueError(f"Case {case_id} has an expected item without a canonical product name.")
            _decimal(expected.get("quantity"))
            _decimal(expected.get("unit_price"))
    return cases


def _login(base_url: str, email: str, password: str) -> requests.Session:
    session = requests.Session()
    response = session.post(
        f"{base_url}/auth/login",
        json={"email": email, "password": password},
        timeout=45,
    )
    response.raise_for_status()
    payload = response.json()
    token = payload.get("access_token") or payload.get("token")
    if not token:
        raise ValueError("Staging login returned no access token.")
    session.headers.update({"Authorization": f"Bearer {token}"})
    return session


def run_evaluation(manifest_path: Path) -> dict[str, Any]:
    base_url = validate_staging_base_url(os.environ.get("STAGING_BASE_URL"))
    email = os.environ.get("STAGING_TEST_EMAIL", "").strip()
    password = os.environ.get("STAGING_TEST_PASSWORD", "")
    if not email or not password:
        raise ValueError("STAGING_TEST_EMAIL and STAGING_TEST_PASSWORD are required.")
    cases = _load_manifest(manifest_path)

    results: list[dict[str, Any]] = []
    endpoint_ms: list[float] = []
    estimated_costs: list[float] = []

    with _login(base_url, email, password) as session:
        for case in cases:
            audio_path = (ROOT / str(case["audio_file"])).resolve()
            mime_type = str(case.get("mime_type") or mimetypes.guess_type(audio_path.name)[0] or "audio/wav")
            data = {"language_code": str(case["language_code"])}
            duration_ms = case.get("audio_duration_ms")
            if duration_ms is not None:
                data["audio_duration_ms"] = str(int(duration_ms))

            started = time.perf_counter()
            with audio_path.open("rb") as audio_stream:
                response = session.post(
                    f"{base_url}/api/inventory/voice-billing/parse-audio",
                    data=data,
                    files={"audio": (audio_path.name, audio_stream, mime_type)},
                    timeout=150,
                )
            elapsed_ms = (time.perf_counter() - started) * 1000.0

            case_failures: list[str]
            response_payload: dict[str, Any] = {}
            if response.status_code < 200 or response.status_code >= 300:
                case_failures = [f"http_{response.status_code}"]
            else:
                try:
                    response_payload = response.json()
                    if not isinstance(response_payload, dict):
                        raise ValueError("unexpected_response_shape")
                    case_failures = evaluate_response_payload(response_payload, case)
                except (ValueError, json.JSONDecodeError):
                    case_failures = ["invalid_json_response"]

            endpoint_ms.append(elapsed_ms)
            usage = response_payload.get("usage_metrics") or {}
            estimated_cost = usage.get("estimated_sarvam_cost_inr")
            if isinstance(estimated_cost, (int, float)) and math.isfinite(float(estimated_cost)):
                estimated_costs.append(float(estimated_cost))

            results.append({
                "case_id": case["id"],
                "passed": not case_failures,
                "failure_reasons": case_failures,
                "endpoint_ms": round(elapsed_ms, 1),
                "item_count": len(response_payload.get("items") or [])
                    if isinstance(response_payload.get("items"), list) else 0,
            })

    passed = sum(1 for result in results if result["passed"])
    return {
        "case_count": len(results),
        "passed_cases": passed,
        "failed_cases": len(results) - passed,
        "case_pass_rate": round(passed / len(results), 4),
        "endpoint_latency_ms_p50": round(statistics.median(endpoint_ms), 1),
        "endpoint_latency_ms_max": round(max(endpoint_ms), 1),
        "estimated_sarvam_cost_total_inr": round(sum(estimated_costs), 4)
            if len(estimated_costs) == len(results) else None,
        "cost_estimates_available_for_all_cases": len(estimated_costs) == len(results),
        "results": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--manifest",
        default="tests/fixtures/voice_billing_audio/manifest.json",
        help="Repository-relative JSON manifest containing real labelled audio cases.",
    )
    parser.add_argument("--output", default="voice-billing-staging-eval.json")
    args = parser.parse_args()

    manifest_path = (ROOT / args.manifest).resolve()
    try:
        manifest_path.relative_to(ROOT.resolve())
    except ValueError:
        parser.error("--manifest must resolve inside the repository.")

    try:
        result = run_evaluation(manifest_path)
    except Exception as exc:
        print(f"Voice staging evaluation could not run: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    output_path = (ROOT / args.output).resolve()
    try:
        output_path.relative_to(ROOT.resolve())
    except ValueError:
        parser.error("--output must resolve inside the repository.")
    output_path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: value for key, value in result.items() if key != "results"}, indent=2))
    for row in result["results"]:
        print(f"{row['case_id']}: {'PASS' if row['passed'] else 'FAIL'} {','.join(row['failure_reasons'])}")
    return 0 if result["failed_cases"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
