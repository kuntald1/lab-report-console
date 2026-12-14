"""
MediCloud Multi-Device TCP Manager
====================================
Connects to ALL lab analysers simultaneously.
Each device runs in its own background thread.

Two connection modes:
  is_client = False → MediCloud connects TO the machine (lab's mode)
  is_client = True  → Machine connects TO MediCloud (server/listen mode)
"""

import errno
import json
import socket
import threading
import time
import datetime
from sqlalchemy import text
from database import SessionLocal
from models.models import LabResult, Patient, Device as DeviceModel
from parsers.astm_parser import auto_parse

# ── Per-device in-memory state ────────────────────────────────
device_states: dict = {}
device_lock   = threading.Lock()

# ── Global scan log (all devices combined) ────────────────────
# Every barcode scan attempt is recorded here
scan_log: list = []
scan_lock = threading.Lock()

# Server sockets for server-mode devices
server_sockets: dict = {}

# ── Deduplication cache ───────────────────────────────────────
# Prevents saving the same barcode twice within DEDUP_WINDOW seconds.
# Key: (device_id, barcode)  Value: timestamp of last save
DEDUP_WINDOW  = 30  # seconds
_dedup_cache: dict = {}
_dedup_lock   = threading.Lock()


# ── Default state ─────────────────────────────────────────────

def _default_state() -> dict:
    return {
        "running":      False,
        "connected":    False,
        "thread":       None,
        "logs":         [],
        "total":        0,
        "errors":       0,
        "unknown":      0,
        "last_barcode": None,
    }


def _is_duplicate(device_id: int, barcode: str, sig=None) -> bool:
    """
    Return True if this (device_id, barcode) was already saved
    within DEDUP_WINDOW seconds — i.e. it's a retransmit, skip it.
    If not a duplicate, record the timestamp and return False.
    Also prunes expired entries to keep the cache small.

    `sig` identifies WHAT was sent (which parameters and values). Some analysers
    (Maglumi X3) send each test of one sample as its own transmission with the
    same barcode — TSH, TT3, TT4 within seconds — so the barcode alone would
    wrongly drop the 2nd and 3rd. Same barcode AND same content = a retransmit;
    same barcode with different content = a different test, keep it.
    """
    if not barcode or barcode == "UNKNOWN":
        return False  # never dedup unknown barcodes — might be different samples

    key = (device_id, barcode, sig)
    now = time.monotonic()

    with _dedup_lock:
        # Prune all expired entries first
        expired = [k for k, ts in _dedup_cache.items() if now - ts > DEDUP_WINDOW]
        for k in expired:
            del _dedup_cache[k]

        if key in _dedup_cache:
            return True  # duplicate — seen within the window, skip

        # First occurrence in this window — record and allow
        _dedup_cache[key] = now
        return False


# ── Logging ───────────────────────────────────────────────────

def add_log(device_id: int, msg: str, level: str = "info"):
    """Add a timestamped log entry for a device (keeps last 100)."""
    ts = datetime.datetime.now().strftime("%H:%M:%S")
    entry = {"time": ts, "msg": msg, "level": level}
    with device_lock:
        if device_id not in device_states:
            device_states[device_id] = _default_state()
        device_states[device_id]["logs"].append(entry)
        device_states[device_id]["logs"] = device_states[device_id]["logs"][-100:]
    print(f"[TCP/DEV-{device_id}/{level.upper()}] {msg}")


def add_scan(device_id: int, device_name: str, barcode: str,
             status: str, detail: str, params: int = 0):
    """
    Record a barcode scan attempt to the global scan log.

    status values:
      'success'  — parsed and saved successfully
      'unknown'  — barcode not found in patients table
      'error'    — parse/save exception occurred
    """
    ts = datetime.datetime.now()
    entry = {
        "time":        ts.strftime("%H:%M:%S"),
        "date":        ts.strftime("%Y-%m-%d"),
        "datetime":    ts.isoformat(),
        "device_id":   device_id,
        "device_name": device_name,
        "barcode":     barcode,
        "status":      status,
        "detail":      detail,
        "params":      params,
    }
    with scan_lock:
        scan_log.append(entry)
        # Keep last 500 scans in memory
        if len(scan_log) > 500:
            scan_log.pop(0)


# ── DB helpers ────────────────────────────────────────────────

def get_device(device_id: int):
    db = SessionLocal()
    d  = db.query(DeviceModel).filter(DeviceModel.id == device_id).first()
    db.close()
    return d


def set_device_online(device_id: int, online: bool):
    db = SessionLocal()
    d  = db.query(DeviceModel).filter(DeviceModel.id == device_id).first()
    if d:
        d.is_online = online
        db.commit()
    db.close()


# ── ASTM framing ──────────────────────────────────────────────
# A long ASTM message travels in frames of at most 240 characters. Every frame
# but the last ends with ETB (0x17); only the final one ends with ETX (0x03).
# The analyser will not release the next frame until this side acknowledges the
# one before it, so acknowledging ETX alone stops a long transmission dead at
# the first ETB: the sample's later tests never arrive and the record that
# straddled the break is left cut in half. That is why a biochemistry tube whose
# order asked for fifteen tests came back with eleven and a half, with Urea,
# Triglycerides and Uric Acid missing.
ETB = b'\x17'


def _is_frame_end(chunk: bytes) -> bool:
    """True when the chunk closes a frame: ETB (more to come) or ETX (the last)."""
    return b'\x03' in chunk or ETB in chunk


def _unframe(raw_bytes: bytes) -> str:
    """Join ASTM frames back into the message the analyser meant to send.

    Drops STX and the frame number after it, and ETB/ETX with their two
    checksum characters and the CR LF that follows — the bytes that used to be
    left sitting inside a record, so a value could read "^DEFAU" + "DA" + "2".
    CR between records is kept, because the parser splits records on it, and
    text carrying no framing at all (HL7, or plain records) passes through
    unchanged.
    """
    out = bytearray()
    i, n = 0, len(raw_bytes)
    while i < n:
        b = raw_bytes[i]
        if b == 0x02:                       # STX, then a frame number
            i += 1
            if i < n and chr(raw_bytes[i]).isdigit():
                i += 1
            continue
        if b in (0x17, 0x03):               # ETB / ETX, then checksum, then CR LF
            i += 1
            taken = 0
            while taken < 2 and i < n and chr(raw_bytes[i]) in "0123456789abcdefABCDEF":
                i += 1
                taken += 1
            if i < n and raw_bytes[i] == 0x0d:
                i += 1
            if i < n and raw_bytes[i] == 0x0a:
                i += 1
            continue
        if b in (0x05, 0x06, 0x04):         # ENQ / ACK / EOT are handshake, not data
            i += 1
            continue
        out.append(b)
        i += 1
    return out.decode("ascii", errors="ignore").strip()


# ── Folding a repeat transmission into the tube's existing row ─
# An analyser sends the same sample more than once: the operator reruns a test,
# or dumps a whole date range at the end of the day. Each transmission used to
# become a row of its own, and because a report reads only the newest row for an
# accession, whatever came in the earlier transmission dropped off it — a lipid
# profile whose triglycerides arrived separately printed without them.
#
# A parameter the row does not yet carry is added. One it carries already is
# refreshed from this transmission, because a sample is usually rerun precisely
# when the first reading was not to be trusted, and the analyser is the authority
# on its own figures — with one exception, which is the whole point of the mark:
# a figure a person typed by hand is their judgement, and the machine does not
# get to write over it. Every refusal and every refresh goes to the log, so the
# row never changes shape without saying so.


def _param_key(p: dict) -> str:
    """How one transmission's parameters are lined up against another's.

    Case and surrounding space are ignored. % and # are not: LYM% and LYM# are
    different measurements, and folding them together would lose one of them.
    """
    return (p.get("param") or p.get("name") or "").strip().upper()


def _same_value(a, b) -> bool:
    """True when two readings of one parameter say the same thing.

    Compared as numbers where both are numbers, because an analyser is not
    consistent about trailing zeros — 3.2 and 3.20 are one reading, not two.
    """
    sa = ("" if a is None else str(a)).strip()
    sb = ("" if b is None else str(b)).strip()
    if sa.upper() == sb.upper():
        return True
    try:
        return float(sa) == float(sb)
    except (TypeError, ValueError):
        return False


def _merge_into_existing(db, device_id: int, barcode: str, patient, parsed: dict,
                         raw_data: str):
    """Fold this transmission into the row this tube already has.

    Missing parameters are added, changed ones are refreshed, and any parameter
    carrying the hand-typed mark is left exactly as it stands.

    Returns (result_id, added, refreshed, patient_name) when it has taken charge
    of the transmission, or None to mean "save it the ordinary way" — for an
    unknown barcode, a tube with no row yet, or a reading from another machine.
    """
    # Same two lookups the ordinary save path runs after its insert, repeated
    # here rather than shared, so that path keeps working exactly as it does.
    resolved_accession = None
    resolved_patient_id = patient.id if patient else None

    row = db.execute(text("""
        SELECT bi.accession_number, b.patient_id
        FROM bill_items bi JOIN bills b ON b.id = bi.bill_id
        WHERE bi.accession_number = :code
        ORDER BY bi.id DESC LIMIT 1
    """), {"code": barcode}).fetchone()

    if row:
        resolved_accession, resolved_patient_id = row[0], row[1]
    elif patient:
        row2 = db.execute(text("""
            SELECT bi.accession_number
            FROM bill_items bi JOIN bills b ON b.id = bi.bill_id
            WHERE b.patient_id = :pid AND bi.accession_number IS NOT NULL
            ORDER BY bi.id DESC LIMIT 1
        """), {"pid": patient.id}).fetchone()
        if row2:
            resolved_accession = row2[0]

    if not resolved_accession or not resolved_patient_id:
        return None             # no tube to merge into — save it normally

    # Only ever into rows from the SAME machine. A tube's electrolytes come off
    # the EC 90 and its biochemistry off the XL 200, and a reference range is
    # looked up against the device the reading came from: moving a reading onto
    # another machine's row would print it against the wrong range.
    #
    # Every row for this tube is read, not just the newest, because a machine
    # need not put a sample in one row: the Maglumi X3 sends TSH, TT3 and TT4 as
    # three transmissions seconds apart, so the tube sits across three rows with
    # one reading each. A reading is refreshed in whichever row already holds it
    # — adding it to the newest row instead would leave the same test on the
    # report twice, once from each row.
    rows = db.execute(text("""
        SELECT id, parsed_data, raw_data
        FROM lab_results
        WHERE accession_number = :acc AND device_id = :did AND patient_id = :pid
        ORDER BY id
    """), {"acc": resolved_accession, "did": device_id,
           "pid": resolved_patient_id}).fetchall()

    tube = []                       # [rid, stored dict, raw text, parameter list]
    for r in rows or []:
        stored = r[1]
        if isinstance(stored, str):
            stored = json.loads(stored)
        if not isinstance(stored, dict):
            continue
        ps = stored.get("parameters")
        if isinstance(ps, list):
            tube.append([r[0], stored, r[2], ps])

    if not tube:
        return None             # first transmission for this tube — save it normally

    where = {}                      # parameter name -> (which row, which position)
    for ri, (_rid, _stored, _raw, ps) in enumerate(tube):
        for pi, p in enumerate(ps):
            k = _param_key(p)
            if k and k not in where:
                where[k] = (ri, pi)

    incoming = {}
    for p in (parsed.get("parameters") or []):
        k = _param_key(p)
        if k and k not in incoming:
            incoming[k] = p

    nm = db.execute(text("SELECT patient_name FROM patients WHERE id = :pid"),
                    {"pid": resolved_patient_id}).fetchone()
    patient_name = nm[0] if nm else None
    newest_rid = tube[-1][0]

    # Where this transmission sends the same figure the tube already holds, or
    # sends nothing for it, the stored reading is left alone. Where it disagrees,
    # the analyser's figure replaces it — unless a person typed that figure,
    # which is the one case the machine does not get to overrule.
    touched, refreshed, added = set(), 0, 0
    for k, inc in incoming.items():
        if k in where:
            ri, pi = where[k]
            p = tube[ri][3][pi]
            if _same_value(p.get("value"), inc.get("value")):
                continue
            if p.get("edited"):
                add_log(device_id,
                    f"🔒 {barcode}: {k} stays {p.get('value')} — typed by hand; the "
                    f"machine's {inc.get('value')} was not written over it", "info")
                continue
            # Take the analyser's fields over the stored ones, but keep what the
            # row has gained since (a calculated marker, a pick list), which the
            # analyser knows nothing about.
            fresh = dict(p)
            fresh.update({kk: vv for kk, vv in inc.items() if vv is not None})
            if p.get("flag_manual"):
                # A flag a person set by hand is their judgement, not the machine's.
                fresh["flag"] = p.get("flag")
                fresh["flag_manual"] = p["flag_manual"]
            tube[ri][3][pi] = fresh
            touched.add(ri)
            refreshed += 1
            add_log(device_id,
                f"🔄 {barcode}: {k} updated {p.get('value')} → {inc.get('value')} "
                f"in Result #{tube[ri][0]}", "info")
        else:
            tube[-1][3].append(inc)
            touched.add(len(tube) - 1)
            added += 1

    if not touched:
        # Every reading is already on the tube and they all agree, so there is
        # nothing worth writing — a second row would only repeat what is there.
        # A transmission did arrive, though, and before merging that meant an
        # insert, whose trigger carried the test from received to tested. So
        # the accession is written back over itself on the newest row: the row
        # is left exactly as it stands and trg_advance_status_on_result fires,
        # which keeps a resent sample moving on as it always did.
        try:
            db.execute(text("UPDATE lab_results SET accession_number = :acc WHERE id = :id"),
                       {"acc": resolved_accession, "id": newest_rid})
            db.commit()
        except Exception:
            db.rollback()      # the status nudge is a convenience, never the point
        return (newest_rid, 0, 0, patient_name)

    stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for ri in sorted(touched):
        row_id, stored, stored_raw, ps = tube[ri]
        stored["parameters"] = ps

        # Keep what the machine actually sent, for when a value has to be traced.
        joined_raw = stored_raw or ""
        if raw_data and raw_data not in joined_raw:
            joined_raw = f"{joined_raw}\n\n--- merged {stamp} ---\n{raw_data}".strip()

        # accession_number is set to the value it already holds, so nothing
        # about the row changes — but the database's trg_advance_status_on_result
        # is declared AFTER INSERT OR UPDATE OF accession_number, and Postgres
        # fires an UPDATE OF trigger on the columns NAMED in SET whether or not
        # their value moves. Writing a new row used to fire it on the insert and
        # carry the test from received to tested; merging updates a row instead,
        # so without this a sample put back for a rerun would have its figures
        # come back while the test itself stayed stuck at received.
        db.execute(text("""
            UPDATE lab_results
            SET parsed_data      = CAST(:pd AS json),
                test_name        = :tn,
                raw_data         = :raw,
                accession_number = :acc,
                status           = CASE WHEN status = 'pending' THEN 'completed' ELSE status END
            WHERE id = :id
        """), {
            "pd":  json.dumps(stored),
            "tn":  f"{stored.get('device_type', 'Unknown')} ({len(ps)} params)",
            "raw": joined_raw,
            "acc": resolved_accession,
            "id":  row_id,
        })

    db.commit()
    return (newest_rid, added, refreshed, patient_name)



# ── The number arrived in the wrong box ───────────────────────
# The operator types the sample's number into the analyser, and on a machine
# with more than one identifier box it does not always go into the box the LIS
# reads. An Erba H560 run came in with the tube's number (HC64627A) typed into
# Name and an unrelated number in Sample ID, so the transmission was filed under
# a code no patient has and the report stayed empty while the figures sat in the
# database.
#
# This is only ever consulted once the number the analyser sent has matched
# nothing — no patient, no issued accession. The other identifiers in the SAME
# transmission are then checked, and only an EXACT match to an accession number
# that has actually been issued (or to a registered patient barcode) is taken.
# Never a partial match, never a guess, and never anything when two fields point
# at two different tubes, because there is then no telling which one the sample
# came from. Matching nothing leaves the transmission to save without a patient,
# exactly as it does today.


def _accession_from_other_fields(db, parsed: dict, sent_code: str):
    """An identifier elsewhere in this transmission that is on file, or None."""
    SKIP_KEYS = {"protocol", "parsed_at", "device_type", "raw", "raw_data"}
    sent = (sent_code or "").strip().upper()
    seen, codes = set(), []
    for k, v in (parsed or {}).items():
        if k in SKIP_KEYS or not isinstance(v, str):
            continue
        c = v.strip().upper()
        if len(c) < 4 or c in ("UNKNOWN", sent) or c in seen:
            continue
        if not c.replace("-", "").replace("_", "").isalnum():
            continue
        seen.add(c)
        codes.append(c)

    acc_hits, pat_hits = set(), set()
    for c in codes:
        row = db.execute(text(
            "SELECT accession_number FROM bill_items WHERE accession_number = :c LIMIT 1"
        ), {"c": c}).fetchone()
        if row:
            acc_hits.add(row[0])
            continue
        row = db.execute(text(
            "SELECT barcode FROM patients WHERE barcode = :c LIMIT 1"
        ), {"c": c}).fetchone()
        if row:
            pat_hits.add(row[0])

    if len(acc_hits) == 1:
        return acc_hits.pop()
    if not acc_hits and len(pat_hits) == 1:
        return pat_hits.pop()
    return None


# ── Save result ───────────────────────────────────────────────

def save_result(device_id: int, raw_data: str, device_type: str = "Hematology"):
    """
    Parse raw ASTM/HL7 data and save to database.
    Reads device.parser from DB and passes it to auto_parse() so each
    machine uses its own dedicated parser function.
    Tracks:
      - success  → result saved, patient found
      - unknown  → result saved but patient not in DB (barcode unknown)
      - error    → parse or DB error
    """
    device = get_device(device_id)
    device_name   = device.name        if device else f"Device {device_id}"
    device_parser = getattr(device, "parser", None) if device else None  # e.g. "erba_xl200"
    patient_name  = None  # Initialize before try block

    try:
        parsed  = auto_parse(raw_data, device_type, parser=device_parser)
        barcode = parsed.get("barcode") or "UNKNOWN"
        params  = len(parsed.get("parameters", []))

        # ── QC / Control sample filter ────────────────────────
        # Skip calibration/control samples — they are not patient results.
        # Patterns: BIORAD, QC, CONTROL, CAL, CALIBRATOR (case-insensitive)
        QC_PREFIXES = ("BIORAD", "QC", "CONTROL", "CAL", "CALIBRAT", "CTRL")
        if any(barcode.upper().startswith(p) for p in QC_PREFIXES):
            add_log(device_id,
                f"🧪 QC sample ignored — Barcode: {barcode} (control/calibration)",
                "info")
            return None
        # ─────────────────────────────────────────────────────

        # ── Deduplication ─────────────────────────────────────
        sig = tuple(sorted((str(p.get("param") or p.get("name")), str(p.get("value")))
                           for p in (parsed.get("parameters") or [])))
        if _is_duplicate(device_id, barcode, sig):
            add_log(device_id,
                f"⏭️ Duplicate skipped — Barcode: {barcode} already saved within {DEDUP_WINDOW}s",
                "warn")
            add_scan(device_id, device_name, barcode, "duplicate",
                f"Skipped retransmit of {barcode} (within {DEDUP_WINDOW}s window)", params)
            return None
        # ─────────────────────────────────────────────────────

        db      = SessionLocal()
        patient = db.query(Patient).filter(Patient.barcode == barcode).first()

        # ── The number the analyser sent belongs to nobody ────
        # Only then is the rest of the transmission looked at (see
        # _accession_from_other_fields above). Everything below — the merge, the
        # insert, the accession resolution — then runs exactly as it does for a
        # sample whose number arrived in the box the LIS reads. A failure here
        # changes nothing: the transmission goes on to save as it would have.
        if not patient:
            try:
                known = db.execute(text(
                    "SELECT 1 FROM bill_items WHERE accession_number = :c LIMIT 1"
                ), {"c": barcode}).fetchone()
                if not known:
                    alt = _accession_from_other_fields(db, parsed, barcode)
                    if alt:
                        add_log(device_id,
                            f"🔎 {barcode} is on no patient — this transmission also "
                            f"carries {alt}, which is on file; filing it under that",
                            "info")
                        barcode = alt
                        patient = db.query(Patient).filter(Patient.barcode == barcode).first()
            except Exception as recover_error:
                db.rollback()
                add_log(device_id,
                    f"⚠️ Could not check this transmission's other fields "
                    f"({recover_error}) — carrying on with {barcode}", "warn")

        # ── Repeat transmission for a tube already on file ────
        # Adds only what the row is missing; anything else drops through to the
        # ordinary save below, which is untouched. A failure here does the same,
        # so the result is stored either way.
        merged = None
        try:
            merged = _merge_into_existing(db, device_id, barcode, patient, parsed, raw_data)
        except Exception as merge_error:
            db.rollback()
            merged = None
            add_log(device_id,
                f"⚠️ Could not merge into the existing result ({merge_error}) "
                f"— saving as a new result", "warn")

        if merged:
            m_rid, m_added, m_updated, m_name = merged
            db.close()
            with device_lock:
                if device_id in device_states:
                    device_states[device_id]["total"]        += 1
                    device_states[device_id]["last_barcode"]  = barcode
            if m_added or m_updated:
                what = []
                if m_added:
                    what.append(f"{m_added} added")
                if m_updated:
                    what.append(f"{m_updated} updated")
                add_log(device_id,
                    f"➕ Result #{m_rid} — {', '.join(what)} — "
                    f"Barcode: {barcode} — Patient: {m_name}", "success")
                add_scan(device_id, device_name, barcode, "success",
                    f"Merged into Result #{m_rid} for {m_name} ({', '.join(what)})",
                    params)
            else:
                add_log(device_id,
                    f"⏭️ Already recorded in Result #{m_rid} — Barcode: {barcode} "
                    f"— nothing new to add", "info")
                add_scan(device_id, device_name, barcode, "duplicate",
                    f"All {params} parameter(s) already present in Result #{m_rid}", params)
            return m_rid
        # ─────────────────────────────────────────────────────

        result  = LabResult(
            patient_id  = patient.id if patient else None,
            device_id   = device_id,
            barcode     = barcode,
            test_name   = f"{parsed.get('device_type', 'Unknown')} ({params} params)",
            raw_data    = raw_data,
            parsed_data = parsed,
            status      = "completed",
        )
        db.add(result)
        db.commit()
        rid = result.id

        # ── Accession-number resolution (raw SQL — this app has no BillItem model,
        # and its own LabResult class has no accession_number column, but the shared
        # production DB's lab_results table does; UPDATE by column name reaches it
        # directly without needing either of those additions here). Mirrors the web
        # backend's services/accession.py: the scanned code might be a specific
        # accession number (e.g. HC58922A) already, or the patient's plain barcode
        # (in which case we take that patient's most recent billed accession). ──
        try:
            resolved_accession = None
            resolved_name = None
            resolved_patient_id = patient.id if patient else None

            row = db.execute(text("""
                SELECT bi.accession_number, b.patient_id
                FROM bill_items bi JOIN bills b ON b.id = bi.bill_id
                WHERE bi.accession_number = :code
                ORDER BY bi.id DESC LIMIT 1
            """), {"code": barcode}).fetchone()

            if row:
                resolved_accession, resolved_patient_id = row[0], row[1]
            elif patient:
                row2 = db.execute(text("""
                    SELECT bi.accession_number
                    FROM bill_items bi JOIN bills b ON b.id = bi.bill_id
                    WHERE b.patient_id = :pid AND bi.accession_number IS NOT NULL
                    ORDER BY bi.id DESC LIMIT 1
                """), {"pid": patient.id}).fetchone()
                if row2:
                    resolved_accession = row2[0]

            if resolved_accession:
                db.execute(text("UPDATE lab_results SET accession_number = :acc WHERE id = :id"),
                           {"acc": resolved_accession, "id": rid})
            if resolved_patient_id and resolved_patient_id != (patient.id if patient else None):
                db.execute(text("UPDATE lab_results SET patient_id = :pid WHERE id = :id"),
                           {"pid": resolved_patient_id, "id": rid})
            # The web app's Results page only lists rows whose tenant_id / branch_id match the
            # logged-in user, and this app's own LabResult insert leaves both empty — so copy
            # them from the patient, otherwise the result is saved but never shows up there.
            if resolved_patient_id:
                db.execute(text("""
                    UPDATE lab_results lr
                    SET tenant_id = p.tenant_id, branch_id = p.branch_id
                    FROM patients p
                    WHERE p.id = :pid AND lr.id = :id
                """), {"pid": resolved_patient_id, "id": rid})
                nm = db.execute(text("SELECT patient_name FROM patients WHERE id = :pid"),
                                {"pid": resolved_patient_id}).fetchone()
                resolved_name = nm[0] if nm else None
            db.commit()
        except Exception:
            db.rollback()   # never let accession resolution break real result ingestion

        # a patient found by barcode OR by accession number both count as found
        patient_name = (patient.patient_name if patient else None) or resolved_name  # Capture BEFORE db.close()
        db.close()

        with device_lock:
            if device_id in device_states:
                device_states[device_id]["total"]        += 1
                device_states[device_id]["last_barcode"]  = barcode

        if patient_name:
            # ✅ Full success — barcode found, result saved
            add_log(device_id,
                f"✅ Saved Result #{rid} — Barcode: {barcode} — Patient: {patient_name} — {params} params",
                "success")
            add_scan(device_id, device_name, barcode, "success",
                f"Result #{rid} saved for {patient_name} — {params} parameters", params)
        else:
            # ⚠️ Unknown barcode — result saved but no patient linked
            with device_lock:
                if device_id in device_states:
                    device_states[device_id]["unknown"] += 1
            add_log(device_id,
                f"⚠️ Barcode NOT FOUND in patients: {barcode} — Result #{rid} saved without patient",
                "warn")
            add_scan(device_id, device_name, barcode, "unknown",
                f"Barcode {barcode} not registered. Result #{rid} saved without patient link.", params)

        return rid

    except Exception as e:
        # ❌ Error — parse or DB failure
        barcode = "UNKNOWN"
        try:
            # Try to extract barcode even from failed parse
            for line in raw_data.split("\n"):
                if line.startswith("O|"):
                    parts = line.split("|")
                    if len(parts) > 3:
                        barcode = parts[3].replace("^", "").strip() or "UNKNOWN"
                    break
        except Exception:
            pass

        with device_lock:
            if device_id in device_states:
                device_states[device_id]["errors"] += 1

        add_log(device_id, f"❌ Processing error — Barcode: {barcode} — {e}", "error")
        add_scan(device_id, device_name, barcode, "error",
            f"Failed to process: {str(e)[:120]}", 0)
        return None



def handle_em200_connection(sock: socket.socket, device_id: int, device_type: str):
    """
    EM200 IP Urine Analyser — persistent connection handler.
    
    Protocol:
    1. Machine connects to us (once, stays connected)
    2. We send ENQ (0x05)
    3. Machine replies ACK (0x06)
    4. Machine sends ASTM frames for each sample
    5. We ACK each frame, machine sends EOT at end
    6. Loop — wait for next sample on same connection
    7. Only exit if machine disconnects
    """
    ENQ = b'\x05'
    ACK = b'\x06'
    EOT = b'\x04'
    ETX = b'\x03'

    try:
        sock.settimeout(10)
        # Step 1: Send ENQ to initiate
        sock.send(ENQ)
        add_log(device_id, "📤 Sent ENQ to EM200", "info")

        # Step 2: Wait for ACK (optional — some connections skip this)
        try:
            ack = sock.recv(1)
            if not ack:
                add_log(device_id, "⚠️ No ACK — machine disconnected", "warn")
                return
            if ack != ACK:
                add_log(device_id, f"⚠️ Expected ACK (06), got: {ack.hex()} — continuing anyway", "warn")
            else:
                add_log(device_id, "✅ Got ACK from EM200 — connection established, waiting for samples...", "info")
        except socket.timeout:
            add_log(device_id, "⚠️ No ACK in 10s — staying connected, waiting for data...", "warn")

        # Step 3: Loop forever — receive samples as they arrive
        sock.settimeout(None)  # no idle timeout — stay connected until the machine disconnects
        while True:
            with device_lock:
                if not device_states.get(device_id, {}).get("running"):
                    break

            raw_bytes = b""
            frame_count = 0

            try:
                while True:
                    chunk = sock.recv(4096)
                    if not chunk:
                        add_log(device_id, "⚠️ Machine disconnected", "warn")
                        return

                    # EM200 sends ENQ before each transmission — reply ACK
                    if chunk == ENQ:
                        sock.send(ACK)
                        continue

                    frame_count += 1
                    if EOT in chunk:
                        raw_bytes += chunk.replace(EOT, b"")
                        sock.send(ACK)
                        break
                    raw_bytes += chunk
                    if _is_frame_end(chunk):
                        sock.send(ACK)

            except socket.timeout:
                add_log(device_id, "⚠️ EM200 idle timeout — disconnected", "warn")
                return

            if raw_bytes:
                raw = _unframe(raw_bytes)
                if raw:
                    add_log(device_id, f"📥 Received {len(raw)} bytes — processing...", "info")
                    save_result(device_id, raw, device_type)
                    add_log(device_id, "⏳ Ready for next sample...", "info")

    except Exception as e:
        add_log(device_id, f"❌ EM200 connection error: {e}", "error")


def handle_xl200_connection(sock: socket.socket, device_id: int, device_type: str):
    """
    XL200 Biochemistry Analyser — persistent bidirectional connection handler.

    Protocol (identical to EM200 — Erba standard bidirectional ASTM):
    1. Machine connects to us (once, stays connected)
    2. We send ENQ (0x05)
    3. Machine replies ACK (0x06)
    4. Machine sends ASTM frames (H/P/O/R/L records)
    5. We ACK each ETX frame
    6. Machine sends EOT — we save result
    7. We send ENQ again — ready for next sample
    8. Loop on same connection until machine disconnects
    """
    ENQ = b'\x05'
    ACK = b'\x06'
    EOT = b'\x04'
    ETX = b'\x03'

    try:
        sock.settimeout(10)

        # Step 1: Send ENQ to initiate
        sock.send(ENQ)
        add_log(device_id, "📤 Sent ENQ to XL200", "info")

        # Step 2: Wait for ACK
        try:
            ack = sock.recv(1)
            if not ack:
                add_log(device_id, "⚠️ No ACK — XL200 disconnected", "warn")
                return
            if ack != ACK:
                add_log(device_id, f"⚠️ Expected ACK (06), got: {ack.hex()} — continuing anyway", "warn")
            else:
                add_log(device_id, "✅ Got ACK from XL200 — ready for samples", "info")
        except socket.timeout:
            add_log(device_id, "⚠️ No ACK in 10s — staying connected, waiting for data...", "warn")

        # Step 3: Loop — receive samples, send ENQ after each EOT
        sock.settimeout(None)  # no idle timeout — stay connected
        while True:
            with device_lock:
                if not device_states.get(device_id, {}).get("running"):
                    break

            raw_bytes = b""

            try:
                while True:
                    chunk = sock.recv(4096)
                    if not chunk:
                        add_log(device_id, "⚠️ XL200 disconnected", "warn")
                        return

                    # XL200 sends ENQ before each new sample transmission
                    if chunk == ENQ:
                        sock.send(ACK)
                        add_log(device_id, "↩️ ENQ received — sent ACK, waiting for frames...", "info")
                        continue

                    if EOT in chunk:
                        raw_bytes += chunk.replace(EOT, b"")
                        sock.send(ACK)  # ACK the EOT
                        break           # Full transmission received

                    raw_bytes += chunk
                    if _is_frame_end(chunk):
                        sock.send(ACK)  # ACK each data frame — ETB as well as ETX

            except socket.timeout:
                add_log(device_id, "⚠️ XL200 idle timeout — disconnected", "warn")
                return

            if raw_bytes:
                raw = _unframe(raw_bytes)
                if raw:
                    add_log(device_id, f"📥 Received {len(raw)} bytes — processing...", "info")
                    save_result(device_id, raw, device_type)
                    add_log(device_id, "⏳ Ready for next sample...", "info")

                    # Send ENQ to signal ready for next transmission
                    try:
                        sock.settimeout(5)
                        sock.send(ENQ)
                        sock.settimeout(None)
                    except Exception:
                        pass  # If send fails, machine will reconnect

    except Exception as e:
        add_log(device_id, f"❌ XL200 connection error: {e}", "error")



def handle_h560_connection(sock, device_id, device_type):
    """
    Erba H560 Hematology Analyser — HL7/MLLP dedicated handler.
    H560 sends HL7 v2.3 data on the keepalive connection when Comm. is clicked
    or after Auto-communication triggers. Keeps connection alive 5 minutes.
    Data format: MLLP framed (0x0b...0x1c 0x0d) HL7 with MSH/PID/OBR/OBX.
    Completely separate from EM200, XL200, EC90 handlers.
    """
    try:
        add_log(device_id, "🔌 H560 connected — listening for HL7 data...", "info")
        sock.settimeout(None)  # no idle timeout — the machine opens this connection and may send at any time (Comm. click, auto-communication); closing it early leaves the H560 unable to send until it reconnects
        raw_bytes = b""

        while True:
            try:
                chunk = sock.recv(4096)
                if not chunk:
                    add_log(device_id, "⚠️ H560 disconnected", "warn")
                    break

                raw_bytes += chunk
                add_log(device_id, f"📦 H560: {len(chunk)}B total:{len(raw_bytes)}B | {chunk[:6].hex()}", "info")

                # HL7 MLLP end marker: 0x1c 0x0d
                if b'\x1c\x0d' in raw_bytes:
                    cleaned = raw_bytes.replace(b'\x0b', b'').replace(b'\x1c\x0d', b'')
                    raw = cleaned.decode("ascii", errors="ignore").strip()
                    if raw:
                        add_log(device_id, f"📥 Received {len(raw)} bytes (HL7) — processing...", "info")
                        save_result(device_id, raw, device_type)
                        add_log(device_id, "⏳ Ready for next sample...", "info")
                    raw_bytes = b""  # Reset for next message on same connection
                    continue

                # ASTM EOT
                if b'\x04' in raw_bytes:
                    raw = _unframe(raw_bytes)
                    if raw:
                        add_log(device_id, f"📥 Received {len(raw)} bytes (ASTM) — processing...", "info")
                        save_result(device_id, raw, device_type)
                        add_log(device_id, "⏳ Ready for next sample...", "info")
                    raw_bytes = b""
                    continue

                # ASTM frame end — send ACK (ETB as well as ETX)
                if _is_frame_end(chunk):
                    try:
                        sock.send(b'\x06')
                    except Exception:
                        pass

            except socket.timeout:
                add_log(device_id, "⏰ H560 idle timeout — closing connection", "info")
                break

    except Exception as e:
        add_log(device_id, f"❌ H560 error: {e}", "error")


def handle_xn330_connection(sock, device_id, device_type):
    """
    Sysmex XN330 Hematology Analyser — ASTM passive listen handler.
    ────────────────────────────────────────────────────────────────
    Protocol (machine-initiated ASTM):
      Machine sends ENQ  -> MediCloud sends ACK
      Machine sends STX frames (H/P/O/R/L, CR-terminated) -> MediCloud ACKs each ETX
      Machine sends EOT  -> MediCloud saves result

    XN330 also sends ENQ->EOT keepalive pings every ~60s (no data).
    """
    ENQ = b'\x05'
    ACK = b'\x06'
    EOT = b'\x04'
    STX = b'\x02'
    ETX = b'\x03'

    try:
        add_log(device_id, "🔌 XN330 connected — listening for ENQ...", "info")
        sock.settimeout(None)

        raw_bytes = b""

        while True:
            with device_lock:
                if not device_states.get(device_id, {}).get("running"):
                    break

            chunk = sock.recv(1)
            if not chunk:
                add_log(device_id, "⚠️ XN330 disconnected", "warn")
                break

            add_log(device_id,
                f"📨 XN330 byte: hex={chunk.hex()} repr={repr(chunk)}", "info")

            if chunk == ENQ:
                sock.send(ACK)
                add_log(device_id, "↩️ ENQ → ACK sent — receiving frames...", "info")
                raw_bytes = b""
                continue

            if chunk == EOT:
                if raw_bytes:
                    add_log(device_id, "✅ EOT received — processing result...", "info")
                    raw = _unframe(raw_bytes)
                    if raw:
                        add_log(device_id, f"📥 {len(raw)} bytes — processing...", "info")
                        add_log(device_id, f"📄 Preview: {repr(raw[:120])}", "info")
                        save_result(device_id, raw, device_type)
                        add_log(device_id, "⏳ Ready for next result...", "info")
                    raw_bytes = b""
                else:
                    add_log(device_id, "💓 Keepalive ping — ready", "info")
                continue

            if chunk in (ETX, ETB):
                raw_bytes += chunk
                try:
                    sock.send(ACK)
                    add_log(device_id, "↩️ frame end → ACK sent", "info")
                except Exception:
                    pass
                continue

            raw_bytes += chunk

    except Exception as e:
        add_log(device_id, f"❌ XN330 error: {e}", "error")
    finally:
        try:
            sock.close()
        except Exception:
            pass


def handle_maglumi_connection(sock, device_id, device_type):
    """
    Snibe Maglumi X3 — Passive listen mode.
    Machine connects and initiates uploads itself (Auto Upload or →LIS Online).

    Protocol (machine-initiated ASTM):
      Machine → ENQ          : ready to send
      MediCloud → ACK        : go ahead
      Machine → STX frames   : ASTM H/P/O/R/L records (CR-terminated inside frames)
      MediCloud → ACK each ETX
      Machine → EOT          : end of transmission → save result

    Key: preserve CR bytes as record separators in raw_bytes so parse_astm()
    can split records correctly. Do NOT replace CR with newline here.
    """
    ENQ = b'\x05'
    ACK = b'\x06'
    EOT = b'\x04'
    STX = b'\x02'
    ETX = b'\x03'

    try:
        add_log(device_id, "🔌 Maglumi X3 connected — listening for data...", "info")
        sock.settimeout(None)  # block forever — machine drives timing

        raw_bytes = b""

        while True:
            with device_lock:
                if not device_states.get(device_id, {}).get("running"):
                    break

            chunk = sock.recv(1)
            if not chunk:
                add_log(device_id, "⚠️ Maglumi disconnected", "warn")
                break

            add_log(device_id,
                f"📨 Maglumi byte: hex={chunk.hex()} repr={repr(chunk)}", "info")

            if chunk == ENQ:
                sock.send(ACK)
                add_log(device_id, "↩️ ENQ → ACK sent — receiving frames...", "info")
                raw_bytes = b""
                continue

            if chunk == EOT:
                add_log(device_id, "✅ EOT received — processing result...", "info")
                if raw_bytes:
                    # Framing goes, CR stays — it separates the records
                    raw = _unframe(raw_bytes)
                    if raw:
                        add_log(device_id, f"📥 {len(raw)} bytes — processing...", "info")
                        add_log(device_id, f"📄 Raw preview: {repr(raw[:120])}", "info")
                        save_result(device_id, raw, device_type)
                        add_log(device_id, "⏳ Ready for next upload...", "info")
                    raw_bytes = b""
                continue

            if chunk in (ETX, ETB):
                raw_bytes += chunk
                try:
                    sock.send(ACK)
                    add_log(device_id, "↩️ frame end → ACK sent", "info")
                except Exception:
                    pass
                continue

            # Accumulate all bytes including CR (record separator) and LF
            raw_bytes += chunk

    except Exception as e:
        add_log(device_id, f"❌ Maglumi error: {e}", "error")
    finally:
        try:
            sock.close()
        except Exception:
            pass
def handle_gh900_connection(sock, device_id, device_type):
    """
    Lifotronic GH-900 HbA1c Analyser — persistent ENQ/ACK handler.
    ────────────────────────────────────────────────────────────────
    Protocol (from official Lifotronic GH-900 Plus LIS document):
      Machine → ENQ (0x05)   : ready to transmit
      MediCloud → ACK (0x06) : go ahead
      Machine → STX frames   : ASTM data (H/P/O/R/L records)
      MediCloud → ACK each ETX frame
      Machine → EOT (0x04)   : end of transmission → save result

    Critical behaviour:
    - The machine holds the TCP connection open indefinitely (keepalive).
    - ENQ is sent ONLY when the operator clicks LIS on a result — which
      may happen seconds or minutes after the connection is established.
    - We must NEVER close this socket due to idle timeout — doing so
      causes the machine to enter a rapid reconnect/retry loop.
    - Socket stays open until the machine disconnects.
    """
    ENQ = b'\x05'
    ACK = b'\x06'
    EOT = b'\x04'
    ETX = b'\x03'
    STX = b'\x02'

    # Idle timeout: after last ETX, if no byte arrives within this many seconds,
    # treat it as end of transmission and save the buffered result.
    IDLE_TIMEOUT = 5  # seconds

    def _save_buffer(buf):
        """Clean and save a raw_bytes buffer. Returns True if data was saved."""
        if not buf:
            return False
        raw = _unframe(buf)
        if raw:
            add_log(device_id, f"📥 Saving {len(raw)} bytes (ASTM)...", "info")
            save_result(device_id, raw, device_type)
            add_log(device_id, "⏳ Ready for next upload...", "info")
            return True
        else:
            add_log(device_id, f"⚠️ No parseable ASCII — hex={buf.hex()}", "warn")
            return False

    try:
        add_log(device_id, "🔌 GH-900 connected — waiting for data (idle timeout=5s after ETX)...", "info")

        raw_bytes = b""
        waiting_for_more = False  # True after first ETX, enables idle timeout

        while True:
            with device_lock:
                if not device_states.get(device_id, {}).get("running"):
                    break

            # Use idle timeout only after we've received at least one ETX frame
            timeout = IDLE_TIMEOUT if waiting_for_more else None
            sock.settimeout(timeout)

            try:
                chunk = sock.recv(1)
            except socket.timeout:
                # No data for IDLE_TIMEOUT seconds after last ETX → save and reset
                add_log(device_id, f"⏱️ Idle timeout after {IDLE_TIMEOUT}s — saving result...", "info")
                _save_buffer(raw_bytes)
                raw_bytes = b""
                waiting_for_more = False
                sock.settimeout(None)  # back to blocking
                continue

            if not chunk:
                add_log(device_id, "⚠️ GH-900 disconnected", "warn")
                # Save any buffered data on disconnect
                if raw_bytes:
                    add_log(device_id, "📦 Saving buffered data on disconnect...", "warn")
                    _save_buffer(raw_bytes)
                break

            # Log every byte received
            add_log(device_id,
                f"📨 GH-900 byte: hex={chunk.hex()} | repr={repr(chunk)}",
                "info")

            if chunk == ENQ:
                # Machine wants to send — if we have buffered data from a previous
                # transmission, save it first before resetting
                if raw_bytes:
                    add_log(device_id, "📦 ENQ received with buffered data — saving previous result...", "info")
                    _save_buffer(raw_bytes)
                    raw_bytes = b""
                sock.send(ACK)
                add_log(device_id, "↩️ ENQ → ACK sent — receiving frames...", "info")
                waiting_for_more = False
                continue

            if chunk == EOT:
                # Explicit end of transmission — process result
                add_log(device_id, "✅ EOT received — processing result...", "info")
                if raw_bytes:
                    add_log(device_id,
                        f"📦 Full transmission: {len(raw_bytes)}B", "info")
                    _save_buffer(raw_bytes)
                    raw_bytes = b""
                waiting_for_more = False
                continue

            if chunk in (ETX, ETB):
                # End of a data frame — ACK it and start idle timer
                raw_bytes += chunk
                try:
                    sock.send(ACK)
                    add_log(device_id, "↩️ ETX → ACK sent", "info")
                except Exception:
                    pass
                waiting_for_more = True  # start idle timeout from now
                continue

            # Regular data byte — accumulate
            raw_bytes += chunk

    except Exception as e:
        add_log(device_id, f"❌ GH-900 error: {e}", "error")


def handle_ec90_connection(sock, device_id, device_type):
    """
    Erba EC 90 Electrolyte Analyser — passive ASTM listen handler.
    ────────────────────────────────────────────────────────────────
    Protocol (machine-initiated ASTM, same shape as XN330 / Maglumi):
      Machine -> ENQ        : ready to send
      MediCloud -> ACK      : go ahead
      Machine -> STX frames : H/P/O/R/L records, CR-terminated
      MediCloud -> ACK each ETX
      Machine -> EOT        : end of transmission -> save result

    Why this exists: port 6100 used to fall through to the generic
    receive_astm() branch, which runs INSIDE the accept loop and blocks it
    for up to 60s per connection. The EC 90 opens a fresh connection about
    once a minute, so a connection carrying real results would sit unaccepted
    in the backlog while the loop was still blocked on the previous, empty
    one — the result never arrived and a 1-byte "UNKNOWN" row was saved
    instead. Handled in its own thread, the accept loop stays free.
    """
    ENQ = b'\x05'
    ACK = b'\x06'
    EOT = b'\x04'
    STX = b'\x02'
    ETX = b'\x03'

    # The EC 90 does not hold a connection open — it reconnects per
    # transmission. A generous idle cap only stops dead threads piling up.
    IDLE_TIMEOUT = None   # unlimited; TCP keepalive (set on accept) reaps genuinely dead peers

    try:
        add_log(device_id, "🔌 EC 90 connected — listening for ENQ...", "info")
        sock.settimeout(IDLE_TIMEOUT)

        raw_bytes = b""

        while True:
            with device_lock:
                if not device_states.get(device_id, {}).get("running"):
                    break

            try:
                chunk = sock.recv(1)
            except socket.timeout:
                add_log(device_id, f"⏰ EC 90 idle {IDLE_TIMEOUT}s — closing this connection", "info")
                break

            if not chunk:
                add_log(device_id, "⚠️ EC 90 disconnected", "warn")
                break

            if chunk == ENQ:
                sock.send(ACK)
                add_log(device_id, "↩️ ENQ → ACK sent — receiving frames...", "info")
                raw_bytes = b""
                continue

            if chunk == EOT:
                if raw_bytes:
                    add_log(device_id, "✅ EOT received — processing result...", "info")
                    # Framing goes, CR stays — it separates the records
                    raw = _unframe(raw_bytes)
                    if raw:
                        add_log(device_id, f"📥 Received {len(raw)} bytes — processing...", "info")
                        save_result(device_id, raw, device_type)
                        add_log(device_id, "⏳ Ready for next sample...", "info")
                    raw_bytes = b""
                else:
                    add_log(device_id, "💓 Keepalive ping — ready", "info")
                continue

            if chunk in (ETX, ETB):
                raw_bytes += chunk
                try:
                    sock.send(ACK)
                except Exception:
                    pass
                continue

            raw_bytes += chunk

    except Exception as e:
        add_log(device_id, f"❌ EC 90 error: {e}", "error")
    finally:
        try:
            sock.close()
        except Exception:
            pass


def receive_astm(sock: socket.socket, timeout: int = 30) -> str:
    """
    Read ASTM data from socket with ENQ/ACK handshake support.
    
    Erba EC90 protocol:
    1. Machine sends ENQ (0x05)
    2. We respond ACK (0x06)
    3. Machine sends STX-framed data frames
    4. We ACK each frame
    5. Machine sends EOT (0x04)
    
    Also handles simple ASTM without ENQ/ACK.
    """
    ENQ = b'\x05'
    ACK = b'\x06'
    EOT = b'\x04'
    STX = b'\x02'
    ETX = b'\x03'

    raw_bytes = b""
    sock.settimeout(timeout)
    
    try:
        # Read first byte to check if it's ENQ
        first = sock.recv(1)
        if not first:
            return ""
        
        if first == ENQ:
            # ENQ/ACK mode — send ACK and receive frames
            sock.send(ACK)
            
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                
                # EOT = end of transmission
                if EOT in chunk:
                    raw_bytes += chunk.replace(EOT, b"")
                    break
                
                raw_bytes += chunk

                # A frame has closed (ETB or ETX) — acknowledge it
                if _is_frame_end(chunk):
                    sock.send(ACK)
                    
        else:
            # Non-ENQ mode — read normally
            raw_bytes = first
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                raw_bytes += chunk
                decoded = raw_bytes.decode("ascii", errors="ignore")
                if "L|1|N" in decoded or EOT in chunk:
                    break
                    
    except socket.timeout:
        pass
    except Exception:
        pass

    return _unframe(raw_bytes)


# ── MODE 1: CLIENT — MediCloud connects TO machine ────────────

def receive_astm_with_first_byte(sock: socket.socket, first: bytes) -> str:
    """Like receive_astm but first byte already read."""
    ENQ = b'\x05'
    ACK = b'\x06'
    EOT = b'\x04'
    ETX = b'\x03'
    raw_bytes = b""
    sock.settimeout(30)
    try:
        if first == ENQ:
            sock.send(ACK)
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                if EOT in chunk:
                    raw_bytes += chunk.replace(EOT, b"")
                    break
                raw_bytes += chunk
                if _is_frame_end(chunk):
                    sock.send(ACK)
        else:
            raw_bytes = first
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                raw_bytes += chunk
                decoded = raw_bytes.decode("ascii", errors="ignore")
                if "L|1|N" in decoded or EOT in chunk:
                    break
    except Exception:
        pass
    return _unframe(raw_bytes)

def client_thread_fn(device_id: int, ip: str, port: int, device_type: str, retry: int):
    add_log(device_id, f"🔵 CLIENT MODE — Will connect to {ip}:{port}", "info")

    while True:
        with device_lock:
            if not device_states.get(device_id, {}).get("running"):
                break
        try:
            add_log(device_id, f"🔗 Connecting to {ip}:{port}...", "info")
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(10)
            sock.connect((ip, port))

            with device_lock:
                if device_id in device_states:
                    device_states[device_id]["connected"] = True
            set_device_online(device_id, True)
            add_log(device_id, f"🟢 Connected to {ip}:{port}", "success")
            add_log(device_id, "⏳ Waiting for sample...", "info")

            sock.settimeout(300)
            while True:
                with device_lock:
                    if not device_states.get(device_id, {}).get("running"):
                        break
                try:
                    # Just wait — H560 will push data after validation
                    sock.settimeout(120)
                    try:
                        incoming = sock.recv(4096)
                        if not incoming:
                            add_log(device_id, "⚠️ Connection closed by machine", "warn")
                            break
                        add_log(device_id, f"🔍 H560 sent: {incoming.hex()} | {repr(incoming[:60])}", "info")
                        raw = receive_astm_with_first_byte(sock, incoming[:1])
                        if len(incoming) > 1:
                            raw = incoming.decode("ascii", errors="ignore") + raw
                        if raw.strip():
                            add_log(device_id, f"📥 Received {len(raw)} bytes — processing...", "info")
                            save_result(device_id, raw, device_type)
                            add_log(device_id, "⏳ Ready for next sample...", "info")
                    except socket.timeout:
                        add_log(device_id, "⚠️ Connection closed by machine", "warn")
                        break

                    first = sock.recv(1)
                    if not first:
                        add_log(device_id, "⚠️ Connection closed by machine", "warn")
                        break

                    add_log(device_id, f"🔍 H560 response: {first.hex()} ({repr(first)})", "info")

                    raw = receive_astm_with_first_byte(sock, first)
                    if raw:
                        add_log(device_id, f"📥 Received {len(raw)} bytes — processing...", "info")
                        save_result(device_id, raw, device_type)
                        add_log(device_id, "⏳ Ready for next sample...", "info")
                    else:
                        # Wait before sending next ENQ
                        import time as _time
                        _time.sleep(5)

                except socket.timeout:
                    add_log(device_id, "⚠️ Connection closed by machine", "warn")
                    break

            sock.close()

        except ConnectionRefusedError:
            add_log(device_id, f"❌ Connection refused at {ip}:{port} — machine ON? LIS mode enabled?", "error")
        except socket.timeout:
            add_log(device_id, f"⏱️ Connection timeout to {ip}:{port}", "warn")
        except Exception as e:
            add_log(device_id, f"❌ Error: {e}", "error")

        with device_lock:
            if device_id in device_states:
                device_states[device_id]["connected"] = False
        set_device_online(device_id, False)

        with device_lock:
            if not device_states.get(device_id, {}).get("running"):
                break

        add_log(device_id, f"🔄 Reconnecting in {retry}s...", "info")
        for _ in range(retry):
            time.sleep(1)
            with device_lock:
                if not device_states.get(device_id, {}).get("running"):
                    break

    with device_lock:
        if device_id in device_states:
            device_states[device_id]["connected"] = False
            device_states[device_id]["running"]   = False
    set_device_online(device_id, False)
    add_log(device_id, "⏹ Client stopped", "warn")


# ── MODE 2: SERVER — Machine connects TO MediCloud ────────────

def server_thread_fn(device_id: int, port: int, device_type: str):
    global server_sockets
    add_log(device_id, f"🟢 SERVER MODE — Listening on port {port}", "info")

    try:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("0.0.0.0", port))
        srv.listen(5)
        srv.settimeout(1.0)
        server_sockets[port] = srv

        while True:
            with device_lock:
                if not device_states.get(device_id, {}).get("running"):
                    break
            try:
                conn, addr = srv.accept()
            except socket.timeout:
                continue
            except OSError as e:
                # Only a DEAD listening socket ends the loop. These three mean
                # the socket itself is gone (Disconnect closed it, or a restart
                # took the port), so accept() can only raise the same error
                # again — looping on it floods the log with hundreds of
                # identical "[Errno 9] Bad file descriptor" lines in a second.
                # Everything else (a client that vanished mid-accept, a
                # momentary resource limit) is transient, so keep listening
                # exactly as before.
                if e.errno in (errno.EBADF, errno.ENOTSOCK, errno.EINVAL):
                    if device_states.get(device_id, {}).get("running"):
                        add_log(device_id, f"❌ Listener closed ({e}) — stopping", "error")
                    break
                if device_states.get(device_id, {}).get("running"):
                    add_log(device_id, f"⚠️ Accept failed ({e}) — still listening", "warn")
                continue

            try:
                # Keep the link open indefinitely, but let the OS notice a machine that
                # vanished without closing (power cut, cable pulled) so its thread ends.
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                with device_lock:
                    if device_id in device_states:
                        device_states[device_id]["connected"] = True
                set_device_online(device_id, True)
                add_log(device_id, f"🔌 Machine connected from {addr[0]}:{addr[1]}", "success")

                # Route to correct handler based on port
                if port == 6006:
                    # EM200: persistent ENQ-first connection
                    handle_em200_connection(conn, device_id, device_type)
                    add_log(device_id, "⏳ Waiting for EM200 to reconnect...", "info")
                elif port == 5001:
                    # XL200: persistent ENQ-first connection (bidirectional)
                    handle_xl200_connection(conn, device_id, device_type)
                    add_log(device_id, "⏳ Waiting for XL200 to reconnect...", "info")
                elif port == 5005:
                    # H560: run in thread — keepalive + data connections come simultaneously
                    threading.Thread(
                        target=handle_h560_connection,
                        args=(conn, device_id, device_type),
                        daemon=True
                    ).start()
                    continue  # Don't close conn — thread owns it
                elif port in (7777, 8080):
                    # GH-900: run in thread so new connections can be accepted
                    threading.Thread(
                        target=handle_gh900_connection,
                        args=(conn, device_id, device_type),
                        daemon=True
                    ).start()
                    continue  # Don't close conn — thread owns it
                elif port == 5003:
                    # Maglumi X3: passive ASTM listen
                    threading.Thread(
                        target=handle_maglumi_connection,
                        args=(conn, device_id, device_type),
                        daemon=True
                    ).start()
                    continue  # Don't close conn — thread owns it
                elif port == 6100:
                    # Erba EC 90: passive ASTM listen — threaded, so a connection
                    # that carries no data never blocks the next one
                    threading.Thread(
                        target=handle_ec90_connection,
                        args=(conn, device_id, device_type),
                        daemon=True
                    ).start()
                    continue  # Don't close conn — thread owns it
                elif port == 5002:
                    # Sysmex XN330: passive ASTM listen with ENQ/ACK
                    threading.Thread(
                        target=handle_xn330_connection,
                        args=(conn, device_id, device_type),
                        daemon=True
                    ).start()
                    continue  # Don't close conn — thread owns it
                else:
                    # All other devices: standard receive
                    raw = receive_astm(conn, timeout=60)
                    if raw:
                        add_log(device_id, f"📥 Received {len(raw)} bytes — processing...", "info")
                        save_result(device_id, raw, device_type)
                        add_log(device_id, "⏳ Waiting for next sample...", "info")

                conn.close()
                with device_lock:
                    if device_id in device_states:
                        device_states[device_id]["connected"] = False
                set_device_online(device_id, False)

            except Exception as e:
                if device_states.get(device_id, {}).get("running"):
                    add_log(device_id, f"❌ Connection error: {e}", "error")

    except Exception as e:
        add_log(device_id, f"❌ Server error: {e}", "error")
    finally:
        try:
            srv.close()
        except Exception:
            pass
        if port in server_sockets:
            del server_sockets[port]

    with device_lock:
        if device_id in device_states:
            device_states[device_id]["running"]   = False
            device_states[device_id]["connected"] = False
    set_device_online(device_id, False)
    add_log(device_id, "⏹ Server stopped", "warn")


# ── Public API ────────────────────────────────────────────────

def connect_device(device_id: int, retry: int = 10):
    device = get_device(device_id)
    if not device:
        return False, "Device not found"
    with device_lock:
        if device_id not in device_states:
            device_states[device_id] = _default_state()
        if device_states[device_id]["running"]:
            return False, "Already running"
        device_states[device_id]["running"]   = True
        device_states[device_id]["connected"] = False
        device_states[device_id]["logs"]      = []

    if not device.is_client:
        t = threading.Thread(
            target=client_thread_fn,
            args=(device_id, device.ip_address, device.port, device.device_type, retry),
            daemon=True,
        )
    else:
        t = threading.Thread(
            target=server_thread_fn,
            args=(device_id, device.port, device.device_type),
            daemon=True,
        )

    with device_lock:
        device_states[device_id]["thread"] = t
    t.start()
    mode = "client" if not device.is_client else "server"
    return True, f"Started {mode} thread for {device.name}"


def disconnect_device(device_id: int):
    with device_lock:
        if device_id in device_states:
            device_states[device_id]["running"]   = False
            device_states[device_id]["connected"] = False
    device = get_device(device_id)
    if device and device.is_client and device.port in server_sockets:
        try:
            server_sockets[device.port].close()
        except Exception:
            pass
    set_device_online(device_id, False)
    add_log(device_id, "⏹ Disconnected by user", "warn")


def connect_all(retry: int = 10):
    db      = SessionLocal()
    devices = db.query(DeviceModel).all()
    db.close()
    results = []
    for d in devices:
        ok, msg = connect_device(d.id, retry)
        results.append({"device_id": d.id, "name": d.name,
                         "status": "started" if ok else "error", "message": msg})
    return results


def disconnect_all():
    db      = SessionLocal()
    devices = db.query(DeviceModel).all()
    db.close()
    for d in devices:
        disconnect_device(d.id)


def get_device_state(device_id: int) -> dict:
    with device_lock:
        return device_states.get(device_id, _default_state())


def get_all_states() -> dict:
    with device_lock:
        return {
            did: {
                "running":      s["running"],
                "connected":    s["connected"],
                "total":        s["total"],
                "errors":       s["errors"],
                "unknown":      s["unknown"],
                "last_barcode": s["last_barcode"],
                "logs":         s["logs"][-20:],
            }
            for did, s in device_states.items()
        }


def get_scan_log(limit: int = 100) -> list:
    """Return recent scan log entries, newest first."""
    with scan_lock:
        return list(reversed(scan_log[-limit:]))


def get_scan_summary() -> dict:
    """Return today's scan counts grouped by status."""
    today = datetime.date.today().isoformat()
    with scan_lock:
        today_scans = [s for s in scan_log if s["date"] == today]
    return {
        "today":     today,
        "total":     len(today_scans),
        "success":   sum(1 for s in today_scans if s["status"] == "success"),
        "unknown":   sum(1 for s in today_scans if s["status"] == "unknown"),
        "error":     sum(1 for s in today_scans if s["status"] == "error"),
        "duplicate": sum(1 for s in today_scans if s["status"] == "duplicate"),
        "scans":     list(reversed(today_scans)),
    }
