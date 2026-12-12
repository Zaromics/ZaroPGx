"""The page's header preview reads only keys /upload/inspect-header sends.

It read `result.original_filename`, which the endpoint has never sent, so the
Filename badge fell back to the server's temporary copy and showed every file as
`tmpXXXXXXXX_<name>`. A key the page reads and the endpoint does not send fails
silently like that, so the keys are held together here: the page's reads come from
viewHeader's source, the endpoint's from a real response.
"""

from __future__ import annotations

import re
from pathlib import Path

PAGE = Path(__file__).resolve().parents[1] / "app" / "templates" / "index.html"
VCF = Path(__file__).resolve().parents[1] / "test_data" / "pharmcat.example.vcf"


def _view_header_source() -> str:
    html = PAGE.read_text(encoding="utf-8")
    start = html.index("async function viewHeader")
    end = re.compile(r"\n        (?:async )?function ").search(html, start + 1)
    assert end, "viewHeader's end not found"
    return html[start : end.start()]


def test_every_key_the_preview_reads_is_one_the_endpoint_sends(client):
    with VCF.open("rb") as fh:
        response = client.post(
            "/upload/inspect-header",
            files={"file": (VCF.name, fh, "application/octet-stream")},
        )
    assert response.status_code == 200, response.text
    sent = set(response.json())
    # `message` is read only on a failed response, which carries it.
    read = set(re.findall(r"\bresult\.([a-z_]+)", _view_header_source())) - {"message"}

    assert read, "viewHeader no longer reads the response"
    assert read <= sent, sorted(read - sent)


def test_the_preview_names_the_file_as_it_was_chosen(client):
    with VCF.open("rb") as fh:
        response = client.post(
            "/upload/inspect-header",
            files={"file": (VCF.name, fh, "application/octet-stream")},
        )
    assert response.json()["filename"] == VCF.name
    source = _view_header_source()
    assert "file_info.path" not in source, "the temporary copy's name is back"
    assert "escapeHtml(headerInfo.filename" in source


def test_the_sequencing_profile_loses_every_underscore():
    """`.replace('_', ' ')` replaces the first only: "WHOLE EXOME_SEQUENCING"."""
    source = _view_header_source()
    assert "sequencing_profile.replace('_'" not in source
    assert "sequencing_profile.replaceAll('_', ' ')" in source
