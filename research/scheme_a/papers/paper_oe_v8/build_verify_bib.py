"""Build WP-P3 references from live sources or validate them from saved receipts."""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
from html import unescape
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import time
import unicodedata
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen
from xml.etree import ElementTree

if __package__:
    from .style import PAPER_DIR, TECTONIC
else:
    from style import PAPER_DIR, TECTONIC

CROSSREF = "https://api.crossref.org/works"
ARXIV = "https://export.arxiv.org/api/query"
PMLR = "https://proceedings.mlr.press/v5/titsias09a.html"
NEURIPS = (
    "https://proceedings.neurips.cc/paper_files/paper/2020/hash/"
    "2be5f9c2e3620eb73c2972d7552b6cb5-Abstract.html"
)
ICLR = "https://iclr.cc/virtual/2022/poster/6798"
RAWLINGS = "https://nobhillpublishing.com/mpc/index-mpc.html"
WILEY = (
    "https://www.wiley.com/en-us/Handbook+of+Marine+Craft+Hydrodynamics+and+"
    "Motion+Control%2C+2nd+Edition-p-9781119575054"
)
GPML = "https://gaussianprocess.org/gpml/chapters/"
PPO_DOI_URL = "https://api.openalex.org/works/https://doi.org/10.48550/arXiv.1707.06347"
RECENT = "from-pub-date:2023-01-01,until-pub-date:2026-12-31,type:journal-article"
OE = "Ocean Engineering"
BIB_PATH = Path("manuscript/references.bib")
AUDIT_PATH = Path("audit/bibliography_audit.json")
LOG_PATH = Path("audit/wp_p3_bib_compile.log")
FROZEN_DIR = Path(__file__).parent / "bibliography"
PILLARS = (
    "usv_modeling_and_los",
    "disturbance_observers_and_nmpc",
    "real_time_nmpc_and_mpcc",
    "gaussian_processes_and_learning_mpc",
    "reinforcement_learning_and_mpc",
    "energy_ros2_and_statistics",
)


@dataclass(frozen=True)
class Work:
    """Curated identity and selection criteria; metadata comes from receipts."""

    key: str
    title_hint: str
    doi: str = ""
    query: str = ""
    recent_marine: bool = False
    ocean_engineering: bool = False


WORKS = (
    (
        Work("fossen2021", "Handbook of Marine Craft", "10.1002/9781119575016"),
        Work("caharija2016", "Integral Line-of-Sight Guidance",
             "10.1109/tcst.2015.2504838", "Caharija Integral Line-of-Sight Guidance and Control"),
        Work("lekkas2014", "Integral LOS Path Following for Curved Paths",
             "10.1109/tcst.2014.2306774", "Lekkas Fossen Integral LOS Path Following for Curved Paths"),
        Work("wang2023ilos", "Vector field-based integral LOS",
             "10.1016/j.oceaneng.2023.115462", "Vector field based integral LOS unmanned surface vehicle", True, True),
        Work("li2024ftilos", "FTILOS-based self-triggered adaptive neural path following",
             "10.1016/j.oceaneng.2024.116947", "FTILOS self triggered underactuated unmanned surface vehicles", True, True),
        Work("dong2025los", "Line-of-sight guidance law design",
             "10.1016/j.oceaneng.2025.123015", "Line of sight guidance law design USVs sideslip angle compensation", True, True),
    ),
    (
        Work("han2009", "From PID to Active Disturbance Rejection Control",
             "10.1109/tie.2008.2011621", "Han From PID to Active Disturbance Rejection Control"),
        Work("chen2016dob", "Disturbance-Observer-Based Control and Related Methods", "10.1109/tie.2015.2478397"),
        Work("qin2023fxeso", "FXESO based FNMPC path following control",
             "10.1016/j.oceaneng.2023.114855", recent_marine=True, ocean_engineering=True),
        Work("wang2025efnmpc", "Parametric dynamic modeling-based robust nonlinear model predictive control",
             "10.1016/j.oceaneng.2025.121074", "Parametric dynamic modeling robust nonlinear model predictive control unmanned surface vehicle", True, True),
        Work("feng2025ddrmpc", "Event-triggered distributed disturbance rejection model predictive control",
             "10.1016/j.oceaneng.2025.120949", "Event triggered distributed disturbance rejection model predictive control unmanned surface vehicles", True, True),
        Work("guo2026disturbance", "predefined-time disturbance observer based trajectory tracking",
             "10.1016/j.oceaneng.2026.126863", "predefined time disturbance observer trajectory tracking unmanned surface vehicles complex disturbances", True, True),
        Work("liu2026waypoint", "Data-driven waypoint tracking for USVs using adaptive state-weighted NMPC",
             "10.1016/j.oceaneng.2026.124744", "Data driven waypoint tracking USVs adaptive state weighted NMPC", True, True),
    ),
    (
        Work("diehl2005rti", "Real-Time Iteration Scheme for Nonlinear Optimization",
             "10.1137/s0363012902400713", "Diehl A Real-Time Iteration Scheme for Nonlinear Optimization in Optimal Feedback Control"),
        Work("verschueren2022acados", "acados a modular open-source framework", "10.1007/s12532-021-00208-8"),
        Work("andersson2019casadi", "CasADi a software framework", "10.1007/s12532-018-0139-4"),
        Work("lam2010mpcc", "Model predictive contouring control", "10.1109/cdc.2010.5717042"),
        Work("liniger2015racing", "Optimization-based autonomous racing", "10.1002/oca.2123"),
        Work("rawlings2020mpc", "Model Predictive Control Theory Computation and Design"),
    ),
    (
        Work("rasmussen2006gpml", "Gaussian Processes for Machine Learning", "10.7551/mitpress/3206.001.0001"),
        Work("titsias2009sparsegp", "Variational Learning of Inducing Variables in Sparse Gaussian Processes"),
        Work("hewing2020cautious", "Cautious Model Predictive Control Using Gaussian Process Regression",
             "10.1109/tcst.2019.2949757"),
        Work("kabzan2019racing", "Learning-Based Model Predictive Control for Autonomous Racing",
             "10.1109/lra.2019.2926677", "Kabzan Learning-Based Model Predictive Control for Autonomous Racing"),
        Work("torrente2021quadrotors", "Data-Driven MPC for Quadrotors", "10.1109/lra.2021.3061307"),
        Work("ding2024gpr", "Nonparametric modeling of a high-speed USV",
             "10.1016/j.oceaneng.2024.117528", recent_marine=True, ocean_engineering=True),
        Work("xu2023gpmc", "Data-driven model predictive control for ships with Gaussian process",
             "10.1016/j.oceaneng.2022.113420", "Data-driven model predictive control for ships with Gaussian process", True, True),
        Work("wu2025gpmpc", "High-precision model predictive control and experiment",
             "10.1177/09596518251322245", "High precision model predictive control experiment unmanned surface vehicle Gaussian process based error model", True),
        Work("kim2025sparsegp", "Data-driven stochastic nonlinear model predictive control for 6 DOF underwater vehicle",
             "10.1016/j.oceaneng.2024.120067", "Data driven stochastic nonlinear model predictive control 6 DOF underwater vehicle disturbance uncertainty", True, True),
    ),
    (
        Work("schulman2017ppo", "Proximal Policy Optimization Algorithms"),
        Work("vanderpol2020mdp", "MDP Homomorphic Networks Group Symmetries in Reinforcement Learning"),
        Work("wang2022equivariant", "SO 2 Equivariant Reinforcement Learning"),
        Work("gros2020nmpc", "Data-Driven Economic NMPC Using Reinforcement Learning",
             "10.1109/tac.2019.2913768", "Gros Zanon Data-Driven Economic NMPC Using Reinforcement Learning"),
        Work("fan2024td3", "Path-Following Control of Unmanned Underwater Vehicle",
             "10.1109/tcst.2024.3377876", recent_marine=True),
        Work("collado2024asv", "Adaptive sliding mode control with nonlinear MPC",
             "10.1016/j.oceaneng.2024.118998", recent_marine=True, ocean_engineering=True),
        Work("zheng2024hybrid", "Hybrid Physics-Learning Model Based Predictive Control",
             "10.1109/tits.2024.3374796", "Zheng Hybrid Physics-Learning Model Based Predictive Control for Trajectory Tracking of Unmanned Surface Vehicles", True),
    ),
    (
        Work("wu2025energy", "Energy-efficient tracking control of unmanned surface vehicles",
             "10.1016/j.oceaneng.2025.122233", recent_marine=True, ocean_engineering=True),
        Work("luo2024energy", "energy-efficient path planning method for unmanned surface vehicle",
             "10.1016/j.oceaneng.2024.117544", "energy efficient path planning unmanned surface vehicle time variant maritime environment", True, True),
        Work("qi2025thrust", "Robust sliding mode model predictive control and thrust allocation",
             "10.1016/j.oceaneng.2025.121280", "thrust allocation autonomous berthing water jet propulsion unmanned surface vehicles", True, True),
        Work("gao2026energy", "Real-time energy management for hybrid USVs",
             "10.1016/j.oceaneng.2026.127867", "real time energy management hybrid USVs sea state forecasting physics informed deep learning", True, True),
        Work("macenski2022ros2", "Robot Operating System 2", "10.1126/scirobotics.abm6074"),
        Work("wilcoxon1945", "Individual Comparisons by Ranking Methods", "10.2307/3001968"),
        Work("efron1993bootstrap", "An Introduction to the Bootstrap", "10.1007/978-1-4899-4541-9",
             "Efron Tibshirani An Introduction to the Bootstrap"),
    ),
)
CATALOG = {work.key: (pillar, work) for pillar, works in zip(PILLARS, WORKS, strict=True) for work in works}

CROSSREF_FIELDS = (
    "DOI", "type", "title", "author", "container-title", "publisher", "publisher-location",
    "published-print", "published", "published-online", "issued", "volume", "issue",
    "page", "article-number", "ISBN", "edition-number", "update-to",
)
REQUIRED = {
    "article": {"author", "title", "journal", "year", "volume", "pages", "doi"},
    "book": {"author", "title", "publisher", "year", "isbn"},
    "inproceedings": {"author", "title", "booktitle", "year", "pages"},
    "misc": {"author", "title", "year"},
}
FIELD_ORDER = (
    "author", "title", "journal", "booktitle", "howpublished", "year", "volume", "number", "pages",
    "series", "publisher", "address", "edition", "isbn", "archiveprefix", "eprint", "doi", "url",
)
NOTES = {
    "fossen2021": "Wiley identifies this ISBN as the second edition; Crossref deposits edition-number 1.",
    "lekkas2014": "Crossref identifies IEEE Transactions on Control Systems Technology as the venue.",
    "rasmussen2006gpml": "The bibliography cites the MIT Press 2006 copyright/print edition and print ISBN. Crossref supplies the DOI for the same work and records its 2005 release date.",
    "rawlings2020mpc": "Nob Hill's recommended 2020 second-edition paperback citation uses the ISBN assigned to the 2020–2023 printing.",
    "schulman2017ppo": "arXiv supplies the preprint identity; OpenAlex confirms the DOI for that arXiv record.",
    "wang2022equivariant": "ICLR supplies the conference metadata without proceedings pagination. An unpaginated misc entry retains the venue without triggering the Elsevier style's proceedings-page warning. The arXiv record corroborates the identity.",
    "wilcoxon1945": "Crossref supplies the first page only. The JSTOR issue contents show the full range (https://www.jstor.org/stable/i350470).",
    "efron1993bootstrap": "Crossref lists both a 1994 CRC record and a 1993 Springer record. The bibliography cites the 1993 record.",
}


def require(condition: bool, reason: str) -> None:
    if not condition:
        raise ValueError(reason)


def fetch(source: str, url: str) -> tuple[bytes, dict]:
    """Retry transient HTTP/TLS failures using the default certificate verification."""
    for attempt in range(3):
        try:
            request = Request(url, headers={"User-Agent": "WP-P3 bibliography verifier/1.0"})
            with urlopen(request, timeout=18) as response:
                body = response.read()
                return body, {
                    "source": source,
                    "request_url": url,
                    "response_url": response.geturl(),
                    "http_status": response.status,
                    "retrieved_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "response_sha256": hashlib.sha256(body).hexdigest(),
                }
        except (URLError, TimeoutError) as error:
            if attempt == 2 or (isinstance(error, HTTPError) and error.code not in {429, 500, 502, 503, 504}):
                raise
            time.sleep(2 ** attempt)
    raise RuntimeError("Unreachable retry state")


class CitationMeta(HTMLParser):
    """Extract publisher citation and Open Graph metadata."""

    def __init__(self, html: str):
        super().__init__()
        self.data: dict[str, list[str]] = {}
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        if tag == "meta":
            attributes = dict(attrs)
            label = attributes.get("property") or attributes.get("name", "")
            if label.startswith(("citation_", "og:")) and attributes.get("content"):
                self.data.setdefault(label, []).append(attributes["content"])


def snippet(pattern: str, text: str) -> str:
    match = re.search(pattern, text, flags=re.IGNORECASE | re.DOTALL)
    require(match is not None, f"Missing source metadata matching {pattern}")
    return match[1]


def survey_url(work: Work) -> str:
    params = {"query.bibliographic": work.query, "rows": 8}
    if work.recent_marine:
        params["filter"] = f"{RECENT},issn:0029-8018" if work.ocean_engineering else RECENT
    return f"{CROSSREF}?{urlencode(params)}"


def source_requests(work: Work) -> dict[str, str]:
    requests = {}
    if work.query:
        requests["crossref_search"] = survey_url(work)
    if work.doi:
        requests["crossref"] = f"{CROSSREF}/{quote(work.doi, safe='/')}"
    requests.update({
        "fossen2021": {"wiley": WILEY},
        "rasmussen2006gpml": {"gpml_book": GPML},
        "rawlings2020mpc": {"nob_hill": RAWLINGS},
        "titsias2009sparsegp": {"pmlr": PMLR},
        "vanderpol2020mdp": {"neurips": NEURIPS},
        "schulman2017ppo": {"arxiv": f"{ARXIV}?id_list=1707.06347", "openalex": PPO_DOI_URL},
        "wang2022equivariant": {"iclr": ICLR, "arxiv": f"{ARXIV}?id_list=2203.04439"},
    }.get(work.key, {}))
    return requests


def extract_snapshot(source: str, body: bytes) -> dict:
    text = body.decode("utf-8")
    if source == "crossref_search":
        return {"candidates": [
            {"doi": item["DOI"], "title": item.get("title", [""])[0]}
            for item in json.loads(text)["message"]["items"]
        ]}
    if source == "crossref":
        item = json.loads(text)["message"]
        metadata = {name: item[name] for name in CROSSREF_FIELDS if item.get(name)}
        metadata["author"] = [
            {name: author[name] for name in ("family", "given", "name") if author.get(name)}
            for author in item["author"]
        ]
        return metadata
    if source == "openalex":
        work = json.loads(text)
        return {name: work[name] for name in ("id", "doi", "title", "publication_year")}
    if source == "arxiv":
        ns = {"a": "http://www.w3.org/2005/Atom"}
        entry, = ElementTree.fromstring(text).findall("a:entry", ns)
        return {
            **{key: entry.findtext(f"a:{key}", namespaces=ns) for key in ("id", "title", "published")},
            "authors": [name.text for name in entry.findall("a:author/a:name", ns)],
        }
    if source == "gpml_book":
        return {"credit": snippet(r"(MIT Press, \d{4}\. ISBN-10 [\dX-]+, ISBN-13 [\d-]+\.)", text)}
    if source == "iclr":
        data = json.loads(snippet(r'<script type="application/ld\+json">(.*?)</script>', text))
        return {name: data[name] for name in ("name", "creditText", "author", "datePublished")}
    if source == "pmlr":
        citation = snippet(r'<code[^>]+id="bibtex">(.*?)</code>', text)
        return {key: snippet(rf"\n\s*{key}\s*=\s*\{{([^{{}}\n]+)\}}", citation)
                for key in ("author", "title", "year", "booktitle", "volume", "pages", "series", "publisher")}
    metadata = CitationMeta(text).data
    if source == "wiley":
        return {"og:title": metadata["og:title"]}
    metadata = {name: values for name, values in metadata.items() if name.startswith("citation_")}
    if source == "nob_hill":
        heading = unescape(snippet(r"<h2>(\d+(?:st|nd|rd|th) Edition\s+.+?)</h2>", text))
        metadata["edition"] = [snippet(r"(\d+(?:st|nd|rd|th)) Edition", heading)]
        metadata["paperback_isbn"] = [snippet(r"ISBN\s+([\d-]+)\s*\(2020(?:&ndash;|–|-)2023\)", text)]
    require(source in {"nob_hill", "neurips"}, f"Unsupported source {source}")
    return metadata


def publication_year(item: dict) -> str:
    for field in ("published-print", "published", "published-online", "issued"):
        if field in item:
            return str(item[field]["date-parts"][0][0])
    raise ValueError(f"No publication date for {item['DOI']}")


def crossref_fields(item: dict) -> tuple[str, dict[str, str]]:
    kind = {"journal-article": "article", "proceedings-article": "inproceedings",
            "book": "book", "monograph": "book"}[item["type"]]
    authors = []
    for author in item["author"]:
        if "given" in author:
            authors.append(f"{author['family']}, {author['given']}")
        else:
            authors.append(author.get("family") or author["name"])
    fields = {
        "author": " and ".join(authors), "title": item["title"][0],
        "year": publication_year(item), "doi": item["DOI"].lower(),
    }
    if kind == "book":
        fields["publisher"] = item["publisher"]
        fields["isbn"] = item["ISBN"][0]
        if "publisher-location" in item:
            fields["address"] = item["publisher-location"]
    else:
        container = "journal" if kind == "article" else "booktitle"
        fields[container] = item["container-title"][0]
        for target, original in (("volume", "volume"), ("number", "issue"), ("pages", "page")):
            if original in item:
                fields[target] = item[original]
        if "pages" not in fields and "article-number" in item:
            fields["pages"] = item["article-number"]
    return kind, fields


def normalize(value: str) -> str:
    return " ".join(re.findall(r"\w+", unicodedata.normalize("NFKC", value).casefold()))


def so2_title(title: str) -> str:
    return re.sub(r"\$\\+mathrm\{SO\}\(2\)\$", "SO(2)", title)


def derive_entry(work: Work, sources: dict[str, dict]) -> tuple[str, dict[str, str]]:
    if work.doi:
        item = sources["crossref"]
        kind, fields = crossref_fields(item)
        require(fields["doi"] == work.doi, f"{work.key}: DOI mismatch")
        require(not item.get("update-to"), f"{work.key}: Crossref identifies this work as an update")
        if work.query:
            candidates = sources["crossref_search"]["candidates"]
            require(any(row["doi"].lower() == work.doi for row in candidates),
                    f"{work.key}: selected DOI missing from live Crossref search")
        if work.key == "fossen2021":
            publisher_title = sources["wiley"]["og:title"][0]
            fields["edition"] = snippet(r"(2nd)\s+Edition", publisher_title)
            require(normalize(fields["title"]) in normalize(publisher_title), "Wiley title mismatch")
        if work.key == "rasmussen2006gpml":
            credit = sources["gpml_book"]["credit"]
            fields["year"] = snippet(r"MIT Press, (\d{4})", credit)
            fields["isbn"] = snippet(r"ISBN-13 ([\d-]+)", credit)
        return kind, fields
    if work.key == "rawlings2020mpc":
        data = sources["nob_hill"]
        return "book", {
            "author": " and ".join(data["citation_author"]), "title": data["citation_title"][0],
            "publisher": data["citation_publisher"][0], "year": data["citation_publication_date"][0],
            "edition": data["edition"][0], "isbn": data["paperback_isbn"][0], "url": RAWLINGS,
        }
    if work.key == "titsias2009sparsegp":
        return "inproceedings", {**sources["pmlr"], "url": PMLR}
    if work.key == "vanderpol2020mdp":
        data = sources["neurips"]
        return "inproceedings", {
            "author": " and ".join(data["citation_author"]), "title": data["citation_title"][0],
            "booktitle": data["citation_journal_title"][0], "year": data["citation_publication_date"][0],
            "volume": data["citation_volume"][0],
            "pages": f"{data['citation_firstpage'][0]}--{data['citation_lastpage'][0]}", "url": NEURIPS,
        }
    if work.key == "wang2022equivariant":
        data = sources["iclr"]
        names = [author["name"] for author in data["author"]]
        title = so2_title(data["name"])
        require(title == so2_title(sources["arxiv"]["title"]) and names == sources["arxiv"]["authors"],
                "ICLR and arXiv records describe different works")
        venue, year = data["creditText"].split()
        require(year == data["datePublished"][:4], "Inconsistent ICLR publication year")
        return "misc", {
            "author": " and ".join(names), "title": title, "howpublished": venue, "year": year, "url": ICLR,
        }
    require(work.key == "schulman2017ppo", f"Missing source adapter for {work.key}")
    data, openalex = sources["arxiv"], sources["openalex"]
    identifier = snippet(r"/abs/([\d.]+)(?:v\d+)?$", data["id"])
    year = data["published"][:4]
    doi = openalex["doi"].removeprefix("https://doi.org/").lower()
    require(doi == f"10.48550/arxiv.{identifier}" and (
        normalize(data["title"]), int(year)
    ) == (normalize(openalex["title"]), openalex["publication_year"]), "OpenAlex and arXiv records disagree")
    return "misc", {
        "author": " and ".join(data["authors"]), "title": data["title"], "year": year,
        "eprint": identifier, "archiveprefix": "arXiv", "doi": doi,
    }


def collect_receipts() -> list[dict]:
    entries = []
    for key, (pillar, work) in CATALOG.items():
        print(f"Verifying {key}", flush=True)
        receipts = []
        for source, url in source_requests(work).items():
            try:
                body, receipt = fetch(source, url)
                receipts.append({**receipt, "metadata": extract_snapshot(source, body)})
            except (URLError, ValueError, KeyError, TimeoutError) as error:
                raise ValueError(f"{key}: {source} verification failed: {error}") from error
        entry = {"key": key, "pillar": pillar, "status": "verified", "recent_marine": work.recent_marine,
                 "receipts": receipts}
        if key in NOTES:
            entry["note"] = NOTES[key]
        entries.append(entry)
    return entries


SPECIAL = {
    "\\": r"\textbackslash{}", "{": r"\{", "}": r"\}", "&": r"\&", "%": r"\%",
    "$": r"\$", "#": r"\#", "_": r"\_", "~": r"\textasciitilde{}", "^": r"\textasciicircum{}",
    "‐": "-", "‑": "-", "−": "-", "–": "--", "—": "---", "’": "'", "‘": "'",
    "“": "\u0060\u0060", "”": "''", "ø": r"{\o}", "Ø": r"{\O}", "ß": r"{\ss}",
    "ł": r"{\l}", "Ł": r"{\L}", "æ": r"{\ae}", "œ": r"{\oe}",
}
ACCENTS = {
    "\u0300": "\\\u0060", "\u0301": r"\'", "\u0302": r"\^", "\u0303": r"\~", "\u0304": r"\=",
    "\u0307": r"\.", "\u0308": r"\"", "\u030a": r"\r", "\u030c": r"\v", "\u0327": r"\c",
}
CAPITALS = re.compile(
    r"(?<!\w)(?:SO\(2\)|Robot Operating System 2|acados|CasADi|LiDAR|arXiv|Gaussian|Hermite|Kalman|"
    r"[A-Z][A-Z\d]+[a-z]?|[0-9]+DOF)(?!\w)"
)


def latex(value: str, *, protect: bool = False) -> str:
    value = " ".join(unescape(value).split())
    escaped = []
    for char in unicodedata.normalize("NFC", value):
        if char in SPECIAL or char.isascii():
            escaped.append(SPECIAL.get(char, char))
            continue
        parts = unicodedata.normalize("NFD", char)
        require(len(parts) == 2 and parts[0].isascii() and parts[1] in ACCENTS,
                f"Unmapped LaTeX character {char!r} in {value!r}")
        letter, accent = parts
        letter = r"\i" if letter == "i" else letter
        escaped.append("{" + ACCENTS[accent] + "{" + letter + "}}")
    result = "".join(escaped)
    return CAPITALS.sub(r"{\g<0>}", result) if protect else result


def render_entry(key: str, kind: str, fields: dict[str, str]) -> str:
    values = []
    for name in FIELD_ORDER:
        if name not in fields:
            continue
        value = fields[name]
        if name == "pages":
            value = re.sub(r"(?<=\d)[-–—](?=\d)", "--", value)
        value = latex(value, protect=name in {
            "title", "journal", "booktitle", "howpublished", "publisher", "series", "archiveprefix",
        })
        values.append(f"  {name:<13} = {{{value}}}")
    return f"@{kind}{{{key},\n" + ",\n".join(values) + "\n}\n"


def check_receipts(work: Work, receipts: list[dict]) -> dict[str, dict]:
    expected = source_requests(work)
    actual = {receipt["source"]: receipt for receipt in receipts}
    require(len(actual) == len(receipts) and set(actual) == set(expected),
            f"{work.key}: missing or duplicate source receipt")
    for source, url in expected.items():
        item = actual[source]
        require(item["request_url"] == url and item["response_url"].startswith("https://")
                and item["http_status"] == 200, f"{work.key}: invalid {source} endpoint or status")
        require(bool(re.fullmatch(r"[0-9a-f]{64}", item["response_sha256"])), f"{work.key}: invalid response digest")
        stamp = datetime.fromisoformat(item["retrieved_at_utc"])
        require(stamp.utcoffset() == timezone.utc.utcoffset(stamp), f"{work.key}: receipt timestamp is not UTC")
    return {source: receipt["metadata"] for source, receipt in actual.items()}


def render_audited_entries(entries: list[dict]) -> tuple[str, dict]:
    keys = [entry["key"] for entry in entries]
    require(len(keys) == len(set(keys)) and set(keys) == set(CATALOG), "Missing, duplicate, or unexpected citation keys")
    rendered, dois, recent = [], set(), 0
    counts = Counter()
    for entry in entries:
        key = entry["key"]
        pillar, work = CATALOG[key]
        require((entry["pillar"], entry["recent_marine"], entry["status"]) == (pillar, work.recent_marine, "verified"),
                f"{key}: inconsistent audit classification")
        kind, fields = derive_entry(work, check_receipts(work, entry["receipts"]))
        require(normalize(work.title_hint) in normalize(fields["title"]), f"{key}: title identity mismatch")
        require(all(fields.get(name) for name in REQUIRED[kind]), f"{key}: missing required {kind} field")
        if "doi" in fields:
            doi = fields["doi"]
            require(re.fullmatch(r"10\.\d{4,9}/\S+", doi) is not None and doi not in dois, f"{key}: invalid or duplicate DOI")
            dois.add(doi)
        if work.ocean_engineering:
            require(fields["journal"] == OE, f"{key}: expected {OE}")
        if work.recent_marine:
            require(2023 <= int(fields["year"]) <= 2026, f"{key}: outside the recent marine/control window")
            recent += 1
        counts[pillar] += 1
        rendered.append(render_entry(key, kind, fields))
    require(38 <= len(rendered) <= 44 and recent >= 12 and set(counts) == set(PILLARS),
            "Bibliography does not meet the total, recent marine/control, or pillar targets")
    summary = {"verified_entries": len(rendered), "verified_dois": len(dois),
               "recent_marine_control_2023_to_2026": recent, "entries_by_pillar": dict(counts)}
    return "% Generated by build_verify_bib.py from the WP-P3 verification receipts.\n\n" + "\n".join(rendered), summary


def verify_saved(bib_path: Path, audit_path: Path) -> dict:
    audit = json.loads(audit_path.read_text(encoding="utf-8"))
    require(audit["schema_version"] == 1, "Unsupported bibliography audit version")
    bib, summary = render_audited_entries(audit["entries"])
    saved = bib_path.read_bytes()
    require(saved == bib.encode("utf-8"), "Bibliography does not reproduce from the audited source metadata")
    require(audit["bibliography_sha256"] == hashlib.sha256(saved).hexdigest(), "Bibliography digest mismatch")
    require(audit["summary"] == summary, "Incorrect bibliography summary")
    return summary


def write_bibliography(paper_dir: Path) -> dict:
    entries = collect_receipts()
    bib, summary = render_audited_entries(entries)
    data = {"schema_version": 1, "bibliography_sha256": hashlib.sha256(bib.encode("utf-8")).hexdigest(),
            "summary": summary, "entries": entries}
    bib_path, audit_path = paper_dir / BIB_PATH, paper_dir / AUDIT_PATH
    for path in (bib_path, audit_path):
        path.parent.mkdir(parents=True, exist_ok=True)
    bib_path.write_text(bib, encoding="utf-8")
    audit_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return verify_saved(bib_path, audit_path)


def compile_bibliography(paper_dir: Path, *, offline: bool) -> None:
    with TemporaryDirectory(prefix="wp_p3_bib_", dir=paper_dir / "audit") as directory:
        root = Path(directory)
        bibliography = (paper_dir / BIB_PATH).read_bytes()
        (root / "references.bib").write_bytes(bibliography)
        (root / "wp_p3_bib.tex").write_text(r"""\documentclass[review,12pt,authoryear]{elsarticle}
\usepackage{xurl}
\begin{document}
\citet{fossen2021} and \citep{wang2022equivariant}.
\raggedright
\nocite{*}
\bibliographystyle{elsarticle-harv}
\bibliography{references}
\end{document}
""", encoding="utf-8")
        command = [str(TECTONIC), "--keep-logs", "--keep-intermediates", "--untrusted"]
        if offline:
            command.append("--only-cached")
        result = subprocess.run(
            [*command, "wp_p3_bib.tex"], cwd=root, check=False, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=180,
            env={**os.environ, "TECTONIC_CACHE_DIR": str(PAPER_DIR / "audit/tectonic-cache")},
        )
        raw = "\n".join((root / name).read_text(encoding="utf-8", errors="replace")
                        for name in ("wp_p3_bib.log", "wp_p3_bib.blg") if (root / name).is_file())
        bbl = root / "wp_p3_bib.bbl"
        keys = re.findall(r"\\bibitem(?:\[[\s\S]*?\])?\s*\{([^{}]+)\}", bbl.read_text(encoding="utf-8")) if bbl.is_file() else []
        report = result.stdout + "\n" + raw
        errors = re.findall(r"^(?:error:|!)\s*.+|^.*\bBibTeX errors?\b.*$", report, re.M | re.I)
        undefined = re.findall(r"^(?:.*citation.*undefined|.*undefined citations.*|.*didn't find a database entry).*$",
                               raw, re.M | re.I)
        missing = re.findall(r"^.*(?:empty \w+ in |missing field|missing a field).*$", report, re.M | re.I)
        pdf = (root / "wp_p3_bib.pdf").is_file()
        summary = (f"Bibliography SHA-256: {hashlib.sha256(bibliography).hexdigest()}\n"
                   f"Exit code: {result.returncode}; PDF: {pdf}; bibliography items: {len(keys)}\n"
                   f"BibTeX/LaTeX errors: {len(errors)}; undefined citations: {len(undefined)}; "
                   f"missing field warnings: {len(missing)}\n")
        version = subprocess.check_output([str(TECTONIC), "--version"], text=True)
        (paper_dir / LOG_PATH).write_text(version + summary + "\n" + report, encoding="utf-8")
        require(result.returncode == 0 and pdf and Counter(keys) == Counter(CATALOG.keys())
                and not (errors or undefined or missing), f"Bibliography smoke test failed. See {paper_dir / LOG_PATH}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--paper-dir", type=Path, default=PAPER_DIR)
    parser.add_argument("--offline", action="store_true", help="Read and validate existing files without HTTP requests")
    parser.add_argument("--audit", type=Path, help="Read receipts from this path in offline mode")
    parser.add_argument("--compile", action="store_true", help="Run the elsarticle-harv smoke test with Tectonic")
    args = parser.parse_args(argv)
    if args.audit and not args.offline:
        parser.error("--audit requires --offline")
    if args.offline:
        summary = verify_saved(args.paper_dir / BIB_PATH, args.audit or args.paper_dir / AUDIT_PATH)
    else:
        summary = write_bibliography(args.paper_dir)
    if args.compile:
        compile_bibliography(args.paper_dir, offline=args.offline)
    print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
