"""Generate synthetic identity documents for workshop testing.

Every file is a one-page PDF clearly marked SYNTHETIC SPECIMEN with made-up data.
Do not use real identity documents in the workshop. Dates are relative to today,
so the set always contains a valid, an expiring-soon and an expired document.

    python scripts/make_synthetic_documents.py [--name "Alice Example"] [--out samples/synthetic]

No third-party packages are needed.
"""
import argparse
from datetime import date, timedelta
from pathlib import Path

WATERMARK = "SYNTHETIC SPECIMEN - NOT A REAL DOCUMENT"


def synthetic_documents(today: date, name: str = "Alice Example") -> list:
    """Return document definitions: file name, title, printed fields and the values a reader should extract."""
    def d(days):
        return today + timedelta(days=days)

    specs = [
        ("civil-id-valid.pdf", "NATIONAL_ID", "CIVIL ID CARD", "Card Number", "CID-20481234",
         d(-730), d(1095), "Synthetic Civil Registry Authority", "%d/%m/%Y"),
        ("passport-expiring-soon.pdf", "PASSPORT", "PASSPORT", "Passport No", "SP1234567",
         d(-3630), d(20), "Synthetic Passport Office", "%d %b %Y"),
        ("driving-licence-expired.pdf", "DRIVING_LICENSE", "DRIVING LICENCE", "Licence No", "DL-778899",
         d(-1855), d(-30), "Synthetic Traffic Department", "%Y-%m-%d"),
        ("business-licence-valid.pdf", "BUSINESS_LICENSE", "BUSINESS LICENCE", "Licence Number", "BL-2024-5566",
         d(-200), d(165), "Synthetic Economic Development Department", "%d/%m/%Y"),
        ("vehicle-registration-valid.pdf", "VEHICLE_REGISTRATION", "VEHICLE REGISTRATION CARD", "Registration No",
         "VR-445566", d(-100), d(265), "Synthetic Vehicle Licensing Authority", "%d-%m-%Y"),
    ]
    docs = []
    for file_name, code, title, number_label, number, issued, expiry, authority, fmt in specs:
        docs.append({
            "file_name": file_name, "document_type": code, "title": title,
            "fields": [("Document Type", title.title()), (number_label, number), ("Full Name", name),
                       ("Date of Issue", issued.strftime(fmt)), ("Date of Expiry", expiry.strftime(fmt)),
                       ("Issuing Authority", authority)],
            "expected": {"document_type": code, "document_number": number, "holder_name": name,
                         "issue_date": issued.isoformat(), "expiry_date": expiry.isoformat(),
                         "issuing_authority": authority},
        })
    return docs


DEMO_RECORD = "DEMONSTRATION RECORD - NOT AN OFFICIAL DOCUMENT"


def demo_issued_document(document_type: str, number: str, name: str, issue_date: str, expiry_date: str,
                         authority: str) -> bytes:
    """A plain record sheet for a workshop 'newly issued' document.

    It does not imitate a passport, civil ID or any official layout: it is a labelled
    list of fields headed DEMONSTRATION RECORD - NOT AN OFFICIAL DOCUMENT.
    """
    fields = [("Record type", f"Demonstration issuance record ({document_type})"), ("Document number", number),
              ("Holder", name), ("Date of Issue", issue_date), ("Date of Expiry", expiry_date),
              ("Issuing Authority", authority), ("Notice", "Created for GovEase workshop testing only")]
    return make_pdf(DEMO_RECORD, fields)


DEMO_SUPPORTING = "DEMONSTRATION SUPPORTING DOCUMENT - NOT AN OFFICIAL DOCUMENT"
SUPPORTING_KINDS = {"birth-certificate": "Birth certificate", "personal-photo": "Personal photo"}


def demo_supporting_document(kind: str, name: str) -> bytes:
    """A labelled stand-in for a supporting document (for new civil ID and passport applications).
    It is a plain list of fields, not an imitation of a certificate or a photo."""
    fields = [("Record type", f"Demonstration supporting document ({SUPPORTING_KINDS.get(kind, kind)})"),
              ("Person", name), ("Reference", f"DEMO-{kind.upper()}-0001"),
              ("Notice", "Created for GovEase workshop testing only")]
    return make_pdf(DEMO_SUPPORTING, fields)


def _escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def make_pdf(title: str, fields: list) -> bytes:
    """A minimal single-page PDF (A4) with selectable Helvetica text."""
    lines = [
        "0.85 0.85 0.85 rg 40 40 515 762 re f",            # light page frame
        "1 1 1 rg 45 45 505 752 re f",
        "BT /F1 9 Tf 0.6 0 0 rg 60 770 Td (" + _escape(WATERMARK) + ") Tj ET",
        "BT /F1 20 Tf 0 0 0 rg 60 720 Td (" + _escape(title) + ") Tj ET",
        "BT /F1 12 Tf 0 0 0 rg 22 TL 60 670 Td",
    ]
    for label, value in fields:
        lines.append(f"({_escape(label)}: {_escape(str(value))}) Tj T*")
    lines += ["ET", "BT /F1 40 Tf 0.9 0.9 0.9 rg 1 0 0 1 90 250 Tm (SPECIMEN) Tj ET"]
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


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--name", default="Alice Example", help="holder name printed on every document")
    parser.add_argument("--out", default="samples/synthetic", help="output folder")
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    for doc in synthetic_documents(date.today(), args.name):
        (out / doc["file_name"]).write_bytes(make_pdf(doc["title"], doc["fields"]))
        print(f"wrote {out / doc['file_name']}  (expires {doc['expected']['expiry_date']})")
    # Demonstration records for staff to upload as "newly issued" documents in the Administration Portal.
    today = date.today()
    for code, number in (("NATIONAL_ID", "CID-DEMO-0001"), ("PASSPORT", "SP-DEMO-0001")):
        name = f"demo-issued-{code.lower()}.pdf"
        (out / name).write_bytes(demo_issued_document(code, number, args.name, today.isoformat(),
                                                      (today + timedelta(days=5 * 365)).isoformat(),
                                                      "Synthetic Issuing Authority (demo)"))
        print(f"wrote {out / name}  (demonstration issuance record)")
    # Demonstration supporting documents for new civil ID and passport applications.
    for kind in SUPPORTING_KINDS:
        name = f"demo-supporting-{kind}.pdf"
        (out / name).write_bytes(demo_supporting_document(kind, args.name))
        print(f"wrote {out / name}  (demonstration supporting document)")


if __name__ == "__main__":
    main()
