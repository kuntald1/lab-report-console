"""
MediCloud Multi-Device TCP Manager
===================================
Connects to ALL devices simultaneously — exactly like LiveHealth.
Each device runs in its own background thread.
IsClient: false = MediCloud connects TO the machine (this lab's mode).
IsClient: true  = Machine connects TO MediCloud.
"""

import socket
import threading
import time
import datetime
from database import SessionLocal
from models.models import LabResult, Patient, Device as DeviceModel
from parsers.astm_parser import auto_parse

# ── Per-device state ────────────────────────────────────────────────────────
# device_id → { running, connected, thread, logs, total }
device_states = {}
device_lock   = threading.Lock()

# Global server socket for server-mode devices
server_sockets = {}   # port → socket


# ── Logging ──────────────────────────────────────────────────────────────────
def add_log(device_id: int, msg: str, level: str = "info"):
    ts = datetime.datetime.now().strftime("%H:%M:%S")
    entry = {"time": ts, "msg": msg, "level": level}
    with device_lock:
        if device_id not in device_states:
            device_states[device_id] = _default_state()
        device_states[device_id]["logs"].append(entry)
        # keep last 100
        device_states[device_id]["logs"] = device_states[device_id]["logs"][-100:]
    print(f"[TCP/DEV-{device_id}/{level.upper()}] {msg}")


def _default_state():
    return {
        "running":   False,
        "connected": False,
        "thread":    None,
        "logs":      [],
        "total":     0,
        "last_barcode": None,
    }


# ── DB helpers ────────────────────────────────────────────────────────────────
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

def _merge_key(p) -> str:
    """Comparable form of a parameter's name, so "ALPU" and "alpu " are one row.

    % and # are kept, because NEU% and NEU# are two different parameters on a
    haematology tube and must never fold into each other.
    """
    s = str((p or {}).get("param") or (p or {}).get("name") or "")
    return "".join(ch for ch in s.upper() if ch.isalnum() or ch in "%#")


def _merge_into_existing(db, accession_number, patient, parsed, raw_data, test_name):
    """Fold this transmission into the tube's existing result row and return it,
    or None when there is none to fold into and a new row has to be created.

    An analyser that sends each test of a sample as its own message — and a lab
    that re-sends a date range from the machine — leave one tube carrying
    several result rows. The report reads ONE row per accession, so whatever
    sits in the others never reaches the printed report: a Triglycerides that
    arrived in a message of its own simply disappeared from the Lipid Profile.

    A value somebody has already corrected by hand is never overwritten.
    """
    if not accession_number:
        return None
    q = db.query(LabResult).filter(LabResult.accession_number == accession_number)
    if patient is not None:
        q = q.filter((LabResult.patient_id == patient.id) | (LabResult.patient_id.is_(None)))
    prev = q.order_by(LabResult.id.desc()).first()
    if prev is None:
        return None

    old  = dict(prev.parsed_data or {})
    rows = list(old.get("parameters") or [])
    seen = {}
    for i, r in enumerate(rows):
        k = _merge_key(r)
        if k:
            seen.setdefault(k, i)

    for p in (parsed.get("parameters") or []):
        k = _merge_key(p)
        if not k or k not in seen:
            if k:
                seen[k] = len(rows)
            rows.append(p)
            continue
        cur = rows[seen[k]]
        if cur.get("edited"):
            continue                      # a hand-corrected value stands
        keep = {x: cur[x] for x in ("edited", "flag_manual") if x in cur}
        rows[seen[k]] = {**p, **keep}

    old["parameters"] = rows
    prev.parsed_data  = old               # json column: reassign, never mutate in place
    base = test_name.split(" (")[0] if " (" in test_name else test_name
    prev.test_name = f"{base} ({len(rows)} params)"
    if raw_data:
        prev.raw_data = ((prev.raw_data or "") + "\n" + raw_data).strip()
    if prev.patient_id is None and patient is not None:
        prev.patient_id = patient.id
    if prev.status in (None, "", "pending"):
        prev.status = "completed"
    db.commit()
    return prev


def save_result(device_id: int, raw_data: str, device_type: str = "Hematology"):
    try:
        parsed  = auto_parse(raw_data, device_type)
        barcode = parsed.get("barcode") or "UNKNOWN"
        db      = SessionLocal()
        test_name = f"{parsed.get('device_type','Unknown')} ({len(parsed.get('parameters',[]))} params)"
        try:
            from services.accession import resolve_patient_and_accession
            patient, accession_number = resolve_patient_and_accession(db, barcode, test_name)
        except Exception:
            patient, accession_number = db.query(Patient).filter(Patient.barcode == barcode).first(), None
        merged = None
        try:
            merged = _merge_into_existing(db, accession_number, patient, parsed,
                                          raw_data, test_name)
        except Exception as me:
            db.rollback()
            add_log(device_id, f"⚠️ Merge skipped ({me}) — saving as a new row", "info")
        if merged is not None:
            result = merged
        else:
            result  = LabResult(
                patient_id  = patient.id if patient else None,
                device_id   = device_id,
                barcode     = barcode,
                accession_number = accession_number,
                test_name   = test_name,
                raw_data    = raw_data,
                parsed_data = parsed,
                status      = "completed"
            )
            db.add(result)
            db.commit()
        rid = result.id
        # Phase 2: auto-record a 'resulted' sample_event for TAT (never breaks ingestion)
        try:
            from services.sample_event_hook import emit_resulted_event
            emit_resulted_event(db, barcode=barcode, patient=patient, device_id=device_id)
        except Exception:
            pass
        db.close()
        with device_lock:
            if device_id in device_states:
                device_states[device_id]["total"]        += 1
                device_states[device_id]["last_barcode"]  = barcode
        _how = "merged into" if merged is not None else "saved as"
        add_log(device_id, f"✅ {_how} Result #{rid} — Barcode: {barcode} — {len(parsed.get('parameters',[]))} parameters", "success")
        return rid
    except Exception as e:
        add_log(device_id, f"❌ Save error: {e}", "error")
        return None


# ── ASTM receive ──────────────────────────────────────────────────────────────
# ASTM E1381 control characters.
_ENQ, _ACK, _STX, _ETX, _ETB, _EOT, _LF = 0x05, 0x06, 0x02, 0x03, 0x17, 0x04, 0x0A


def _astm_ack(sock: socket.socket):
    """Tell the analyser the frame arrived. Never allowed to kill the read."""
    try:
        sock.sendall(bytes([_ACK]))
    except Exception:
        pass


def _astm_more(sock: socket.socket, buf: bytearray) -> bool:
    """Pull the next chunk off the socket. False when the machine hung up."""
    chunk = sock.recv(4096)
    if not chunk:
        return False
    buf.extend(chunk)
    return True


def receive_astm(sock: socket.socket, timeout: int = 300) -> str:
    """Read one ASTM transmission and return the message the analyser sent.

    ASTM breaks a message into frames of at most 240 characters, and the sender
    will not release the next frame until this side acknowledges the one before
    it. Reading the socket without acknowledging therefore collects the first
    frame and nothing else: the analyser retries, gives up, and the rest of the
    sample never arrives. That is why a tube whose order asked for fifteen tests
    came back with eleven and a half — Urea, Triglycerides and Uric Acid sat in
    the frames that were never sent.

    So every frame is acknowledged here and the frames are joined back into the
    message, which also means the read ends on EOT instead of waiting out the
    timeout. An analyser that sends no framing at all (plain HL7 down the
    socket) is unaffected: bytes outside a frame are kept exactly as they come
    and the read still ends on the ASTM terminator record or on the connection
    going quiet, as it always did.
    """
    sock.settimeout(timeout)
    buf    = bytearray()   # read from the socket, not yet consumed
    frames = []            # the assembled message, frame by frame
    plain  = bytearray()   # bytes seen outside any frame
    closed = False
    try:
        while True:
            if not buf:
                if closed or not _astm_more(sock, buf):
                    break
                continue

            b = buf[0]

            if b == _ENQ:                    # the analyser wants to send
                del buf[0]
                _astm_ack(sock)
                continue

            if b == _ACK:                    # stray handshake byte: not data
                del buf[0]
                continue

            if b == _EOT:                    # end of this transmission
                del buf[0]
                if frames or plain.strip():
                    break
                continue

            if b == _STX:                    # a frame: STX num text ETB/ETX sum CR LF
                end = buf.find(bytes([_LF]))
                if end == -1:                # frame still arriving
                    if closed or not _astm_more(sock, buf):
                        closed = True
                        break
                    continue
                body = bytes(buf[1:end + 1])
                del buf[:end + 1]
                if body[:1].isdigit():       # frame number
                    body = body[1:]
                cut = max(body.rfind(bytes([_ETB])), body.rfind(bytes([_ETX])))
                if cut != -1:                # drop ETB/ETX, checksum, CR LF
                    body = body[:cut]
                frames.append(body.decode("ascii", errors="ignore"))
                _astm_ack(sock)
                continue

            # Outside a frame — an analyser that does not frame at all.
            plain.append(b)
            del buf[0]
            if b"L|1|N" in plain:
                break
    except socket.timeout:
        pass
    except Exception:
        pass
    raw = "".join(frames)
    if plain.strip():
        raw += plain.decode("ascii", errors="ignore")
    return raw.strip()


# ── MODE 1: CLIENT — MediCloud connects TO machine (IsClient: false) ──────────
def client_thread_fn(device_id: int, ip: str, port: int, device_type: str, retry: int):
    add_log(device_id, f"🔵 CLIENT MODE — Connecting to {ip}:{port}", "info")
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
            add_log(device_id, "⏳ Waiting for sample to be inserted...", "info")

            while True:
                with device_lock:
                    if not device_states.get(device_id, {}).get("running"):
                        break
                raw = receive_astm(sock, timeout=300)
                if not raw:
                    add_log(device_id, "⚠️ Connection closed by machine", "warn")
                    break
                add_log(device_id, f"📥 Received {len(raw)} bytes — parsing...", "info")
                save_result(device_id, raw, device_type)
                add_log(device_id, "⏳ Ready for next sample...", "info")

            sock.close()
        except ConnectionRefusedError:
            add_log(device_id, f"❌ Machine refused connection at {ip}:{port} — is machine ON?", "error")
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


# ── MODE 2: SERVER — Machine connects TO MediCloud (IsClient: true) ───────────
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
                with device_lock:
                    if device_id in device_states:
                        device_states[device_id]["connected"] = True
                set_device_online(device_id, True)
                add_log(device_id, f"🔌 Machine connected from {addr[0]}:{addr[1]}", "success")
                raw = receive_astm(conn)
                conn.close()
                with device_lock:
                    if device_id in device_states:
                        device_states[device_id]["connected"] = False
                set_device_online(device_id, False)
                if raw:
                    add_log(device_id, f"📥 Received {len(raw)} bytes — parsing...", "info")
                    save_result(device_id, raw, device_type)
                    add_log(device_id, "⏳ Waiting for next sample...", "info")
            except socket.timeout:
                continue
            except Exception as e:
                if device_states.get(device_id, {}).get("running"):
                    add_log(device_id, f"❌ Connection error: {e}", "error")
    except Exception as e:
        add_log(device_id, f"❌ Server error: {e}", "error")
    finally:
        try: srv.close()
        except: pass
        if port in server_sockets:
            del server_sockets[port]
    with device_lock:
        if device_id in device_states:
            device_states[device_id]["running"]   = False
            device_states[device_id]["connected"] = False
    set_device_online(device_id, False)
    add_log(device_id, "⏹ Server stopped", "warn")


# ── Public API ────────────────────────────────────────────────────────────────
def connect_device(device_id: int, retry: int = 10):
    """Start connection for a single device"""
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
        # IsClient: false → MediCloud connects TO machine
        t = threading.Thread(
            target=client_thread_fn,
            args=(device_id, device.ip_address, device.port, device.device_type, retry),
            daemon=True
        )
    else:
        # IsClient: true → wait for machine to connect
        t = threading.Thread(
            target=server_thread_fn,
            args=(device_id, device.port, device.device_type),
            daemon=True
        )

    with device_lock:
        device_states[device_id]["thread"] = t
    t.start()
    return True, f"Started {'client' if not device.is_client else 'server'} for {device.name}"


def disconnect_device(device_id: int):
    """Stop connection for a single device"""
    with device_lock:
        if device_id in device_states:
            device_states[device_id]["running"]   = False
            device_states[device_id]["connected"] = False
    # Close server socket if server mode
    device = get_device(device_id)
    if device and device.is_client and device.port in server_sockets:
        try: server_sockets[device.port].close()
        except: pass
    set_device_online(device_id, False)
    add_log(device_id, "⏹ Disconnected by user", "warn")


def connect_all(retry: int = 10):
    """Connect to ALL devices simultaneously"""
    db      = SessionLocal()
    devices = db.query(DeviceModel).all()
    db.close()
    results = []
    for d in devices:
        ok, msg = connect_device(d.id, retry)
        results.append({"device_id": d.id, "name": d.name, "status": "started" if ok else "error", "message": msg})
    return results


def disconnect_all():
    """Disconnect all devices"""
    db      = SessionLocal()
    devices = db.query(DeviceModel).all()
    db.close()
    for d in devices:
        disconnect_device(d.id)


def get_device_state(device_id: int):
    with device_lock:
        return device_states.get(device_id, _default_state())


def get_all_states():
    with device_lock:
        return {did: {
            "running":      s["running"],
            "connected":    s["connected"],
            "total":        s["total"],
            "last_barcode": s["last_barcode"],
            "logs":         s["logs"][-20:],
        } for did, s in device_states.items()}
