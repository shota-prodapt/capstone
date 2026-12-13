"""Minimise a synthetic subscriber record before staging. Never persist the input."""

import hmac
import re
import unicodedata
from hashlib import sha256
from ipaddress import ip_interface

from .data import coarsen_cell, tokenize_subscriber


def protect(record, key):
    if not isinstance(record, dict):
        raise ValueError("invalid_profile")
    circle = record.get("circle")
    msisdn = tokenize_subscriber(record.get("msisdn"), circle, key)
    cluster = coarsen_cell(record.get("cell"), circle)
    if not isinstance(record.get("interface"), str) or "/" not in record["interface"]:
        raise ValueError("invalid_network")
    try:
        network = ip_interface(record["interface"])
    except ValueError:
        raise ValueError("invalid_network") from None

    def pseudonym(label, raw):
        if not isinstance(raw, str) or not raw.strip() or len(raw) > 256 or not raw.isprintable():
            raise ValueError("invalid_protected_field")
        normalized = unicodedata.normalize("NFKC", raw.strip())
        digest = hmac.new(key, f"profile/v1/{circle}/{label}/{normalized}".encode(), sha256).hexdigest()[:24]
        return f"p91_{circle}_{label}_{digest}"

    # Arbitrary extra fields (ID documents, credentials, free text, coordinates)
    # have no mapping to the output. Never forward a source document or header.
    result = {
        "subscriber_token": msisdn,
        "cell_cluster": cluster,
        "network_group": pseudonym("net", str(network.network)),
        "network_node": pseudonym("node", str(network.ip)),
        "host_token": pseudonym("host", record.get("hostname")),
    }
    for label in ("imsi", "imei", "account", "name", "address"):
        result[label + "_token"] = pseudonym(label, record.get(label))
    return result


def classify_message(channel, body):
    """Only a closed, non-executable classification may leave the untrusted zone."""
    if (
        channel not in ("complaint", "email", "partner_note")
        or not isinstance(body, str)
        or len(body) > 32000
    ):
        raise ValueError("invalid_message")
    normalized = unicodedata.normalize("NFKC", body).casefold()
    hints = {
        "billing": r"bill|invoice|charge",
        "payment": r"payment|recharge|wallet",
        "settlement": r"settlement|remittance",
    }
    matches = [label for label, words in hints.items() if re.search(r"\b(?:" + words + r")\b", normalized)]
    return {"channel": channel, "topic": matches[0] if len(matches) == 1 else "unclassified"}
