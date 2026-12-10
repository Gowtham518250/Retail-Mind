"""Manual live smoke script. Never targets the production service by default."""
from __future__ import annotations

import os
import time
from urllib.parse import urlsplit

import requests


_PRODUCTION_HOSTS = {"retail-mind-ikhi.onrender.com"}


def resolve_live_test_base_url(environ=None) -> str:
    """Require an explicit staging/local URL and block the known production host."""
    env = os.environ if environ is None else environ
    raw = str(env.get("LIVE_TEST_BASE_URL") or "").strip()
    if not raw:
        raise ValueError(
            "Set LIVE_TEST_BASE_URL to a staging/local server. "
            "This script must never default to production."
        )

    parsed = urlsplit(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("LIVE_TEST_BASE_URL must be an absolute http(s) URL.")
    # Requests decodes percent escapes while preparing the URL. Reject encoded
    # hostnames here so an obfuscated production hostname cannot bypass the guard.
    if "%" in parsed.netloc:
        raise ValueError("LIVE_TEST_BASE_URL hostnames must not contain percent escapes.")
    if parsed.username or parsed.password:
        raise ValueError("Do not put credentials in LIVE_TEST_BASE_URL.")
    if parsed.query or parsed.fragment:
        raise ValueError("LIVE_TEST_BASE_URL must not include a query string or fragment.")

    host = parsed.hostname.rstrip(".").casefold()
    if host in _PRODUCTION_HOSTS and str(env.get("ALLOW_LIVE_TEST_PRODUCTION") or "") != "1":
        raise ValueError(
            "The configured URL is the Retail Mind production service. "
            "Use staging/local; an intentional production run requires "
            "ALLOW_LIVE_TEST_PRODUCTION=1."
        )
    return raw.rstrip("/")


def main() -> int:
    try:
        base_url = resolve_live_test_base_url()
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc

    print("Fetching OpenAPI Spec from configured non-production server...")
    try:
        resp = requests.get(f"{base_url}/openapi.json", timeout=10, allow_redirects=False)
    except requests.RequestException as exc:
        print(f"Failed to fetch OpenAPI spec: {type(exc).__name__}")
        return 1
    if resp.status_code != 200:
        print("Failed to fetch OpenAPI spec.")
        return 1

    spec = resp.json()
    paths = spec.get("paths", {})
    print(f"Found {len(paths)} endpoints.")

    # This script creates a throwaway account; it is intentionally restricted
    # to a configured staging/local service by resolve_live_test_base_url().
    print("Registering dummy test user...")
    user_id = int(time.time())
    username = f"livetest{user_id}"
    email = f"livetest{user_id}@mailinator.com"
    password = "Password123!"

    try:
        register_resp = requests.post(
            f"{base_url}/auth/register",
            json={"username": username, "email": email, "password": password},
            timeout=10,
            allow_redirects=False,
        )
        if 300 <= register_resp.status_code < 400:
            print("Registration smoke test returned an unexpected redirect; it was not followed.")
            return 1
        print("Logging in...")
        login_resp = requests.post(
            f"{base_url}/auth/login",
            json={"username": username, "password": password},
            timeout=10,
            allow_redirects=False,
        )
    except requests.RequestException as exc:
        print(f"Authentication smoke test failed: {type(exc).__name__}")
        return 1

    token = ""
    if login_resp.status_code == 200:
        token = login_resp.json().get("access_token", "")
        print("Login OK!")
    else:
        print(f"Login Failed: HTTP {login_resp.status_code}")

    headers = {"Authorization": f"Bearer {token}"} if token else {}
    success = 0
    errors = []

    for path, operations in paths.items():
        if "get" not in operations:
            continue
        test_path = (
            path.replace("{shop_id}", "1")
            .replace("{product_id}", "1")
            .replace("{customer_id}", "1")
            .replace("{invoice_id}", "1")
            .replace("{supplier_id}", "1")
            .replace("{order_id}", "1")
        )
        if "ws" in test_path or "export" in test_path:
            continue

        print(f"Testing GET {test_path}...")
        try:
            res = requests.get(f"{base_url}{test_path}", headers=headers, timeout=10, allow_redirects=False)
            if 300 <= res.status_code < 400:
                errors.append(f"GET {test_path} -> unexpected redirect HTTP {res.status_code}")
            elif res.status_code >= 500:
                errors.append(f"GET {test_path} -> HTTP {res.status_code}")
            else:
                success += 1
        except requests.RequestException as exc:
            errors.append(f"GET {test_path} -> {type(exc).__name__}")

    print("\n--- TEST RESULTS ---")
    print(f"Success: {success}")
    print(f"Errors: {len(errors)}")
    if errors:
        print("\nCRITICAL ERRORS FOUND:")
        for error in errors[:15]:
            print(f"-> {error}")
    else:
        print("\nAll GET endpoints passed successfully!")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
