"""
Motet - Artifact answers evaluation corpus

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-21

Description:
    Generates the files the artifact answers evaluation uploads: a
    120-page services agreement and a 300-page operations manual (PDFs with
    a text layer), a 40-page employee handbook (DOCX with Heading 1-3 and
    tables), a two-page board memo (PDF), a two-page scanned delivery note
    (image-only PDF), a price list (XLSX, two sheets) and twenty short
    distractor documents. Every file is generated from a fixed seed, so a
    planted fact's page and wording are the same on every run; filler is
    templated prose in each document's own register, with near-miss
    numbers (other caps, other notice periods) so a question cannot be
    answered by the first number that matches its topic.

Dependencies:
    - python-docx: the handbook
    - openpyxl: the price list
    - tests.evaluation.artifact_answers.pdf_writer: text and scanned PDFs

Usage:
    from tests.evaluation.artifact_answers.corpus import build_corpus

    corpus = build_corpus()
    msa = corpus.file("master-services-agreement.pdf")
    fact = corpus.fact("msa_liability_cap")   # file, page, the planted sentence

Notes:
    - ``Fact.page`` is the 1-based PDF page (or DOCX section heading path)
      the sentence sits on; scoring checks citations against it.
    - The corpus is built in memory in a second or two; nothing binary is
      committed.
"""

from __future__ import annotations

import datetime
import io
import random
import re
from dataclasses import dataclass, field
from typing import List, Optional, Sequence, Tuple

from tests.evaluation.artifact_answers.pdf_writer import TextPage, lines_per_page, scanned_pdf, text_pdf, wrap

PDF = "application/pdf"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
MARKDOWN = "text/markdown"
SEED = 20261021
_FIXED_TIME = datetime.datetime(2026, 10, 1, 9, 0, 0)


@dataclass(frozen=True)
class Fact:
    """A sentence planted in one file at a known place."""

    id: str
    filename: str
    text: str
    page: Optional[int] = None
    heading_path: Tuple[str, ...] = ()


@dataclass
class CorpusFile:
    """One generated file with the facts planted in it."""

    filename: str
    content_type: str
    data: bytes
    pages: Optional[int] = None
    facts: List[Fact] = field(default_factory=list)


@dataclass
class Corpus:
    """Every generated file, looked up by name, and every planted fact by id."""

    files: List[CorpusFile]

    def file(self, filename: str) -> CorpusFile:
        for item in self.files:
            if item.filename == filename:
                return item
        raise KeyError(filename)

    def fact(self, fact_id: str) -> Fact:
        for item in self.files:
            for fact in item.facts:
                if fact.id == fact_id:
                    return fact
        raise KeyError(fact_id)

    @property
    def facts(self) -> List[Fact]:
        return [fact for item in self.files for fact in item.facts]


def _fixed_zip(data: bytes) -> bytes:
    """An OOXML package re-written with one fixed timestamp on every entry, so its bytes do not change."""
    import zipfile

    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as source, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as target:
        for info in source.infolist():
            entry = zipfile.ZipInfo(info.filename, date_time=_FIXED_TIME.timetuple()[:6])
            entry.compress_type = zipfile.ZIP_DEFLATED
            body = source.read(info.filename)
            if info.filename == "docProps/core.xml":  # openpyxl stamps the save time over the set one
                body = re.sub(rb"(<dcterms:(?:created|modified)[^>]*>)[^<]*(</dcterms:)",
                              rb"\g<1>" + _FIXED_TIME.strftime("%Y-%m-%dT%H:%M:%SZ").encode() + rb"\g<2>", body)
            target.writestr(entry, body)
    return out.getvalue()


# --- filler -------------------------------------------------------------------------------------------------

_CONTRACT_SUBJECTS = ["the Supplier", "the Customer", "each party", "the receiving party", "the disclosing party",
                      "the Supplier's personnel", "any subcontractor", "the Customer's affiliates"]
_CONTRACT_VERBS = ["shall maintain", "shall promptly notify the other party of", "shall use reasonable efforts to "
                   "preserve", "may request in writing", "shall document and retain", "shall not unreasonably "
                   "withhold", "shall cooperate in good faith regarding", "remains responsible for"]
_CONTRACT_OBJECTS = ["records of the Services performed", "any change to the Service Description",
                     "the security controls described in Schedule 4", "invoices issued under this Agreement",
                     "the confidentiality of Customer Data", "approvals required by the change procedure",
                     "the continuity of critical operations", "reports requested by the governance board",
                     "the escalation contacts listed in Schedule 2", "the acceptance criteria for each deliverable"]
_CONTRACT_TAILS = ["within ten (10) Business Days", "in accordance with Good Industry Practice",
                   "subject to clause 3.2", "unless the parties agree otherwise in writing",
                   "for the duration of the Term", "at its own cost", "as reasonably required by the Customer",
                   "except as set out in the applicable Statement of Work"]

_MANUAL_SUBJECTS = ["The on-call engineer", "The replication controller", "Each storage node", "The ingest gateway",
                    "The scheduler", "An operator", "The metrics pipeline", "The edge cache"]
_MANUAL_VERBS = ["checks", "rotates", "records", "throttles", "reconciles", "drains", "verifies", "reports"]
_MANUAL_OBJECTS = ["queue depth against the alert threshold", "the TLS certificates on the internal mesh",
                   "the write-ahead log position", "client connections above the soft limit",
                   "partition ownership after a failover", "stale leases older than the grace period",
                   "checksums of compacted segments", "latency percentiles to the dashboard"]
_MANUAL_TAILS = ["every five minutes", "before a planned maintenance window", "when a node rejoins the cluster",
                 "after each deployment", "during the nightly batch", "as part of the weekly review",
                 "once the change ticket is approved", "whenever the health check degrades"]

_HANDBOOK_SUBJECTS = ["Employees", "Your manager", "The People team", "New starters", "Team leads",
                      "Part-time colleagues", "Contractors engaged through an agency", "Everyone"]
_HANDBOOK_VERBS = ["should record", "can request", "are expected to review", "will receive", "must agree",
                   "are encouraged to discuss", "should confirm", "may apply for"]
_HANDBOOK_OBJECTS = ["working hours in the time system", "a meeting about development goals",
                     "the travel booking guidelines", "equipment needed for remote work",
                     "training budget for the year", "flexible working arrangements",
                     "changes to personal details", "the expenses policy before claiming"]
_HANDBOOK_TAILS = ["at least once a quarter", "through the self-service portal", "before the end of the month",
                   "with reasonable notice", "during the first week", "in line with local law",
                   "where the role allows it", "after talking to their manager"]


def _sentence(rng: random.Random, parts: Sequence[Sequence[str]]) -> str:
    text = " ".join(rng.choice(options) for options in parts)
    return text[0].upper() + text[1:] + "."


def _paragraph(rng: random.Random, parts: Sequence[Sequence[str]], sentences: int = 4) -> str:
    return " ".join(_sentence(rng, parts) for _ in range(sentences))


_CONTRACT = (_CONTRACT_SUBJECTS, _CONTRACT_VERBS, _CONTRACT_OBJECTS, _CONTRACT_TAILS)
_MANUAL = (_MANUAL_SUBJECTS, _MANUAL_VERBS, _MANUAL_OBJECTS, _MANUAL_TAILS)
_HANDBOOK = (_HANDBOOK_SUBJECTS, _HANDBOOK_VERBS, _HANDBOOK_OBJECTS, _HANDBOOK_TAILS)


# --- paged documents ----------------------------------------------------------------------------------------

class _Layout:
    """Lays blocks onto pages as they are added; a paragraph never splits across pages."""

    def __init__(self) -> None:
        self.capacity = lines_per_page()
        self.pages: List[TextPage] = [TextPage()]
        self.used = 0

    @staticmethod
    def _lines(kind: str, text: str) -> List[str]:
        return [text] if kind == "h" else wrap(text)

    def _need(self, kind: str, text: str) -> int:
        return len(self._lines(kind, text)) + (1 if kind == "h" else 0)

    def fits(self, kind: str, text: str) -> bool:
        return self.used + self._need(kind, text) <= self.capacity

    def add(self, kind: str, text: str) -> int:
        """Add a block; return the 1-based page it landed on."""
        if not self.fits(kind, text):
            self.pages.append(TextPage())
            self.used = 0
        for line in self._lines(kind, text):
            self.pages[-1].lines.append((kind, line))
        self.used += self._need(kind, text)
        return len(self.pages)


def _paged_pdf(filename: str, title: str, total_pages: int, planted: Sequence[Tuple[int, str, str, str]],
               register: Sequence[Sequence[str]], rng: random.Random, section_names: Sequence[str]) -> CorpusFile:
    """A PDF of ``total_pages`` with each ``(page, fact_id, heading, sentence)`` planted on its page."""
    layout = _Layout()
    section = 0

    def add_section(name: str, paragraphs: int) -> None:
        nonlocal section
        section += 1
        layout.add("h", f"{section}. {name}")
        for _ in range(paragraphs):
            layout.add("p", _paragraph(rng, register, rng.randint(3, 6)))

    layout.add("h", title)
    facts: List[Fact] = []
    for page, fact_id, fact_heading, sentence in sorted(planted):
        while len(layout.pages) < page:
            add_section(section_names[section % len(section_names)], rng.randint(2, 4))
        section += 1
        heading_page = layout.add("h", f"{section}. {fact_heading}")
        landed = layout.add("p", f"{_paragraph(rng, register, 2)} {sentence} {_paragraph(rng, register, 2)}")
        if heading_page != page or landed != page:
            raise ValueError(f"{fact_id} landed on page {landed}, not {page}")
        facts.append(Fact(id=fact_id, filename=filename, text=sentence, page=page))
    while True:
        paragraph = _paragraph(rng, register, 3)
        if len(layout.pages) == total_pages and not layout.fits("p", paragraph):
            break
        if len(layout.pages) < total_pages and not layout.fits("p", paragraph) and section % 3 == 0:
            add_section(section_names[section % len(section_names)], 1)
            continue
        layout.add("p", paragraph)
    if len(layout.pages) != total_pages:
        raise ValueError(f"{filename} has {len(layout.pages)} pages, not {total_pages}")
    return CorpusFile(filename=filename, content_type=PDF, data=text_pdf(layout.pages), pages=total_pages, facts=facts)


_MSA_SECTIONS = ["Definitions", "Services", "Service Levels", "Charges", "Invoicing", "Governance", "Change Control",
                 "Personnel", "Subcontracting", "Security", "Data Protection", "Audit", "Intellectual Property",
                 "Warranties", "Indemnities", "Insurance", "Confidentiality", "Business Continuity", "Exit",
                 "Dispute Resolution", "Force Majeure", "Notices", "General"]

_MANUAL_SECTIONS = ["Topology", "Deployment", "Capacity", "Alerting", "Runbooks", "Replication", "Storage",
                    "Networking", "Certificates", "Upgrades", "Incident Review", "Access Control", "Backups",
                    "Observability", "Scaling", "Maintenance Windows"]


def _master_services_agreement(rng: random.Random) -> CorpusFile:
    planted = [
        (3, "msa_term", "Term",
         "The initial term of this Agreement is thirty-six (36) months starting on 1 February 2026."),
        (47, "msa_service_credits", "Service Credits",
         "If monthly availability falls below 99.5 percent, the Customer receives a service credit of 7 percent "
         "of that month's charges for each full 0.5 percent below the target, capped at 35 percent."),
        (63, "msa_insurance", "Insurance Cover",
         "The Supplier shall hold professional indemnity insurance of not less than USD 5,000,000 per claim, "
         "evidenced by certificate PO-77-1093-K."),
        (81, "msa_liability_cap", "Limitation of Liability",
         "Except for breach of confidentiality, each party's total liability under this Agreement is limited to "
         "the charges paid in the twelve months before the claim and shall in no case exceed USD 2,400,000."),
        (117, "msa_breach_notice", "Termination for Breach",
         "Either party may terminate this Agreement for material breach that remains unremedied thirty (30) "
         "days after written notice of the breach."),
        (118, "msa_termination_convenience", "Termination for Convenience",
         "Either party may terminate this Agreement for convenience on one hundred and twenty (120) days' "
         "written notice to the other party."),
    ]
    return _paged_pdf("master-services-agreement.pdf", "Master Services Agreement - Northwind Data Services Ltd",
                      120, planted, _CONTRACT, rng, _MSA_SECTIONS)


def _operations_manual(rng: random.Random) -> CorpusFile:
    planted = [
        (212, "manual_backup_retention", "Ledger Backups",
         "Backups of the ledger database are retained for 35 days, and a restore is tested on the first "
         "Tuesday of each quarter."),
        (257, "manual_kx5512", "Replication Error Codes",
         "Error code KX-5512 means a replication slot has fallen more than 2 GB behind; drain the slot with "
         "slotctl drain --force before restarting the follower."),
    ]
    return _paged_pdf("platform-operations-manual.pdf", "Platform Operations Manual - Ledger Cluster", 300,
                      planted, _MANUAL, rng, _MANUAL_SECTIONS)


def _board_memo(rng: random.Random) -> CorpusFile:
    planted = [
        (2, "memo_q3_revenue", "Third Quarter Results",
         "Third-quarter revenue was EUR 18.4 million, up 11 percent on the same quarter last year, and the board "
         "approved opening the Lisbon office in January 2027."),
    ]
    return _paged_pdf("q3-board-memo.pdf", "Board Memo - Third Quarter 2026", 2, planted, _CONTRACT, rng,
                      ["Purpose", "Trading Update", "Outlook", "Decisions"])


def _scanned_delivery_note() -> CorpusFile:
    sentence = ("Delivery note DN-4471-QX: 14 pallets of cold-chain vaccine carriers were delivered to the Ostrava "
                "depot on 9 October 2026.")
    pages = [
        ["HARROW & FINCH LOGISTICS", "DELIVERY NOTE", "", "Reference: DN-4471-QX", "Date: 9 October 2026",
         "Consignee: Ostrava depot", "", "Goods: 14 pallets, cold-chain vaccine carriers",
         "Temperature log: within 2-8 C throughout", "", "Received in good order."],
        ["Signature: ______________________", "", "Driver: K. Novak", "Vehicle: 3T7 2210",
         "Seal number: 0088412"],
    ]
    return CorpusFile(filename="scanned-delivery-note.pdf", content_type=PDF, data=scanned_pdf(pages), pages=2,
                      facts=[Fact(id="scan_delivery_note", filename="scanned-delivery-note.pdf", text=sentence,
                                  page=1)])


def _employee_handbook(rng: random.Random) -> CorpusFile:
    import docx

    filename = "employee-handbook.docx"
    document = docx.Document()
    document.add_heading("Employee Handbook", level=0)
    facts: List[Fact] = []
    chapters = ["Joining", "Working Time", "Leave", "Pay and Benefits", "Conduct", "Leaving"]
    for chapter in chapters:
        document.add_heading(chapter, level=1)
        subsections = {
            "Leave": ["Annual leave", "Sick leave", "Family leave"],
            "Leaving": ["Resignation", "Final pay"],
        }.get(chapter, [f"{chapter} basics", f"{chapter} in practice", f"{chapter} questions"])
        for subsection in subsections:
            document.add_heading(subsection, level=2)
            for _ in range(rng.randint(5, 8)):
                document.add_paragraph(_paragraph(rng, _HANDBOOK, rng.randint(4, 7)))
            if subsection == "Annual leave":
                document.add_heading("Carry-over", level=3)
                sentence = ("Up to eight days of unused annual leave carry over to the next year, and carried-over "
                            "days expire on 31 March.")
                document.add_paragraph(f"{_paragraph(rng, _HANDBOOK, 2)} {sentence}")
                facts.append(Fact(id="hb_carryover", filename=filename, text=sentence,
                                  heading_path=("Leave", "Annual leave", "Carry-over")))
            if subsection == "Family leave":
                document.add_paragraph("Family leave entitlements are set out below.")
                table = document.add_table(rows=4, cols=3)
                rows = [("Leave type", "Duration", "Pay"), ("Primary caregiver", "26 weeks", "Full pay for 16 weeks"),
                        ("Secondary caregiver", "6 weeks", "Full pay"), ("Adoption", "26 weeks", "Full pay for 16 weeks")]
                for row, values in zip(table.rows, rows):
                    for cell, value in zip(row.cells, values):
                        cell.text = value
                facts.append(Fact(id="hb_secondary_caregiver", filename=filename,
                                  text="Secondary caregiver: 6 weeks, full pay",
                                  heading_path=("Leave", "Family leave")))
            if subsection == "Resignation":
                sentence = "Employees who resign give four weeks' written notice to their manager."
                document.add_paragraph(f"{_paragraph(rng, _HANDBOOK, 2)} {sentence}")
                facts.append(Fact(id="hb_resignation_notice", filename=filename, text=sentence,
                                  heading_path=("Leaving", "Resignation")))
    document.core_properties.created = _FIXED_TIME
    document.core_properties.modified = _FIXED_TIME
    buffer = io.BytesIO()
    document.save(buffer)
    return CorpusFile(filename=filename, content_type=DOCX, data=_fixed_zip(buffer.getvalue()), facts=facts)


def _price_list() -> CorpusFile:
    import openpyxl

    filename = "pricing-2026.xlsx"
    workbook = openpyxl.Workbook()
    hardware = workbook.active
    hardware.title = "Hardware"
    hardware.append(["SKU", "Description", "Unit price (EUR)"])
    for row in [("HX-110", "Edge sensor", 180.00), ("HX-220", "Gateway, dual uplink", 1240.00),
                ("HX-310", "Rack controller", 3990.00), ("HX-405", "Battery module", 615.00)]:
        hardware.append(list(row))
    services = workbook.create_sheet("Services")
    services.append(["Service", "Unit", "Price (EUR)"])
    for row in [("On-site installation", "day", 950.00), ("Remote configuration", "hour", 140.00),
                ("Annual support", "device", 95.00)]:
        services.append(list(row))
    workbook.properties.created = _FIXED_TIME
    workbook.properties.modified = _FIXED_TIME
    buffer = io.BytesIO()
    workbook.save(buffer)
    return CorpusFile(filename=filename, content_type=XLSX, data=_fixed_zip(buffer.getvalue()), facts=[
        Fact(id="price_hx220", filename=filename, text="HX-220 Gateway, dual uplink: EUR 1,240.00",
             heading_path=("Hardware",)),
        Fact(id="price_install_day", filename=filename, text="On-site installation: EUR 950.00 per day",
             heading_path=("Services",)),
    ])


_DISTRACTOR_TOPICS = [
    ("mutual-nda-acme.md", "Mutual NDA with Acme Robotics", _CONTRACT,
     "Liability for breach of this NDA is limited to USD 250,000. Either party may end it on 30 days' notice."),
    ("reseller-agreement-summary.md", "Reseller agreement summary", _CONTRACT,
     "The reseller agreement caps liability at EUR 1,000,000 and renews every twelve months."),
    ("cloud-hosting-terms.md", "Cloud hosting terms", _CONTRACT,
     "Availability target is 99.9 percent; service credits are 10 percent per breach, capped at 30 percent."),
    ("facilities-contract.md", "Facilities management contract", _CONTRACT,
     "Termination for convenience requires ninety (90) days' notice under the facilities contract."),
    ("consulting-sow-7.md", "Consulting statement of work 7", _CONTRACT,
     "The statement of work runs for six months from 1 March 2026."),
    ("insurance-schedule.md", "Insurance schedule", _CONTRACT,
     "Public liability cover is GBP 10,000,000; employer's liability cover is GBP 5,000,000."),
    ("incident-2026-09.md", "Incident review September 2026", _MANUAL,
     "Error code KX-5108 meant the ingest gateway rejected oversized batches; the fix raised the limit to 8 MB."),
    ("backup-policy-legacy.md", "Backup policy for the reporting warehouse", _MANUAL,
     "Warehouse snapshots are kept for 14 days and restores are tested monthly."),
    ("oncall-handover.md", "On-call handover notes", _MANUAL,
     "Replication lag above 500 MB pages the on-call engineer."),
    ("capacity-plan-2027.md", "Capacity plan 2027", _MANUAL,
     "Storage grows 4 percent a month; two nodes are added each quarter."),
    ("travel-policy.md", "Travel policy", _HANDBOOK,
     "Economy class is used for flights under six hours."),
    ("benefits-faq.md", "Benefits FAQ", _HANDBOOK,
     "Annual leave is 25 days plus public holidays; unused days do not carry over for contractors."),
    ("remote-work-guidelines.md", "Remote work guidelines", _HANDBOOK,
     "Remote workers receive a EUR 400 home office allowance."),
    ("probation-policy.md", "Probation policy", _HANDBOOK,
     "Notice during probation is one week on either side."),
    ("q2-board-memo.md", "Board memo Q2 2026", _CONTRACT,
     "Second-quarter revenue was EUR 16.6 million, up 8 percent; the Porto office opens in 2027."),
    ("q4-forecast.md", "Q4 forecast", _CONTRACT,
     "Fourth-quarter revenue is forecast at EUR 19.1 million."),
    ("delivery-note-dn-4410.md", "Delivery note DN-4410-QX", _MANUAL,
     "Delivery note DN-4410-QX: 9 pallets delivered to the Brno depot on 2 October 2026."),
    ("price-list-2025.md", "Price list 2025", _CONTRACT,
     "In 2025 the HX-220 gateway was listed at EUR 1,190.00 and installation at EUR 900.00 per day."),
    ("supplier-onboarding.md", "Supplier onboarding checklist", _CONTRACT,
     "New suppliers provide an insurance certificate before the first purchase order."),
    ("security-annex.md", "Security annex", _MANUAL,
     "TLS certificates on the internal mesh rotate every 30 days."),
]


def _distractors(rng: random.Random) -> List[CorpusFile]:
    files = []
    for filename, title, register, near_miss in _DISTRACTOR_TOPICS:
        body = [f"# {title}", "", _paragraph(rng, register, 5), "", near_miss, "", _paragraph(rng, register, 5)]
        files.append(CorpusFile(filename=filename, content_type=MARKDOWN, data="\n".join(body).encode("utf-8")))
    return files


def build_corpus() -> Corpus:
    """Every evaluation file, generated from the fixed seed."""
    rng = random.Random(SEED)
    return Corpus(files=[
        _master_services_agreement(rng),
        _operations_manual(rng),
        _board_memo(rng),
        _scanned_delivery_note(),
        _employee_handbook(rng),
        _price_list(),
        *_distractors(rng),
    ])
