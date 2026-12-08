"""Spoken amounts must not be silently mis-summed on a customer's bill."""
import pytest

from inventory import _voice_billing_normalize_spoken_scales as normalize


@pytest.mark.parametrize("spoken, expected", [
    ("do hazaar paanch sau", "2500"),
    ("one thousand five hundred", "1500"),
    ("do hazaar paanch sau pachaas rupaye", "2550 rupaye"),
    ("teen hazaar do sau", "3200"),
    ("nalugu vela moodu vandalu", "4300"),
    ("paanch sau rupees ka rice", "500 rupees ka rice"),
    ("ek hazaar rupaye", "1000 rupaye"),
    ("3 vandalu", "300"),
    ("moodu vandalu rupayalu", "300 rupayalu"),
    ("teen sau pachaas", "350"),
    ("do sau paanch", "205"),
    ("10 hazaar", "10000"),
    ("2 kg rice 50 rupees", "2 kg rice 50 rupees"),
    ("paanch sau teen rupees", "503 rupees"),
    ("paanch sau aur 3 kg rice 200", "500 aur 3 kg rice 200"),
    ("paanch sau 3 kg rice", "500 3 kg rice"),
    ("two hundred and 2 litre oil", "200 and 2 litre oil"),
])
def test_spoken_number_scales(spoken, expected):
    assert normalize(spoken) == expected
