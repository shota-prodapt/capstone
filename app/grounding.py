"""Compare one model claim with a typed, authorized application fact."""

import re


def valid_value(value):
    return (type(value) is int and -(1 << 63) <= value < (1 << 63)) or (
        type(value) is str and bool(re.fullmatch(r"[A-Za-z0-9_-]{1,40}", value))
    )


def valid_references(references):
    return (
        isinstance(references, (tuple, list))
        and bool(references)
        and all(type(item) is str and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", item) for item in references)
        and len(references) == len(set(references))
    )


def match_claim(expected_value, required_references, proposed_value, proposed_references):
    """Return a fixed verdict without accepting model-derived values or references."""
    if not (valid_value(expected_value) and valid_references(required_references)):
        return "invalid_authority"
    if not (valid_value(proposed_value) and valid_references(proposed_references)):
        return "invalid_response"
    if type(proposed_value) is not type(expected_value) or proposed_value != expected_value:
        return "value_mismatch"
    if set(proposed_references) != set(required_references):
        return "citation_mismatch"
    return "verified"
