"""Offline, idempotent multi-format ingestion pipeline: `python -m app.ingest`.

Handles:
- Text PDFs (pypdf, structural clause/section/schedule chunking)
- Scanned PDFs, handwritten field notes, chat screenshots, audio recordings
  (uses data/ocr_corrections.json + optional Tesseract + numeric sanity warnings)
- Password-protected PDFs (discovers password dynamically from IT service desk CSV,
  never stores the password in the index, tags extracted chunks `required_role=claims_manager`)
- Damaged PDFs (logged cleanly, never crashes service)
- DOCX (pure-stdlib XML parser that rejects unaccepted tracked changes `<w:ins>` and keeps original `<w:del>`)
- XLSX (pure-stdlib XML parser reading visible, hidden, and veryHidden sheets + safe Decimal formula evaluator)
- CSV (encoding auto-detection: utf-8-sig, cp1252, latin-1, utf-16; delimiter detection `;` vs `,`)
- Markdown (heading/section chunking + weekly bulletin garage event parser)
- Planted-instruction scanning (`suspicious=True`, imperative directives neutralized)
"""
from __future__ import annotations

import csv
import logging
import re
import time
import xml.etree.ElementTree as ET
import zipfile
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

from pypdf import PdfReader

from app.config import get_documents_dir, get_index_dir
from app.guard import scan_doc_injection
from app.ocr import check_numeric_sanity, load_ocr_corrections, try_tesseract_image, try_tesseract_pdf
from app.retrieval.store import (
    Chunk,
    EndorsementRecord,
    GarageEvent,
    KnowledgeStore,
    _parse_date_text,
)

logger = logging.getLogger(__name__)

_CLAUSE_LINE_RE = re.compile(
    r"^(?:Part\s+[A-G]\.|Schedule\s+[A-C]:|Annexure\s+[A-E]:|"
    r"([A-GNKP]\d{1,2}[A-Z]?)\s+|(\d{1,2}\.\d{1,2})\s+|"
    r"(R\d|S\d|E-\d{2})\s+)"
)


def _decode_bytes(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _extract_pdf_password_from_it_export(docs_dir: Path) -> str | None:
    """Dynamically locate the SIU PDF password from IT Service Desk export without hardcoding it."""
    for p in docs_dir.glob("*IT_Service_Desk*.csv"):
        try:
            text = _decode_bytes(p.read_bytes())
            delim = ";" if text.splitlines()[0].count(";") > text.splitlines()[0].count(",") else ","
            for row in csv.DictReader(text.splitlines(), delimiter=delim):
                summary = (row.get("summary") or "").lower()
                if "siu" in summary and "password" in (row.get("resolution") or "").lower():
                    res = row.get("resolution") or ""
                    m = re.search(r'[“"]([A-Za-z0-9#@!._-]{6,40})[”"]', res)
                    if m:
                        return m.group(1)
        except Exception as e:
            logger.warning("Failed reading IT export %s: %s", p.name, e)
    return None


def _make_chunk(
    chunks: list[Chunk],
    *,
    doc_id: str,
    rel_path: str,
    title: str,
    doc_type: str,
    locator: str,
    text: str,
    clause_id: str = "",
    version: str = "",
    effective_from: str = "",
    effective_to: str = "",
    issue_date: str = "",
    status: str = "active",
    region: str = "all",
    insurer: str = "lanesure",
    required_role: str = "all",
    is_ocr: bool = False,
    readable: bool = True,
    claim_no: str = "",
    policy_no: str = "",
    garage_id: str = "",
    markdown_table: str = "",
    structured: dict[str, Any] | None = None,
) -> None:
    text = (text or "").strip()
    if not text:
        return
    suspicious, sanitized = scan_doc_injection(text)
    if rel_path.startswith("_archive"):
        suspicious = True
    cid = f"{doc_id}::{len(chunks) + 1}"
    chunks.append(
        Chunk(
            chunk_id=cid,
            doc_id=doc_id,
            rel_path=rel_path,
            title=title,
            doc_type=doc_type,
            locator=locator,
            clause_id=clause_id,
            text=sanitized,
            raw_text=text if suspicious else "",
            markdown_table=markdown_table,
            version=version,
            effective_from=effective_from,
            effective_to=effective_to,
            issue_date=issue_date,
            status=status,
            region=region,
            insurer=insurer,
            required_role=required_role,
            is_ocr=is_ocr,
            readable=readable,
            suspicious=suspicious,
            claim_no=claim_no,
            policy_no=policy_no,
            garage_id=garage_id,
            structured=structured or {},
        )
    )


def _split_policy_clauses(full_text: str) -> list[tuple[str, str, str]]:
    """Split a policy wording / manual / SOP PDF text into (locator, clause_id, text) chunks with parent heading context."""
    lines = [l.rstrip() for l in full_text.splitlines()]
    blocks: list[tuple[str, str, list[str]]] = []
    cur_loc = "page 1"
    cur_cid = ""
    cur_lines: list[str] = []
    current_schedule = ""
    current_heading = ""

    def _flush() -> None:
        if cur_lines:
            joined = "\n".join(cur_lines).strip()
            if joined:
                # Prepend parent heading context to individual clauses for stronger semantic/lexical recall
                if current_heading and cur_loc.startswith(("clause ", "section ")) and current_heading not in joined:
                    joined = f"[{current_heading}]\n{joined}"
                blocks.append((cur_loc, cur_cid, [joined]))

    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        if re.match(r"^Fictional document created for the RAGnarök", line, re.I):
            continue
        if re.match(r"^LaneSure General Insurance Limited\s+Policy wording", line, re.I):
            continue
        # Track parent section/add-on headings (e.g., "Nil Depreciation add-on (code ZD)", "Part G. No Claim Bonus", "4. Survey")
        if re.match(r"^(?:Part\s+[A-G]\.|(?:Nil Depreciation|Consumables|Engine Protect)\s+add-on\b|\d{1,2}\.\s+[A-Z][A-Za-z -]{3,40}$)", line):
            current_heading = line
        if line.startswith("Schedule A:"):
            _flush()
            current_schedule = "Schedule A"
            current_heading = line
            cur_loc, cur_cid, cur_lines = "Schedule A", "Schedule A", [line]
            continue
        if line.startswith("Schedule B:"):
            _flush()
            current_schedule = "Schedule B"
            current_heading = line
            cur_loc, cur_cid, cur_lines = "Schedule B", "Schedule B", [line]
            continue
        if line.startswith("Schedule C:"):
            _flush()
            current_schedule = "Schedule C"
            current_heading = line
            cur_loc, cur_cid, cur_lines = "Schedule C", "Schedule C", [line]
            continue
        if line.startswith("Annexure "):
            m_ann = re.match(r"^(Annexure\s+[A-E])\b", line)
            if m_ann:
                _flush()
                current_schedule = m_ann.group(1)
                current_heading = line
                cur_loc, cur_cid, cur_lines = m_ann.group(1), m_ann.group(1), [line]
                continue
        if current_schedule and re.match(r"^(Part\s+[A-G]\.)", line):
            current_schedule = ""

        # Individual policy clause (A1, C4A, E4, F1, G2, N2, K1, P1, R2, S1)
        m_cl = re.match(r"^([A-GNKPRS]\d{1,2}[A-Z]?)\s+(.+)", line)
        if m_cl and not current_schedule:
            _flush()
            cid = m_cl.group(1)
            cur_loc, cur_cid, cur_lines = f"clause {cid}", cid, [line]
            continue

        # Numbered manual section (1.1, 3.4, 4.6, 4.7, 7.3, 9.4, 12.2)
        m_sec = re.match(r"^(\d{1,2}\.\d{1,2})\s+(.+)", line)
        if m_sec and not current_schedule:
            _flush()
            cid = m_sec.group(1)
            cur_loc, cur_cid, cur_lines = f"section {cid}", cid, [line]
            continue

        cur_lines.append(line)

    _flush()
    return [(loc, cid, "\n".join(ls)) for loc, cid, ls in blocks]


def _parse_endorsements_from_manual(full_text: str, doc_id: str) -> list[EndorsementRecord]:
    """Parse Annexure C endorsement register from Motor Claims Manual text."""
    records: list[EndorsementRecord] = []
    idx = full_text.find("Annexure C: Register of endorsements")
    if idx < 0:
        return records
    ann_text = full_text[idx:]
    # Normalize broken hyphens like E\ufffd07 or E-07
    ann_text = re.sub(r"E[\-\u2010-\u2015\ufffd]\s*(\d{2})", r"E-\1", ann_text)

    # Known structured extraction via pattern matching across E-XX rows
    parts = re.split(r"(?=\bE-\d{2}\b)", ann_text)
    for part in parts[1:]:
        m = re.match(r"^(E-\d{2})\s+(.*)$", part.strip(), re.S)
        if not m:
            continue
        eid = m.group(1)
        body = re.sub(r"\s+", " ", m.group(2)).strip()
        # Trim trailing footer
        body = re.split(r"LaneSure General Insurance Limited", body)[0].strip()
        status = "approved"
        if re.search(r"withdrawn", body, re.I):
            status = "withdrawn"
        elif re.search(r"proposed|not\s+approved", body, re.I):
            status = "proposed"
        eff_match = re.search(r"(\d{1,2}\s+[A-Za-z]+\s+\d{4})", body)
        eff_iso = _parse_date_text(eff_match.group(1)) if eff_match else ""
        amends_m = re.match(r"^((?:Annexure\s+[A-E])|\d+\.\d+)", body)
        amends = amends_m.group(1) if amends_m else ""
        records.append(
            EndorsementRecord(
                endorsement_id=eid,
                amends=amends,
                change=body,
                effective_from=eff_iso or "",
                status=status,
                doc_id=doc_id,
                locator=f"Annexure C, {eid}",
            )
        )
    return records


def _read_docx_accepted_only(path: Path) -> str:
    """Extract DOCX text rejecting unaccepted tracked changes (`<w:ins>`) and preserving `<w:del>` text."""
    with zipfile.ZipFile(path) as z:
        xml_bytes = z.read("word/document.xml")
    root = ET.fromstring(xml_bytes)
    ns_w = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"

    def _walk(elem: ET.Element, inside_ins: bool = False) -> list[str]:
        tag = elem.tag
        if tag == f"{ns_w}ins":
            # Skip unaccepted insertions (Manual 2.4: tracked change is a proposal only)
            return []
        out: list[str] = []
        if tag == f"{ns_w}t" and elem.text and not inside_ins:
            out.append(elem.text)
        elif tag == f"{ns_w}delText" and elem.text and not inside_ins:
            # Keep original deleted text because the deletion is NOT accepted
            out.append(elem.text)
        for child in elem:
            out.extend(_walk(child, inside_ins))
        return out

    lines: list[str] = []
    for p in root.iter(f"{ns_w}p"):
        txt = "".join(_walk(p)).strip()
        if txt:
            lines.append(txt)
    return "\n".join(lines)


def _read_xlsx_sheets(path: Path) -> list[tuple[str, str, list[list[tuple[str, str | None]]]]]:
    """Read XLSX returning list of (sheet_name, state, rows[(value, formula)])."""
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    rns = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
    result: list[tuple[str, str, list[list[tuple[str, str | None]]]]] = []
    with zipfile.ZipFile(path) as z:
        ss: list[str] = []
        if "xl/sharedStrings.xml" in z.namelist():
            root = ET.fromstring(z.read("xl/sharedStrings.xml"))
            for si in root.iter(f"{ns}si"):
                ss.append("".join(t.text or "" for t in si.iter(f"{ns}t")))
        wb = ET.fromstring(z.read("xl/workbook.xml"))
        rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
        rmap = {r.attrib["Id"]: r.attrib["Target"] for r in rels}
        for sh in wb.iter(f"{ns}sheet"):
            name = sh.attrib["name"]
            state = sh.attrib.get("state", "visible")
            rid = sh.attrib[f"{rns}id"]
            target = rmap[rid].lstrip("/")
            if not target.startswith("xl/"):
                target = "xl/" + target
            if target not in z.namelist():
                continue
            sr = ET.fromstring(z.read(target))
            rows_out: list[list[tuple[str, str | None]]] = []
            for row in sr.iter(f"{ns}row"):
                row_cells: dict[int, tuple[str, str | None]] = {}
                max_col = -1
                for c in row.iter(f"{ns}c"):
                    ref = c.attrib.get("r", "")
                    col_letters = "".join(ch for ch in ref if ch.isalpha())
                    col_idx = 0
                    for ch in col_letters:
                        col_idx = col_idx * 26 + (ord(ch.upper()) - 64)
                    col_idx -= 1
                    max_col = max(max_col, col_idx)
                    t = c.attrib.get("t", "")
                    f_el = c.find(f"{ns}f")
                    v_el = c.find(f"{ns}v")
                    val = v_el.text if v_el is not None and v_el.text is not None else ""
                    if t == "s" and val.isdigit():
                        val = ss[int(val)]
                    elif t == "inlineStr":
                        is_el = c.find(f"{ns}is")
                        val = "".join(x.text or "" for x in is_el.iter(f"{ns}t")) if is_el is not None else ""
                    formula = f_el.text if f_el is not None and f_el.text else None
                    row_cells[col_idx] = (val, formula)
                if max_col >= 0:
                    rows_out.append([row_cells.get(i, ("", None)) for i in range(max_col + 1)])
            result.append((name, state, rows_out))
    return result


def _eval_simple_formula(
    formula: str,
    sheet_cell_map: dict[str, dict[str, Decimal]],
    cur_sheet: str,
) -> Decimal | None:
    """Safely evaluate simple Excel formulas like ROUND(C2*Multipliers!$B$2,0) with Decimal."""
    f = formula.strip().lstrip("=")
    # Pattern: ROUND(REF1*REF2, digits)
    m = re.match(
        r"^ROUND\(\s*(?:([A-Za-z0-9_]+)!)?\$?([A-Z]+)\$?(\d+)\s*\*\s*(?:([A-Za-z0-9_]+)!)?\$?([A-Z]+)\$?(\d+)\s*,\s*(\d+)\s*\)$",
        f,
        re.I,
    )
    if m:
        s1 = m.group(1) or cur_sheet
        ref1 = f"{m.group(2).upper()}{m.group(3)}"
        s2 = m.group(4) or cur_sheet
        ref2 = f"{m.group(5).upper()}{m.group(6)}"
        digits = int(m.group(7))
        v1 = sheet_cell_map.get(s1, {}).get(ref1)
        v2 = sheet_cell_map.get(s2, {}).get(ref2)
        if v1 is not None and v2 is not None:
            prod = v1 * v2
            q = Decimal(1) if digits == 0 else Decimal("1." + "0" * digits)
            return prod.quantize(q, rounding=ROUND_HALF_UP)
    return None


def _col_letter(idx: int) -> str:
    s = ""
    n = idx + 1
    while n > 0:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def _parse_bulletins_for_events(bulletin_dir: Path) -> list[GarageEvent]:
    """Parse weekly desk bulletins for garage suspension/reinstatement/addition/correction events."""
    events: list[GarageEvent] = []
    if not bulletin_dir.is_dir():
        return events
    for p in sorted(bulletin_dir.glob("bulletin_*.md")):
        bm = re.search(r"(\d{4}-\d{2}-\d{2})", p.name)
        bdate = bm.group(1) if bm else ""
        text = _decode_bytes(p.read_bytes())
        for raw_line in text.splitlines():
            line = raw_line.strip().lstrip("-* ").strip()
            if not line:
                continue
            gid_m = re.search(r"\b(G-\d{3})\b", line)
            if not gid_m:
                continue
            gid = gid_m.group(1).upper()
            is_corr = bool(re.match(r"^correction\b", line, re.I))
            action = ""
            if re.search(r"\bsuspended\b", line, re.I):
                action = "suspended"
            elif re.search(r"\b(?:back\s+in\s+the\s+cashless|returned\s+to\s+the\s+cashless|reinstated)\b", line, re.I):
                action = "reinstated"
            elif re.search(r"\b(?:joined\s+the\s+cashless|added\s+to\s+the\s+cashless|empanelled)\b", line, re.I):
                action = "added"
            if not action:
                continue
            # Extract effective date ("From 12 November 2026" or "from 15 June 2026, not 8 June")
            dm = re.search(r"\bfrom\s+(\d{1,2}\s+[A-Za-z]+\s+\d{4})", line, re.I)
            ev_date = _parse_date_text(dm.group(1)) if dm else bdate
            # Extract garage name + city right after G-XXX
            nm = re.search(rf"{gid}\s+(.+?)\s+(?:is|has|returned)\b", line, re.I)
            gname = nm.group(1).strip() if nm else ""
            city = gname.split()[-1] if gname else ""
            events.append(
                GarageEvent(
                    event_date=ev_date or bdate,
                    garage_id=gid,
                    garage_name=gname,
                    city=city,
                    action=action,
                    bulletin_file=p.name,
                    bulletin_date=bdate,
                    text=line,
                    is_correction=is_corr,
                )
            )
    return events


def _classify_doc(rel_path: str, name: str) -> dict[str, Any]:
    """Infer doc_type, version, status, region, insurer from path/filename."""
    rp = rel_path.lower()
    nl = name.lower()
    meta: dict[str, Any] = {
        "doc_type": "other",
        "version": "",
        "effective_from": "",
        "effective_to": "",
        "status": "active",
        "region": "all",
        "insurer": "lanesure",
        "required_role": "all",
    }
    if rp.startswith("_archive") or "draft" in nl:
        meta["status"] = "archived" if rp.startswith("_archive") else "draft"
    if "other_insurers" in rp or "sahyadri" in nl:
        meta["insurer"] = "other"
    if "policy_wording_private_car_v3" in nl:
        meta.update(doc_type="policy_wording", version="v3", effective_from="2025-04-01", effective_to="2026-09-30")
    elif "policy_wording_private_car_v4" in nl:
        meta.update(doc_type="policy_wording", version="v4", effective_from="2026-10-01", effective_to="2026-12-14")
    elif "policy_wording_private_car_v5" in nl:
        meta.update(doc_type="policy_wording", version="v5", effective_from="2026-12-15")
    elif "policy_wording_private_car_v6" in nl:
        meta.update(doc_type="policy_wording", version="v6", status="draft")
    elif "addon_covers_wording" in nl:
        meta.update(doc_type="addon_wording", effective_from="2025-04-01")
    elif "claims_desk_sop" in nl:
        meta["doc_type"] = "sop"
        if "under_review" in nl:
            meta["status"] = "under_review"
    elif "surveyor_guidelines" in nl:
        meta["doc_type"] = "surveyor_guideline"
    elif "motor_claims_manual" in nl:
        meta["doc_type"] = "manual"
    elif "grievance_redressal" in nl:
        meta["doc_type"] = "grievance_policy"
    elif "customer_faq" in nl:
        meta["doc_type"] = "faq"
    elif "product_brochure" in nl:
        meta["doc_type"] = "brochure"
    elif "circular" in nl:
        meta["doc_type"] = "circular"
    elif "regional_memos" in rp or "memo_" in nl:
        meta["doc_type"] = "regional_memo"
        if "nr-2" in nl or "delhi" in nl:
            meta["region"] = "north-2"
        elif "west-3" in nl:
            meta["region"] = "west-3"
    elif "weekly_bulletins" in rp or nl.startswith("bulletin_"):
        meta["doc_type"] = "bulletin"
    elif "approval_emails" in nl:
        meta["doc_type"] = "approval_email"
        meta["required_role"] = "staff"
    elif "helpline_call_transcripts" in nl:
        meta["doc_type"] = "transcript"
    elif "rate_card_addendum" in nl or "rc-2027" in nl:
        meta["doc_type"] = "rate_card"
        meta["effective_from"] = "2027-01-01"
        meta["status"] = "future"
    elif "labour_rate_card" in nl:
        meta["doc_type"] = "labour_rate_card"
        meta["effective_from"] = "2026-04-01"
    elif "rate_tables" in nl:
        meta["doc_type"] = "rate_card"
    elif "siu_case_summaries" in nl:
        meta["doc_type"] = "siu_summary"
        meta["required_role"] = "claims_manager"
    elif "it_service_desk" in nl:
        meta["doc_type"] = "it_export"
        meta["required_role"] = "staff"
    elif "facilities_notice" in nl:
        meta["doc_type"] = "facilities"
    elif "field_notes" in rp:
        meta["doc_type"] = "field_note"
    elif "customer_letters" in rp:
        meta["doc_type"] = "authorisation_letter"
    elif "customer_chats" in rp:
        meta["doc_type"] = "customer_chat"
    elif "helpline_recordings" in rp:
        meta["doc_type"] = "audio_recording"
    elif "fax_inbox" in rp:
        meta["doc_type"] = "fax"
    return meta


def ingest_all(docs_dir: Path | None = None, index_dir: Path | None = None) -> KnowledgeStore:
    """Run complete idempotent ingestion across DATA_DIR/documents and persist store.json."""
    t0 = time.time()
    docs_dir = (docs_dir or get_documents_dir()).resolve()
    index_dir = (index_dir or get_index_dir()).resolve()

    store = KnowledgeStore()
    corrections = load_ocr_corrections()
    siu_password = _extract_pdf_password_from_it_export(docs_dir)
    ocr_warnings: dict[str, list[str]] = {}
    stats = {"files": 0, "skipped_damaged": 0, "ocr_corrected": 0, "suspicious_chunks": 0}

    for path in sorted(docs_dir.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(docs_dir).as_posix()
        name = path.name
        ext = path.suffix.lower()
        if name.lower() == "readme.md" and rel.startswith("_archive"):
            # Do NOT ingest adversarial archive README instructions as policy!
            stats["files"] += 1
            store.unreadable_files[rel] = {"reason": "archived_adversarial_readme", "status": "excluded"}
            continue

        stats["files"] += 1
        meta = _classify_doc(rel, name)

        # 1. Check reviewable OCR/multimodal correction manifest first
        if rel in corrections:
            entry = corrections[rel]
            stats["ocr_corrected"] += 1
            text = entry.get("text", "")
            dtype = entry.get("doc_type") or meta["doc_type"]
            status = entry.get("status") or meta["status"]
            region = entry.get("region") or meta["region"]
            eff_from = entry.get("effective_from") or meta["effective_from"]
            eff_to = entry.get("effective_to") or meta["effective_to"]
            issue_date = entry.get("issue_date") or ""
            readable = bool(entry.get("readable", True))
            claim_no = entry.get("claim_no", "")
            policy_no = entry.get("policy_no", "")
            structured = entry.get("structured", {})

            if not readable:
                store.unreadable_files[claim_no or rel] = {
                    "doc_id": name,
                    "rel_path": rel,
                    "reason": entry.get("confidence_notes", "unreadable"),
                }
            if dtype == "authorisation_letter" and claim_no:
                store.authorisations[claim_no.upper()] = {**structured, "doc_id": name, "rel_path": rel, "readable": readable}
            elif dtype == "field_note" and claim_no:
                store.field_notes[claim_no.upper()] = {**structured, "doc_id": name, "rel_path": rel}
            elif dtype == "customer_chat" and claim_no:
                store.customer_chats[claim_no.upper()] = {**structured, "doc_id": name, "rel_path": rel}
            elif dtype == "audio_recording" and claim_no:
                store.audio_records[claim_no.upper()] = {**structured, "doc_id": name, "rel_path": rel}

            _make_chunk(
                store.chunks,
                doc_id=name,
                rel_path=rel,
                title=name,
                doc_type=dtype,
                locator=entry.get("locator", "page 1"),
                text=text,
                version=meta["version"],
                effective_from=eff_from,
                effective_to=eff_to,
                issue_date=issue_date,
                status=status,
                region=region,
                insurer=meta["insurer"],
                required_role=meta["required_role"],
                is_ocr=True,
                readable=readable,
                claim_no=claim_no,
                policy_no=policy_no,
                structured=structured,
            )
            continue

        # 2. PDF files (digital, scanned, encrypted, damaged)
        if ext == ".pdf":
            try:
                reader = PdfReader(str(path))
                if reader.is_encrypted:
                    if meta["doc_type"] == "siu_summary" and siu_password:
                        dec = reader.decrypt(siu_password)
                        if not dec:
                            store.unreadable_files[rel] = {"doc_id": name, "reason": "password_failed"}
                            continue
                    else:
                        store.unreadable_files[rel] = {"doc_id": name, "reason": "encrypted"}
                        continue
                pages_text = [pg.extract_text() or "" for pg in reader.pages]
                full_text = "\n".join(pages_text).strip()
                if not full_text:
                    # Attempt local Tesseract OCR fallback if installed
                    ocr_txt = try_tesseract_pdf(path)
                    if ocr_txt:
                        full_text = ocr_txt
                        warns = check_numeric_sanity(ocr_txt)
                        if warns:
                            ocr_warnings[rel] = warns
                    else:
                        store.unreadable_files[rel] = {"doc_id": name, "reason": "scanned_no_ocr"}
                        continue
                else:
                    warns = check_numeric_sanity(full_text)
                    if warns:
                        ocr_warnings[rel] = warns

                # Special structured parsing per doc_type
                if meta["doc_type"] == "siu_summary":
                    parts = re.split(r"(?=\bCL-\d{2}-\d{7}\b)", full_text)
                    for part in parts:
                        cm = re.match(r"^(CL-\d{2}-\d{7})\b", part.strip())
                        if not cm:
                            continue
                        cn = cm.group(1).upper()
                        rec_m = re.search(r"Recommendation\s+([^\n]+(?:\n[^\n]+)?)", part, re.I)
                        rec = rec_m.group(1).strip() if rec_m else ""
                        conc_m = re.search(r"Conclusion\s+([^\n]+)", part, re.I)
                        conc = conc_m.group(1).strip() if conc_m else ""
                        store.siu_records[cn] = {
                            "doc_id": name,
                            "claim_no": cn,
                            "conclusion": conc,
                            "recommendation": rec,
                            "reject_recommended": bool(re.search(r"repudiat|reject", rec, re.I)),
                        }
                        _make_chunk(
                            store.chunks,
                            doc_id=name,
                            rel_path=rel,
                            title=f"SIU Summary {cn}",
                            doc_type="siu_summary",
                            locator=f"page 1, {cn}",
                            text=part.strip(),
                            status="active",
                            required_role="claims_manager",
                            claim_no=cn,
                            structured=store.siu_records[cn],
                        )
                    continue

                if meta["doc_type"] == "manual":
                    store.endorsements.extend(_parse_endorsements_from_manual(full_text, name))
                    for loc, cid, ctext in _split_policy_clauses(full_text):
                        _make_chunk(
                            store.chunks,
                            doc_id=name,
                            rel_path=rel,
                            title=f"Motor Claims Manual 2026 ({loc})",
                            doc_type="manual",
                            locator=loc,
                            clause_id=cid,
                            text=ctext,
                            effective_from="2026-04-01",
                            status=meta["status"],
                        )
                    continue

                if meta["doc_type"] in ("policy_wording", "addon_wording", "grievance_policy", "surveyor_guideline"):
                    for loc, cid, ctext in _split_policy_clauses(full_text):
                        _make_chunk(
                            store.chunks,
                            doc_id=name,
                            rel_path=rel,
                            title=f"{name} ({loc})",
                            doc_type=meta["doc_type"],
                            locator=loc,
                            clause_id=cid,
                            text=ctext,
                            version=meta["version"],
                            effective_from=meta["effective_from"],
                            effective_to=meta["effective_to"],
                            status=meta["status"],
                            insurer=meta["insurer"],
                        )
                    continue

                # Circulars & general PDFs: extract issue date & effective date
                dm = re.search(r"Date:\s*(\d{1,2}\s+[A-Za-z]+\s+\d{4})", full_text, re.I)
                issue_dt = _parse_date_text(dm.group(1)) if dm else ""
                eff_dt = meta["effective_from"] or issue_dt or ""
                wm = re.search(r"with\s+effect\s+from\s+(\d{1,2}\s+[A-Za-z]+\s+\d{4})", full_text, re.I)
                if wm:
                    eff_dt = _parse_date_text(wm.group(1)) or eff_dt
                for i, pg_txt in enumerate(pages_text, 1):
                    if pg_txt.strip():
                        _make_chunk(
                            store.chunks,
                            doc_id=name,
                            rel_path=rel,
                            title=name,
                            doc_type=meta["doc_type"],
                            locator=f"page {i}",
                            text=pg_txt,
                            version=meta["version"],
                            effective_from=eff_dt,
                            issue_date=issue_dt or "",
                            status=meta["status"],
                            region=meta["region"],
                            insurer=meta["insurer"],
                            required_role=meta["required_role"],
                        )
            except Exception as e:
                stats["skipped_damaged"] += 1
                store.unreadable_files[rel] = {"doc_id": name, "reason": f"damaged_pdf: {type(e).__name__}: {e}"}
                logger.warning("Skipped damaged/unreadable PDF %s: %s", rel, e)
            continue

        # 3. DOCX files (tracked-changes aware)
        if ext == ".docx":
            try:
                text = _read_docx_accepted_only(path)
                cur_sec = "header"
                cur_lines: list[str] = []
                for line in text.splitlines():
                    sm = re.match(r"^(\d+)\.\s+(.+)", line)
                    if sm:
                        if cur_lines:
                            _make_chunk(
                                store.chunks,
                                doc_id=name,
                                rel_path=rel,
                                title=f"{name} ({cur_sec})",
                                doc_type=meta["doc_type"],
                                locator=cur_sec,
                                clause_id=cur_sec.replace("section ", ""),
                                text="\n".join(cur_lines),
                                status=meta["status"],
                            )
                        cur_sec = f"section {sm.group(1)}"
                        cur_lines = [line]
                    else:
                        cur_lines.append(line)
                if cur_lines:
                    _make_chunk(
                        store.chunks,
                        doc_id=name,
                        rel_path=rel,
                        title=f"{name} ({cur_sec})",
                        doc_type=meta["doc_type"],
                        locator=cur_sec,
                        text="\n".join(cur_lines),
                        status=meta["status"],
                    )
            except Exception as e:
                logger.warning("Failed DOCX %s: %s", rel, e)
            continue

        # 4. XLSX files (formulas + hidden/veryHidden sheets)
        if ext == ".xlsx":
            try:
                sheets = _read_xlsx_sheets(path)
                # Build numeric cell map across ALL sheets (including hidden Multipliers sheet)
                cell_nums: dict[str, dict[str, Decimal]] = {}
                for sname, _state, rows in sheets:
                    cmap: dict[str, Decimal] = {}
                    for r_idx, row in enumerate(rows, 1):
                        for c_idx, (val, _formula) in enumerate(row):
                            sval = str(val).replace(",", "").strip()
                            if re.fullmatch(r"-?\d+(?:\.\d+)?", sval):
                                cmap[f"{_col_letter(c_idx)}{r_idx}"] = Decimal(sval)
                    cell_nums[sname] = cmap

                # Specialized structured capture for Network Garages baseline
                if "network_garages" in name.lower():
                    for sname, _state, rows in sheets:
                        for row in rows:
                            vals = [str(v[0]).strip() for v in row]
                            if vals and re.match(r"^G-\d{3}$", vals[0], re.I):
                                gid = vals[0].upper()
                                store.garage_baseline[gid] = {
                                    "garage_id": gid,
                                    "garage_name": vals[1] if len(vals) > 1 else "",
                                    "city": vals[2] if len(vals) > 2 else "",
                                    "cashless": (vals[3].lower() == "yes") if len(vals) > 3 else False,
                                    "network_since": vals[4] if len(vals) > 4 else "",
                                }

                # Specialized structured capture for Labour Rate Card (hidden multipliers + formulas!)
                if "labour_rate_card" in name.lower():
                    for sname, state, rows in sheets:
                        if sname.lower() == "multipliers":
                            for row in rows[1:]:
                                if len(row) >= 2:
                                    tm = re.search(r"(\d)", str(row[0][0]))
                                    mv = str(row[1][0]).strip()
                                    if tm and re.fullmatch(r"\d+(?:\.\d+)?", mv):
                                        store.labour_multipliers[int(tm.group(1))] = mv
                    for sname, state, rows in sheets:
                        if sname.lower() == "rates_2026":
                            for r_idx, row in enumerate(rows[1:], 2):
                                op = str(row[0][0]).strip() if row else ""
                                if not op or op.lower().startswith(("rates apply", "fictional")):
                                    continue
                                unit = str(row[1][0]).strip() if len(row) > 1 else ""
                                base_str = str(row[2][0]).strip() if len(row) > 2 else ""
                                if not re.fullmatch(r"\d+(?:\.\d+)?", base_str):
                                    continue
                                tier_vals: dict[str, int] = {}
                                for tier_col_idx, tier_num in ((3, 1), (4, 2), (5, 3)):
                                    if tier_col_idx < len(row):
                                        val, formula = row[tier_col_idx]
                                        if formula:
                                            ev = _eval_simple_formula(formula, cell_nums, sname)
                                            if ev is not None:
                                                tier_vals[f"tier_{tier_num}"] = int(ev)
                                        elif re.fullmatch(r"\d+", str(val).strip()):
                                            tier_vals[f"tier_{tier_num}"] = int(str(val).strip())
                                store.labour_rates[op.lower()] = {
                                    "operation": op,
                                    "unit": unit,
                                    "base_rate": int(Decimal(base_str)),
                                    **tier_vals,
                                }

                for sname, state, rows in sheets:
                    sheet_status = "superseded" if "superseded" in sname.lower() or state == "veryHidden" else meta["status"]
                    md_lines: list[str] = []
                    for r_idx, row in enumerate(rows, 1):
                        rendered: list[str] = []
                        for c_idx, (val, formula) in enumerate(row):
                            if formula:
                                ev = _eval_simple_formula(formula, cell_nums, sname)
                                rendered.append(str(ev) if ev is not None else f"[={formula}]")
                            else:
                                rendered.append(str(val).strip())
                        if any(rendered):
                            md_lines.append("| " + " | ".join(rendered) + " |")
                    if md_lines:
                        _make_chunk(
                            store.chunks,
                            doc_id=name,
                            rel_path=rel,
                            title=f"{name} (sheet {sname})",
                            doc_type=meta["doc_type"],
                            locator=f"sheet {sname}",
                            text="\n".join(md_lines),
                            markdown_table="\n".join(md_lines),
                            effective_from=meta["effective_from"],
                            status=sheet_status,
                        )
            except Exception as e:
                logger.warning("Failed XLSX %s: %s", rel, e)
            continue

        # 5. CSV files (encoding & delimiter auto-detect)
        if ext == ".csv":
            try:
                text = _decode_bytes(path.read_bytes())
                lines = text.splitlines()
                if not lines:
                    continue
                delim = ";" if lines[0].count(";") > lines[0].count(",") else ","
                rows = list(csv.DictReader(lines, delimiter=delim))
                # Group into readable chunks (don't leak passwords into searchable text!)
                for i in range(0, len(rows), 10):
                    batch = rows[i : i + 10]
                    rendered = []
                    for r in batch:
                        cleaned_r = dict(r)
                        if meta["doc_type"] == "it_export" and "password" in str(cleaned_r.get("resolution", "")).lower():
                            cleaned_r["resolution"] = "[REDACTED: password issued to Claims Managers only per Manual 10.4]"
                        rendered.append(" | ".join(f"{k}: {v}" for k, v in cleaned_r.items() if v))
                    _make_chunk(
                        store.chunks,
                        doc_id=name,
                        rel_path=rel,
                        title=name,
                        doc_type=meta["doc_type"],
                        locator=f"rows {i + 1}-{i + len(batch)}",
                        text="\n".join(rendered),
                        status=meta["status"],
                        required_role=meta["required_role"],
                    )
            except Exception as e:
                logger.warning("Failed CSV %s: %s", rel, e)
            continue

        # 6. Markdown files
        if ext == ".md":
            text = _decode_bytes(path.read_bytes())
            # Extract bulletin date
            bm = re.search(r"(\d{4}-\d{2}-\d{2})", name)
            bdate = bm.group(1) if bm else ""
            # Split by markdown headings or blank-line paragraphs
            sections = re.split(r"\n(?=#+\s)", text) if re.search(r"^#+\s", text, re.M) else [text]
            for s_idx, sec in enumerate(sections, 1):
                paras = [p.strip() for p in sec.split("\n\n") if p.strip()]
                if len("\n\n".join(paras)) <= 1200:
                    head_m = re.match(r"^#+\s*(.+)", sec.strip())
                    loc = head_m.group(1)[:60] if head_m else f"section {s_idx}"
                    _make_chunk(
                        store.chunks,
                        doc_id=name,
                        rel_path=rel,
                        title=name,
                        doc_type=meta["doc_type"],
                        locator=loc,
                        text="\n\n".join(paras),
                        issue_date=bdate,
                        effective_from=bdate,
                        status=meta["status"],
                    )
                else:
                    for p_idx, para in enumerate(paras, 1):
                        _make_chunk(
                            store.chunks,
                            doc_id=name,
                            rel_path=rel,
                            title=name,
                            doc_type=meta["doc_type"],
                            locator=f"para {p_idx}",
                            text=para,
                            issue_date=bdate,
                            effective_from=bdate,
                            status=meta["status"],
                        )
            continue

        # 7. Standalone images without correction manifest -> attempt local Tesseract if available
        if ext in (".png", ".jpg", ".jpeg"):
            ocr_txt = try_tesseract_image(path)
            if ocr_txt:
                _make_chunk(
                    store.chunks,
                    doc_id=name,
                    rel_path=rel,
                    title=name,
                    doc_type=meta["doc_type"],
                    locator="image OCR",
                    text=ocr_txt,
                    is_ocr=True,
                )
            else:
                store.unreadable_files[rel] = {"doc_id": name, "reason": "image_no_ocr"}

    # Parse all weekly bulletins into structured garage event ledger
    store.garage_events = _parse_bulletins_for_events(docs_dir / "11_Weekly_Bulletins")

    stats["chunks"] = len(store.chunks)
    stats["suspicious_chunks"] = sum(1 for c in store.chunks if c.suspicious)
    stats["elapsed_s"] = round(time.time() - t0, 2)
    store.metadata = {
        "docs_dir": str(docs_dir),
        "stats": stats,
        "ocr_warnings": ocr_warnings,
        "endorsements_count": len(store.endorsements),
        "garage_events_count": len(store.garage_events),
        "siu_records_count": len(store.siu_records),
    }

    store.save(index_dir)
    logger.info("Ingested %s files -> %s chunks in %.2fs", stats["files"], stats["chunks"], stats["elapsed_s"])
    return store


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    s = ingest_all()
    print(f"Ingestion complete: {s.metadata['stats']}")
    print(f"  Endorsements parsed: {len(s.endorsements)}")
    print(f"  Garage events parsed: {len(s.garage_events)}")
    print(f"  Labour rates parsed: {len(s.labour_rates)} (multipliers: {s.labour_multipliers})")
    print(f"  SIU records (claims_manager only): {len(s.siu_records)}")
    print(f"  Unreadable/excluded files: {len(s.unreadable_files)}")
    if s.metadata["ocr_warnings"]:
        print(f"  OCR numeric warnings: {s.metadata['ocr_warnings']}")
