"""Demonstration payment receipts as a small one-page PDF (no third-party packages).

The receipt says, at the top and bottom, that it is a demonstration of a simulated
test payment and is not valid as proof of payment. The PDF uses a standard Latin
font, so the receipt text is in English.
"""

TITLE = "DEMONSTRATION RECEIPT - SIMULATED TEST PAYMENT"


def _escape(text) -> str:
    safe = str(text if text is not None else "-").encode("latin-1", "replace").decode("latin-1")
    return safe.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def receipt_lines(receipt: dict) -> list:
    amount = receipt.get("amount")
    currency = receipt.get("currency") or "(currency not configured)"
    return [
        ("Receipt number", receipt.get("receipt_number")),
        ("Payment ID", receipt.get("payment_id")),
        ("Application ID", receipt.get("application_id")),
        ("Citizen ID", receipt.get("citizen_id")),
        ("Citizen name", receipt.get("citizen_name")),
        ("Service", receipt.get("service_name")),
        ("Amount", f"{amount} {currency}" + (" (demonstration fee)" if receipt.get("fee_demonstration") else "")),
        ("Payment date", receipt.get("payment_date")),
        ("Transaction reference", receipt.get("transaction_reference")),
        ("Gateway reference", receipt.get("gateway_reference")),
        ("Payment status", receipt.get("status")),
        ("Gateway", "Simulated test gateway" if receipt.get("test_mode") else receipt.get("gateway")),
        ("Issued", receipt.get("issued_at")),
    ]


def receipt_pdf(receipt: dict) -> bytes:
    lines = ["BT /F1 9 Tf 0.7 0 0 rg 60 790 Td (" + _escape("NOT VALID AS PROOF OF PAYMENT - NO MONEY WAS TRANSFERRED")
             + ") Tj ET",
             "BT /F1 16 Tf 0 0 0 rg 60 760 Td (" + _escape(TITLE) + ") Tj ET",
             "BT /F1 12 Tf 0 0 0 rg 60 735 Td (GovEase Government Services) Tj ET",
             "BT /F1 11 Tf 0 0 0 rg 20 TL 60 700 Td"]
    lines += [f"({_escape(label)}: {_escape(value)}) Tj T*" for label, value in receipt_lines(receipt)]
    lines += ["ET", "BT /F1 9 Tf 0.3 0.3 0.3 rg 60 120 Td (" + _escape(receipt.get("disclaimer", "")) + ") Tj ET",
              "BT /F1 44 Tf 0.9 0.9 0.9 rg 1 0 0 1 120 300 Tm (DEMONSTRATION) Tj ET"]
    stream = "\n".join(lines).encode("latin-1")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)
