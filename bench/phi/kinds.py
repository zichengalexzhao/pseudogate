"""The 18 Safe Harbor identifier kinds, 45 CFR 164.514(b)(2)(i)(A)-(R), and how Nemotron-PII labels map to them."""

from __future__ import annotations

import re

KINDS: dict[str, str] = {
    "A": "Names",
    "B": "Places smaller than a state",
    "C": "Dates (not year) and ages over 89",
    "D": "Phone numbers",
    "E": "Fax numbers",
    "F": "Email addresses",
    "G": "Social Security numbers",
    "H": "Medical record numbers",
    "I": "Health plan beneficiary numbers",
    "J": "Account numbers",
    "K": "Certificate and license numbers",
    "L": "Vehicle identifiers and plates",
    "M": "Device identifiers and serial numbers",
    "N": "Web addresses (URLs)",
    "O": "IP addresses",
    "P": "Biometric identifiers",
    "Q": "Full-face photos and comparable images",
    "R": "Other unique numbers and codes",
}

# The mapping the baselines were measured with. company_name counts as a name: the rule lists
# the identifiers of the individual's employers, and HHS's guidance names employers' names among
# those to remove. A label cannot tell an employer from another company, so every company name
# counts. Labels left out, such as state, gender, occupation, cvv or password, are not Safe
# Harbor identifiers of the person, or not the kind of number the rule lists.
NEMOTRON_LABELS: dict[str, str] = {
    "first_name": "A", "last_name": "A", "company_name": "A",
    "street_address": "B", "city": "B", "county": "B", "postcode": "B", "coordinate": "B",
    "date_of_birth": "C", "date": "C", "date_time": "C", "age": "C",
    "phone_number": "D",
    "fax_number": "E",
    "email": "F",
    "ssn": "G",
    "medical_record_number": "H",
    "health_plan_beneficiary_number": "I",
    "account_number": "J", "credit_debit_card": "J",
    "certificate_license_number": "K",
    "license_plate": "L", "vehicle_identifier": "L",
    "device_identifier": "M", "mac_address": "M",
    "url": "N",
    "ipv4": "O", "ipv6": "O",
    "biometric_identifier": "P",
    "national_id": "R", "tax_id": "R", "employee_id": "R", "customer_id": "R", "unique_id": "R", "user_name": "R",
}


def nemotron_kind(label: str, text: str) -> str | None:
    """The kind a labeled span counts as, or None; an age counts only when it is over 89, as the rule says."""
    kind = NEMOTRON_LABELS.get(label)
    if label == "age":
        number = re.search(r"\d+", text)
        if not number or int(number.group()) <= 89:
            return None
    return kind
