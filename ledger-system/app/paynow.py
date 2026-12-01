"""PayNow / SGQR payload builder (EMVCo merchant-presented QR, TLV encoded)."""

from typing import Literal


def crc16_ccitt(data: bytes) -> str:
    """CRC-16/CCITT-FALSE (poly 0x1021, init 0xFFFF). crc16(b'123456789') == '29B1'."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if crc & 0x8000 else (crc << 1)
            crc &= 0xFFFF
    return f"{crc:04X}"


def _tlv(tag: str, value: str) -> str:
    if len(value) > 99:
        raise ValueError(f"field {tag} too long")
    return f"{tag}{len(value):02d}{value}"


def build_paynow_payload(
    *,
    proxy_type: Literal["mobile", "uen"],
    proxy_value: str,
    merchant_name: str,
    amount_cents: int | None = None,
    editable: bool = False,
    reference: str | None = None,
    expiry: str | None = None,  # YYYYMMDD
    city: str = "Singapore",
) -> str:
    """
    Build the string to render as a QR code.

    proxy_value: mobile in +65XXXXXXXX form, or the UEN.
    amount_cents: omit for a static QR where the payer enters the amount.
    """
    proxy_code = {"mobile": "0", "uen": "2"}[proxy_type]

    merchant_account = (
        _tlv("00", "SG.PAYNOW")
        + _tlv("01", proxy_code)
        + _tlv("02", proxy_value)
        + _tlv("03", "1" if editable else "0")
    )
    if expiry:
        merchant_account += _tlv("04", expiry)

    parts = [
        _tlv("00", "01"),  # payload format indicator
        _tlv("01", "12" if amount_cents is not None else "11"),  # dynamic / static
        _tlv("26", merchant_account),
        _tlv("52", "0000"),  # merchant category code
        _tlv("53", "702"),  # SGD (ISO 4217 numeric)
    ]
    if amount_cents is not None:
        parts.append(_tlv("54", f"{amount_cents // 100}.{amount_cents % 100:02d}"))
    parts += [
        _tlv("58", "SG"),
        _tlv("59", merchant_name[:25]),
        _tlv("60", city[:15]),
    ]
    if reference:
        parts.append(_tlv("62", _tlv("01", reference[:25])))  # bill number / reference

    body = "".join(parts) + "6304"  # CRC tag + length are part of the checksummed data
    return body + crc16_ccitt(body.encode("ascii"))
