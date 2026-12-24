"""PDF text extraction, run against real PDF bytes.

The covers had tests and the text did not, so a pypdf major bump could have
emptied every saved PDF without a single failure.
"""
import asyncio

import pytest

from backend.core.extractor import extract_pdf


def _pdf(*pages: str) -> bytes:
    """A minimal, valid PDF with one line of Helvetica per page."""
    kids = " ".join(f"{4 + i * 2} 0 R" for i in range(len(pages)))
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{kids}] /Count {len(pages)} >>",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    for i, text in enumerate(pages):
        stream = f"BT /F1 24 Tf 72 700 Td ({text}) Tj ET" if text else ""
        objects.append(
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {5 + i * 2} 0 R >>"
        )
        objects.append(f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream")

    out, offsets = b"%PDF-1.4\n", []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n{body}\nendobj\n".encode()
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets)
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref}\n%%EOF\n"
    ).encode()
    return out


def test_every_page_is_read_in_order(tmp_path):
    path = tmp_path / "Lease 2026.pdf"
    path.write_bytes(_pdf("Rent is due monthly", "Signed in Brussels"))

    memo = asyncio.run(extract_pdf(str(path)))

    assert memo["title"] == "Lease 2026"
    assert memo["type"] == "document"
    assert memo["content_text"] == "Rent is due monthly\n\nSigned in Brussels"
    assert memo["description"] == memo["content_text"]


def test_a_page_with_no_text_is_skipped(tmp_path):
    path = tmp_path / "scan.pdf"
    path.write_bytes(_pdf("", "Only page two has words"))

    memo = asyncio.run(extract_pdf(str(path)))

    assert memo["content_text"] == "Only page two has words"


def test_a_file_that_is_not_a_pdf_raises(tmp_path):
    path = tmp_path / "broken.pdf"
    path.write_bytes(b"this is not a pdf at all")

    with pytest.raises(Exception):
        asyncio.run(extract_pdf(str(path)))
