"""Offline checks for the frozen WP-P3 bibliography and its live-source receipts."""

from hashlib import sha256
import json
import re

import pytest

from . import build_verify_bib as bib


@pytest.fixture(scope="module")
def snapshot():
    bib_path = bib.FROZEN_DIR / bib.BIB_PATH
    audit_path = bib.FROZEN_DIR / bib.AUDIT_PATH
    return bib_path.read_text(encoding="ascii"), json.loads(audit_path.read_text(encoding="utf-8"))


def parse_generated_bibtex(text):
    """Read the generated subset of BibTeX, including nested brace values."""
    entries = {}
    start = re.compile(r"\s*@([a-z]+)\{([a-z0-9]+),\s*")
    field = re.compile(r"\s*([a-z]+)\s*=\s*\{")
    content = re.sub(r"^%[^\n]*\n", "", text, flags=re.M)
    position = 0
    while content[position:].strip():
        header = start.match(content, position)
        assert header is not None, f"Invalid entry at offset {position}"
        kind, key = header.groups()
        assert key not in entries
        fields = {}
        position = header.end()
        while True:
            assignment = field.match(content, position)
            assert assignment is not None, f"Invalid field at offset {position} in {key}"
            name = assignment[1]
            assert name not in fields
            depth = 1
            value_start = assignment.end()
            position = value_start
            while depth:
                assert position < len(content), f"Unclosed {name} in {key}"
                char = content[position]
                if char == "\\":
                    position += 2
                    continue
                depth += (char == "{") - (char == "}")
                position += 1
            fields[name] = content[value_start:position - 1]
            closing = re.match(r"\s*([},])", content[position:])
            assert closing is not None, f"Missing field delimiter after {name} in {key}"
            position += closing.end()
            if closing[1] == "}":
                break
        entries[key] = (kind, fields)
    return entries


def test_bibtex_matches_live_receipts(snapshot):
    text, audit = snapshot
    parsed = parse_generated_bibtex(text)
    assert 38 <= len(parsed) <= 44
    entries = {entry["key"]: entry for entry in audit["entries"]}
    assert len(parsed) == len(entries) == len(audit["entries"])
    assert parsed.keys() == entries.keys()
    assert {entry["pillar"] for entry in entries.values()} == set(bib.PILLARS)

    dois = set()
    recent = 0
    for key, (kind, fields) in parsed.items():
        entry = entries[key]
        assert entry["status"] == "verified"
        assert all(fields.get(name) for name in bib.REQUIRED[kind])
        verified_dois = {
            source["metadata"]["DOI"].lower()
            for source in entry["receipts"] if source["source"] == "crossref"
        }
        verified_dois.update(
            source["metadata"]["doi"].removeprefix("https://doi.org/").lower()
            for source in entry["receipts"] if source["source"] == "openalex"
        )
        if "doi" in fields:
            assert fields["doi"] not in dois
            dois.add(fields["doi"])
            assert verified_dois == {fields["doi"]}
        else:
            assert not verified_dois
            assert fields["url"].startswith("https://")
        if entry["recent_marine"]:
            assert 2023 <= int(fields["year"]) <= 2026
            recent += 1
    assert recent >= 12
    assert audit["summary"]["recent_marine_control_2023_to_2026"] == recent
    assert audit["summary"]["verified_dois"] == len(dois)


def test_offline_cli_reads_audit_without_network(monkeypatch, capsys, snapshot):
    def fail_network(*args, **kwargs):
        pytest.fail("Offline verification opened a network connection")

    monkeypatch.setattr(bib, "urlopen", fail_network)
    assert bib.main(["--offline", "--paper-dir", str(bib.FROZEN_DIR),
                     "--audit", str(bib.FROZEN_DIR / bib.AUDIT_PATH)]) == 0
    assert json.loads(capsys.readouterr().out) == snapshot[1]["summary"]


def test_audit_rejects_a_doi_without_matching_receipt(snapshot):
    _, audit = snapshot
    entry = next(entry for entry in audit["entries"] if entry["key"] == "andersson2019casadi")
    receipt = next(receipt for receipt in entry["receipts"] if receipt["source"] == "crossref")
    changed = {**receipt, "metadata": {**receipt["metadata"], "DOI": "10.1000/unverified"}}
    entries = [{**entry, "receipts": [changed]} if item is entry else item for item in audit["entries"]]
    with pytest.raises(ValueError, match="DOI mismatch"):
        bib.render_audited_entries(entries)


def test_publisher_fields_and_latex_escaping(snapshot):
    parsed = parse_generated_bibtex(snapshot[0])
    fields = {key: record[1] for key, record in parsed.items()}
    assert fields["fossen2021"]["edition"] == "2nd"
    assert fields["rasmussen2006gpml"]["year"] == "2006"
    assert fields["verschueren2022acados"]["year"] == "2022"
    assert fields["andersson2019casadi"]["year"] == "2019"
    assert "{CasADi}" in fields["andersson2019casadi"]["title"]
    assert "{SO(2)}" in fields["wang2022equivariant"]["title"]
    assert fields["wang2022equivariant"]["howpublished"] == "{ICLR}"
    assert bib.latex("A & B_1 is 50% #1", protect=True) == r"A \& B\_1 is 50\% \#1"


def test_manuscript_outputs_when_workdir_is_available():
    bib_path, audit_path = bib.PAPER_DIR / bib.BIB_PATH, bib.PAPER_DIR / bib.AUDIT_PATH
    if not bib_path.exists() and not audit_path.exists():
        return
    summary = bib.verify_saved(bib_path, audit_path)
    assert summary["verified_entries"] >= 35
    assert summary["recent_marine_control_2023_to_2026"] >= 12
    compile_log = (bib.PAPER_DIR / bib.LOG_PATH).read_text(encoding="utf-8")
    assert f"Bibliography SHA-256: {sha256(bib_path.read_bytes()).hexdigest()}" in compile_log
    assert f"PDF: True; bibliography items: {summary['verified_entries']}" in compile_log
    assert "BibTeX/LaTeX errors: 0; undefined citations: 0; missing field warnings: 0" in compile_log
