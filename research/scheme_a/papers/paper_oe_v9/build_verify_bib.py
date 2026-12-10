"""Merge the verified v8 bibliography and sealed Option B Crossref receipts offline."""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import unquote

from .style import PACKAGE_DIR, PAPER_DIR, checked_bytes, require

RECEIPT_DIR = PACKAGE_DIR / "bibliography"
RECEIPT_HASHES = {
    "v8_audit.json": "44a721d54b4866676d8e993cdb21bd1a41c76ee4be5208723bfb1cf25d52b1fe",
    "v8_verified.bib": "1fc48cbfd14c7fd11811bf4b9d969ee65d049d95ce1670bca88b8df7d6ee95aa",
    "option_b_crossref.json": "22108ae07bc290a56640a08468f984b8002aaae1453555de498235d573e8c59f",
}
ENTRY = re.compile(r"^@([a-z]+)\{([^,\n]+),\n.*?^\}", re.M | re.S)
DOI_FIELD = re.compile(r"^\s+doi\s*=\s*\{([^{}]+)\}", re.M | re.I)
URL_FIELD = re.compile(r"^([ \t]+url[ \t]*=[ \t]*\{)([^{}\n]*)(\})", re.M | re.I)
SCOPE_EXCLUSIONS = {
    "khalil2014highgain": "Retained the disturbance-estimation installment of the two Khalil observer "
                          "receipts and all four additional Ocean Engineering articles within the 50-entry cap.",
}


def normalize_doi(doi: str) -> str:
    return re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", unquote(doi).strip().lower())


def _latex_text(value: str) -> str:
    chars = {"&": r"\&", "%": r"\%", "_": r"\_", "#": r"\#", "$": r"\$",
             "{": r"\{", "}": r"\}", "‐": "-", "‑": "-", "–": "--", "—": "---"}
    cleaned = " ".join(html.unescape(value).split())
    return "".join(chars.get(char, char) for char in cleaned)


def _crossref_entry(key: str, receipt: dict) -> tuple[str, dict]:
    work = receipt["metadata"]
    doi = normalize_doi(work["DOI"])
    require(receipt["http_status"] == 200 and receipt["crossref_status"] == "ok"
            and normalize_doi(receipt["endpoint"].split("/works/", 1)[1]) == doi
            and work["type"] == "journal-article", f"Invalid Crossref receipt: {key}")
    year = (work.get("published-print") or work["published"])["date-parts"][0][0]
    journal = work["container-title"][0]
    authors = [f"{p['family']}, {p['given']}" if p.get("given") else p["family"] for p in work["author"]]
    fields = {
        "author": _latex_text(" and ".join(authors)), "title": "{" + _latex_text(work["title"][0]) + "}",
        "year": str(year), "journal": _latex_text(journal), "volume": work["volume"],
        "pages": re.sub(r"[-–]+", "--", work.get("page") or work["article-number"]), "doi": doi,
    }
    if work.get("issue"):
        fields["number"] = work["issue"]
    require(all(fields.values()), f"Incomplete Crossref metadata: {key}")
    block = "\n".join((f"@article{{{key},",
                       ",\n".join(f"  {field:<13} = {{{value}}}" for field, value in fields.items()), "}"))
    entry = {"key": key, "status": "verified", "doi": doi, "source": "option_b_crossref",
             "recent_marine": journal == "Ocean Engineering" and 2023 <= year <= 2026,
             "receipts": [receipt]}
    return block, entry


def render_bibliography() -> tuple[str, dict]:
    v8 = json.loads(checked_bytes(RECEIPT_DIR / "v8_audit.json", RECEIPT_HASHES["v8_audit.json"]))
    bib = checked_bytes(RECEIPT_DIR / "v8_verified.bib", v8["bibliography_sha256"]).decode("utf-8")
    archive = json.loads(checked_bytes(RECEIPT_DIR / "option_b_crossref.json",
                                      RECEIPT_HASHES["option_b_crossref.json"]))
    audit_by_key = {entry["key"]: entry for entry in v8["entries"]}
    blocks, entries, skipped = {}, [], []
    doi_keys = {}
    for match in ENTRY.finditer(bib):
        key = match[2]
        entry = audit_by_key[key]
        require(key not in blocks and entry["status"] == "verified" and entry["receipts"]
                and all(200 <= receipt["http_status"] < 300 for receipt in entry["receipts"]),
                f"Invalid v8 receipt bundle entry: {key}")
        doi_match = DOI_FIELD.search(match[0])
        doi = normalize_doi(doi_match[1]) if doi_match else None
        receipt_dois = {normalize_doi(value) for receipt in entry["receipts"]
                        for field in ("DOI", "doi") if (value := receipt["metadata"].get(field))}
        if doi:
            require(doi not in doi_keys and doi in receipt_dois, f"Duplicate or unsupported v8 DOI: {key}")
            doi_keys[doi] = key
        blocks[key] = match[0]
        entries.append({**entry, "source": "v8_verified", "doi": doi})
    require(set(blocks) == set(audit_by_key) and len(blocks) == v8["summary"]["verified_entries"]
            and len(doi_keys) == v8["summary"]["verified_dois"], "v8 audit and bibliography disagree")

    for key, receipt in archive["receipts"].items():
        block, entry = _crossref_entry(key, receipt)
        doi = entry["doi"]
        if doi in doi_keys:
            skipped.append({"key": key, "doi": doi, "duplicate_of": doi_keys[doi]})
        elif key in SCOPE_EXCLUSIONS:
            skipped.append({"key": key, "doi": doi, "reason": SCOPE_EXCLUSIONS[key]})
        else:
            require(key not in blocks, f"Conflicting citation key: {key}")
            doi_keys[doi] = key
            blocks[key] = block
            entries.append(entry)
    require(44 <= len(entries) <= 50, "The merged bibliography must contain 44–50 verified entries")
    text = "% Generated from the v8 audit and the sealed Option B Crossref receipts.\n\n"
    text += "\n\n".join(blocks.values()) + "\n"
    # BibTeX passes these fields to \url, which prints backslashes literally.
    text = URL_FIELD.sub(lambda match: match[1] + match[2].replace(r"\_", "_") + match[3], text)
    audit = {
        "schema": "paper-oe-v9-bibliography-v1",
        "bibliography_sha256": hashlib.sha256(text.encode()).hexdigest(),
        "summary": {"verified_entries": len(entries), "verified_dois": len(doi_keys),
                    "duplicate_dois": len([e for e in entries if e["doi"]]) - len(doi_keys),
                    "recent_marine_control_2023_to_2026": sum(e["recent_marine"] for e in entries)},
        "source_sha256": RECEIPT_HASHES,
        "option_b_archive_commit": archive["archive_commit"], "skipped_option_b": skipped, "entries": entries,
    }
    return text, audit


def build_bibliography(paper_dir: Path = PAPER_DIR, *, compile_check: bool = False) -> dict:
    bibliography, audit = render_bibliography()
    audit_dir, manuscript = paper_dir / "audit", paper_dir / "manuscript"
    audit_dir.mkdir(parents=True, exist_ok=True)
    manuscript.mkdir(parents=True, exist_ok=True)
    if compile_check:
        from .verify_latex import compile_citations, passed

        with TemporaryDirectory(prefix="bib-", dir=audit_dir) as temp:
            check, log = compile_citations(Path(temp), "review", bibliography,
                                           tuple(e["key"] for e in audit["entries"]))
        (audit_dir / "bibliography_compile.log").write_text(log, encoding="utf-8")
        require(passed(check), f"Bibliography smoke failed. See {audit_dir / 'bibliography_compile.log'}")
        audit["tectonic_smoke"] = check

    (manuscript / "references.bib").write_text(bibliography, encoding="utf-8")
    (audit_dir / "bibliography_audit.json").write_text(
        json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return audit


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true", help="Use the saved receipts (the default).")
    parser.add_argument("--compile", action="store_true", help="Run the cached Tectonic citation smoke check.")
    args = parser.parse_args()
    audit = build_bibliography(compile_check=args.compile)
    print(json.dumps(audit["summary"], ensure_ascii=False))
    if args.compile:
        print(f"Tectonic elsarticle-harv smoke: {audit['tectonic_smoke']['cited_keys']} citation keys checked")


if __name__ == "__main__":
    main()
