"""Schema rules for Klipper printers (backend_type)."""

import pytest
from pydantic import ValidationError

from backend.app.schemas.printer import PrinterCreate


def test_klipper_needs_no_serial_or_key():
    p = PrinterCreate(name="Voron", ip_address="10.42.0.20", backend_type="klipper", backend_port=7125)
    assert p.serial_number == "KLIPPER-10.42.0.20:7125"
    assert p.access_code == ""


def test_klipper_default_port_in_serial():
    p = PrinterCreate(name="V", ip_address="10.42.0.21", backend_type="klipper")
    assert p.serial_number.endswith(":7125")


def test_bambu_still_requires_serial_and_code():
    with pytest.raises(ValidationError):
        PrinterCreate(name="X1C", ip_address="10.0.0.2", serial_number="01S00A", backend_type="bambu")
    with pytest.raises(ValidationError):
        PrinterCreate(name="X1C", ip_address="10.0.0.2", access_code="12345678")
    assert PrinterCreate(name="X1C", ip_address="10.0.0.2", serial_number="01s00a", access_code="12345678").serial_number == "01S00A"
