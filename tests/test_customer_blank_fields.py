"""An empty optional field must not stop a customer being saved."""
import pytest
from pydantic import ValidationError

from customers import CustomerCreate


def test_blank_optional_fields_use_defaults():
    customer = CustomerCreate(customer_name="Ravi", phone="+91 98765 43210", email="",
                              credit_limit=None, contact_preference=None)
    assert (customer.phone, customer.email, customer.credit_limit) == ("9876543210", None, 0)


@pytest.mark.parametrize("payload", [{"customer_name": "Ravi", "phone": ""},
                                     {"customer_name": "", "phone": "9876543210"}])
def test_name_and_phone_are_still_required(payload):
    with pytest.raises(ValidationError):
        CustomerCreate(**payload)


def test_offline_queue_field_name_is_accepted():
    customer = CustomerCreate(name="Ravi", phone="9876543210", email="", address="")
    assert customer.customer_name == "Ravi"
