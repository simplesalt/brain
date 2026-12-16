#!/usr/bin/env python3
import contextlib
import datetime
import fcntl
import fnmatch
import glob
import hashlib
import json
import os
import re
import socket
import sys
import tempfile
import time

STATE_DIR = os.environ.get("BUILDER_MESSAGING_STATE_DIR") or os.path.join(tempfile.gettempdir(), "messaging-governance")
SESSIONS_DIR = os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude"), "sessions")
POD_STDOUT = os.environ.get("AGENT_REPORT_STDOUT") or "/proc/1/fd/1"
ACK_SECONDS = int(os.environ.get("BUILDER_MESSAGING_ACK_SECONDS") or 30)
POLL_SECONDS = float(os.environ.get("BUILDER_MESSAGING_POLL_SECONDS") or 5)
RESENDS = int(os.environ.get("BUILDER_MESSAGING_RESENDS") or 5)
REPLY_SECONDS = int(os.environ.get("BUILDER_MESSAGING_REPLY_SECONDS") or 900)
REMINDERS = int(os.environ.get("BUILDER_MESSAGING_REMINDERS") or 3)
HOOKED_FILE = os.environ.get("BUILDER_MESSAGING_HOOKED_FILE") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "policy", "messaging-hooked.json"
)
BIND_SECONDS = int(os.environ.get("BUILDER_MESSAGING_BIND_SECONDS") or 1800)
TRAILER = "Please respond if you are waiting for anything else."
TAG = "[messaging]"
SEND_TOOLS = {"SendMessage"}
PROJECT_TOOLS = {"SendToProject", "SendToProjectContext"}
INBOX_TOOL = "FetchInboxMessage"

ACK_RE = re.compile(r"^\W*ACK\b", re.IGNORECASE)
PROGRESS_RE = re.compile(r"^\W*(?:ACK\b[^\n.!?]*[.!?:]?\s*)?still working\b", re.IGNORECASE)
XSM_RE = re.compile(r"<cross-session-message\b([^>]*)>(.*?)</cross-session-message>", re.DOTALL)
INBOX_RE = re.compile(r"<event\b([^>]*\bsource=\"session-inbox\"[^>]*)>(.*?)(?:</event>|$)", re.DOTALL)
ATTR_RE = re.compile(r"([A-Za-z_][\w-]*)=\"([^\"]*)\"")
FILE_ID_RE = re.compile(r"\bfile_[A-Za-z0-9_]{8,80}\b")
REPLY_TO_RE = re.compile(r"Reply to ((?:bridge|uds|cse|session):\S+?)[.,;]?\s+when done or blocked")
UDS_RE = re.compile(r"^uds:.*/(\d+)\.sock$")
AGENT_ID_RE = re.compile(r"^a[0-9a-f]{8,}$")


def now():
    return time.time()


def iso(ts):
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).isoformat(timespec="seconds")


def parse_ts(value):
    try:
        return datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def log(event, **fields):
    record = {
        "time": iso(now()),
        "level": "info",
        "logger": "messaging",
        "session": (os.environ.get("HOSTNAME") or socket.gethostname()) + "/" + str(fields.pop("session_id", "")),
        "bank": os.environ.get("HINDSIGHT_BANK_ID") or "",
        "msg": event,
    }
    record.update({k: v for k, v in fields.items() if v not in (None, "")})
    try:
        with open(POD_STDOUT, "a") as out:
            out.write(json.dumps(record) + "\n")
    except OSError:
        pass


def safe(session_id):
    return re.sub(r"[^A-Za-z0-9_.-]", "_", session_id)[:128]


@contextlib.contextmanager
def state(session_id):
    os.makedirs(STATE_DIR, exist_ok=True)
    path = os.path.join(STATE_DIR, safe(session_id) + ".json")
    with open(path + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            with open(path) as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            data = {}
        data.setdefault("offset", 0)
        data.setdefault("seen", [])
        data.setdefault("prompt_hashes", {})
        data.setdefault("senders", {})
        data.setdefault("targets", {})
        yield data
        data["seen"] = data["seen"][-500:]
        tmp = f"{path}.{os.getpid()}"
        with open(tmp, "w") as fh:
            json.dump(data, fh)
        os.replace(tmp, path)


def local_sessions():
    found = []
    for path in glob.glob(os.path.join(SESSIONS_DIR, "*.json")):
        try:
            with open(path) as fh:
                found.append(json.load(fh))
        except (OSError, ValueError):
            continue
    return found


def resolve(address="", name="", proc_start=""):
    address = str(address or "").strip()
    name = str(name or "").strip()
    aliases = {a for a in (address, name) if a}
    session_id = ""
    sessions = local_sessions()
    match = UDS_RE.match(address)
    if match:
        pid = int(match.group(1))
        for entry in sessions:
            if entry.get("pid") == pid and (not proc_start or str(entry.get("procStart")) == str(proc_start)):
                session_id = str(entry.get("sessionId") or "")
                if entry.get("bridgeSessionId"):
                    aliases.add("bridge:" + str(entry["bridgeSessionId"]))
                if entry.get("name"):
                    aliases.add(str(entry["name"]))
    elif address.startswith("bridge:"):
        session_id = address
        for entry in sessions:
            if "bridge:" + str(entry.get("bridgeSessionId") or "") == address:
                session_id = str(entry.get("sessionId") or address)
    elif address and not name:
        for entry in sessions:
            if entry.get("name") == address or entry.get("sessionId") == address:
                session_id = str(entry.get("sessionId") or "")
                aliases.add(str(entry.get("messagingSocketPath") and "uds:" + entry["messagingSocketPath"] or ""))
                if entry.get("bridgeSessionId"):
                    aliases.add("bridge:" + str(entry["bridgeSessionId"]))
    if session_id:
        aliases.add(session_id)
    aliases.discard("")
    return {"key": session_id or address or name, "session": session_id, "address": address, "name": name, "aliases": sorted(aliases)}


def hooked_patterns():
    try:
        with open(HOOKED_FILE) as fh:
            return [str(p) for p in json.load(fh).get("sessions") or [] if p]
    except (OSError, ValueError, AttributeError):
        return []


def is_hooked(ident, target):
    target = target or {}
    names = {ident.get("name"), ident.get("address"), target.get("name")}
    names |= set(ident.get("aliases") or []) | set(target.get("aliases") or [])
    names.discard(None)
    names.discard("")
    if any(n.startswith("uds:") for n in names):
        return True
    patterns = hooked_patterns()
    return any(fnmatch.fnmatchcase(n, p) for n in names for p in patterns)


def remote_name(ident):
    address = ident.get("address") or ""
    return bool(address) and not ident.get("session") and not address.startswith(("bridge:", "uds:", "inbox:"))


def bind(data, ident, ts, session_id):
    if not ident["address"].startswith("bridge:") or find(data["senders"], ident)[1] is not None:
        return None
    pending = [
        (t.get("pending_bind") or 0, key, t)
        for key, t in data["targets"].items()
        if t.get("pending_bind") and ts - BIND_SECONDS <= t["pending_bind"] <= ts + 5
    ]
    if not pending:
        return None
    _, key, target = max(pending, key=lambda p: p[0])
    target["pending_bind"] = None
    target["session"] = target.get("session") or ident["session"] or ident["address"]
    target["aliases"] = sorted(set(target.get("aliases") or []) | set(ident["aliases"]))
    log("bound", session_id=session_id, target=target.get("address"), target_session=ident["address"])
    return key


def kind_of(text):
    text = str(text or "")
    if ACK_RE.match(text) and TRAILER not in text and len(text) < 400:
        return "ack"
    if PROGRESS_RE.match(text):
        return "progress"
    if TRAILER in text:
        return "reply"
    return "request"


def body_hash(address, body):
    return hashlib.sha256((str(address) + "\0" + str(body).strip()).encode()).hexdigest()[:24]


def texts(entry):
    out = []
    attachment = entry.get("attachment")
    if isinstance(attachment, dict) and isinstance(attachment.get("prompt"), str):
        out.append(attachment["prompt"])
    message = entry.get("message")
    if isinstance(message, dict) and message.get("role") == "user":
        content = message.get("content")
        if isinstance(content, str):
            out.append(content)
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    out.append(str(block.get("text") or ""))
    return out


def from_text(text, ts, first_prompt=False):
    found = []
    for attrs, body in XSM_RE.findall(text):
        a = dict(ATTR_RE.findall(attrs))
        address = a.get("from") or a.get("from-session") or ""
        found.append({"route": "peer", "address": address, "name": a.get("from-name", ""), "body": body.strip(), "ts": ts, "msg_id": a.get("msg_id", "")})
    for attrs, body in INBOX_RE.findall(text):
        a = dict(ATTR_RE.findall(attrs))
        if a.get("kind") != "message.received":
            continue
        file_id = a.get("file_id") or next(iter(FILE_ID_RE.findall(body)), "")
        found.append({"route": "inbox", "address": "inbox:" + (a.get("message_id") or file_id), "name": a.get("from") or a.get("sender") or "", "body": "", "ts": ts, "msg_id": a.get("message_id") or file_id, "file_id": file_id})
    if first_prompt or not found:
        for address in REPLY_TO_RE.findall(text):
            if not any(f["address"] == address for f in found):
                found.append({"route": "dispatch", "address": address, "name": "", "body": text.strip(), "ts": ts, "msg_id": ""})
    return found


def from_entry(entry):
    if entry.get("isSidechain"):
        return []
    ts = parse_ts(entry.get("timestamp")) or now()
    attachment = entry.get("attachment") if isinstance(entry.get("attachment"), dict) else {}
    origin = attachment.get("origin") or entry.get("origin") or {}
    if isinstance(origin, dict) and origin.get("kind") == "peer":
        return [{
            "route": "peer",
            "address": str(origin.get("from") or ""),
            "name": str(origin.get("name") or ""),
            "body": str(origin.get("body") or ""),
            "ts": ts,
            "msg_id": str(origin.get("msg_id") or ""),
            "proc_start": str(origin.get("verifiedPeerProcStart") or ""),
        }]
    if isinstance(origin, dict) and origin.get("kind") in ("task-notification",):
        return []
    message = entry.get("message")
    first = entry.get("type") == "user" and entry.get("parentUuid") is None
    if isinstance(message, dict) and isinstance(message.get("content"), list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in message["content"]):
            return []
    found = []
    for text in texts(entry):
        found.extend(from_text(text, ts, first_prompt=first))
    return found


def read_new(transcript, offset):
    entries = []
    try:
        with open(transcript, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            if offset > size:
                offset = 0
            fh.seek(offset)
            chunk = fh.read()
    except OSError:
        return entries, offset
    end = chunk.rfind(b"\n")
    if end < 0:
        return entries, offset
    for line in chunk[: end + 1].splitlines():
        try:
            entries.append(json.loads(line))
        except ValueError:
            continue
    return entries, offset + end + 1


def find(table, ident):
    aliases = set(ident["aliases"])
    for key, value in table.items():
        if key == ident["key"] or aliases & set(value.get("aliases") or []):
            return key, value
    return None, None


def label(entry):
    name = entry.get("name") or "a session"
    parts = [entry.get("address") or ""]
    if entry.get("session") and entry.get("session") != entry.get("address"):
        parts.append("session " + entry["session"])
    return name + " (" + ", ".join(p for p in parts if p) + ")"


def record_inbound(data, msg, session_id):
    ident = resolve(msg["address"], msg["name"], msg.get("proc_start", ""))
    digest = body_hash(msg["address"], msg["body"])
    ids = [i for i in (msg.get("msg_id"), "h:" + digest) if i]
    if any(i in data["seen"] for i in ids):
        return
    seen_prompt = data["prompt_hashes"].pop(digest, None)
    data["seen"].extend(ids)
    if seen_prompt:
        return
    kind = "request" if msg["route"] in ("inbox", "dispatch") else kind_of(msg["body"])
    tkey, target = find(data["targets"], ident)
    if target is None:
        tkey = bind(data, ident, msg["ts"], session_id)
        target = data["targets"].get(tkey) if tkey else None
    if target is not None:
        target["last_inbound"] = msg["ts"]
        target["misses"] = 0
        target["dead"] = False
        if kind != "ack":
            target["last_real"] = msg["ts"]
        target["aliases"] = sorted(set(target.get("aliases") or []) | set(ident["aliases"]))
    log("received", session_id=session_id, sender=ident["address"], sender_name=ident["name"], sender_session=ident["session"], msg_id=msg.get("msg_id"), route=msg["route"], kind=kind)
    if kind == "ack":
        return
    skey, sender = find(data["senders"], ident)
    if sender is None:
        skey = ident["key"]
        sender = data["senders"].setdefault(skey, {})
    sender.update({
        "address": sender.get("address") or ident["address"],
        "name": ident["name"] or sender.get("name", ""),
        "session": ident["session"] or sender.get("session", ""),
        "aliases": sorted(set(sender.get("aliases") or []) | set(ident["aliases"])),
        "route": msg["route"],
        "file_id": msg.get("file_id", ""),
        "ack_pending": True,
        "reminders": 0,
        "since": msg["ts"],
    })
    if kind == "request":
        sender["owed"] = "owed"
    else:
        sender.setdefault("owed", "closed")


def scan(data, payload):
    transcript = payload.get("transcript_path") or ""
    if not transcript:
        return
    entries, data["offset"] = read_new(transcript, int(data.get("offset") or 0))
    session_id = str(payload.get("session_id") or "")
    for entry in entries:
        for msg in from_entry(entry):
            if msg["address"] or msg.get("route") == "inbox":
                record_inbound(data, msg, session_id)


def scan_prompt(data, payload):
    prompt = str(payload.get("prompt") or "")
    if not prompt:
        return
    session_id = str(payload.get("session_id") or "")
    for msg in from_text(prompt, now(), first_prompt=not data.get("offset")):
        if not (msg["address"] or msg["route"] == "inbox"):
            continue
        record_inbound(data, msg, session_id)
        data["prompt_hashes"][body_hash(msg["address"], msg["body"])] = now()
    cutoff = now() - 600
    data["prompt_hashes"] = {k: v for k, v in data["prompt_hashes"].items() if v > cutoff}


def reminders(data):
    lines = []
    for sender in data["senders"].values():
        if not sender.get("ack_pending") or sender.get("reminders", 0) >= REMINDERS:
            continue
        sender["reminders"] = sender.get("reminders", 0) + 1
        to = sender.get("address") or sender.get("name")
        if sender.get("route") == "inbox":
            lines.append(
                f"{TAG} URGENT: an inbox message arrived{' from ' + sender['name'] if sender.get('name') else ''}. "
                f"Fetch it now with FetchInboxMessage (file_id {sender.get('file_id') or 'from the notice'}), then ACK its sender "
                "before any other work, with a short message starting \"ACK: \" that names what you received (a bare \"ACK\" can be lost in transit)."
            )
            continue
        owed = sender.get("owed") == "owed"
        lines.append(
            f"{TAG} URGENT: message from {label(sender)}. ACK it now, before any other work: "
            f"SendMessage to \"{to}\" with a short message starting \"ACK: \" that names what you received (a bare \"ACK\" can be lost in transit)."
            + (
                " Then give it a real reply (result, blocker, question, or \"Still working on X\") ending with "
                f"\"{TRAILER}\" You cannot end your turn until it has one."
                if owed else ""
            )
        )
    return lines


def target_of(tool_input):
    to = str(tool_input.get("to") or "").strip()
    to = re.sub(r"\s+\[[^\]]+\]$", "", to)
    if not to or to == "main" or AGENT_ID_RE.match(to):
        return None
    return resolve(to)


def send_failed(response):
    text = response if isinstance(response, str) else json.dumps(response)
    if isinstance(response, dict) and response.get("success") is False:
        return True
    return bool(re.search(r"\bNot (sent|delivered)\b|\bRefused\b", text))


def msg_id_of(response):
    if isinstance(response, dict):
        return str(response.get("msg_id") or "")
    match = re.search(r"\"msg_id\"\s*:\s*\"([^\"]+)\"", str(response))
    return match.group(1) if match else ""


def record_send(data, payload):
    tool_input = payload.get("tool_input") or {}
    ident = target_of(tool_input)
    if ident is None:
        return []
    text = str(tool_input.get("message") or "")
    if not text:
        return []
    kind = kind_of(text)
    session_id = str(payload.get("session_id") or "")
    response = payload.get("tool_response")
    failed = send_failed(response)
    msg_id = msg_id_of(response)
    notes = []
    skey, sender = find(data["senders"], ident)
    if sender is not None and not failed:
        if kind == "ack":
            sender["ack_pending"] = False
        else:
            sender["ack_pending"] = False
            if kind == "progress":
                if sender.get("owed") == "owed":
                    sender["owed"] = "progress"
            else:
                sender["owed"] = "closed"
            if TRAILER not in text and kind != "progress":
                notes.append(f"{TAG} Your reply to {label(sender)} did not end with \"{TRAILER}\" End every real reply with it.")
    log("sent", session_id=session_id, target=ident["address"], target_session=ident["session"], msg_id=msg_id, kind=kind, failed=failed or None)
    if kind == "ack":
        return notes
    tkey, target = find(data["targets"], ident)
    if target is None:
        tkey = ident["key"]
        target = data["targets"].setdefault(tkey, {"misses": 0, "dead": False})
    target.update({
        "address": ident["address"],
        "name": target.get("name") or "",
        "session": ident["session"] or target.get("session", ""),
        "aliases": sorted(set(target.get("aliases") or []) | set(ident["aliases"])),
    })
    if remote_name(ident) and not failed:
        target["pending_bind"] = now()
    target["hooked"] = is_hooked(ident, target)
    target.setdefault("log", []).append({"msg_id": msg_id, "time": iso(now()), "kind": kind})
    target["log"] = target["log"][-20:]
    return notes


def record_project_send(data, payload):
    for sender in data["senders"].values():
        if sender.get("route") == "inbox":
            sender["ack_pending"] = False
            if sender.get("owed") == "owed":
                sender["owed"] = "closed"


def record_fetch(data, payload):
    response = payload.get("tool_response")
    text = response if isinstance(response, str) else json.dumps(response)
    match = re.search(r"<event\b[^>]*kind=\\?\"message\.content\\?\"[^>]*>", text)
    if not match:
        return
    attrs = dict(ATTR_RE.findall(match.group(0).replace('\\"', '"')))
    file_id = str((payload.get("tool_input") or {}).get("file_id") or "")
    for sender in data["senders"].values():
        if sender.get("route") == "inbox" and (not file_id or sender.get("file_id") == file_id):
            if attrs.get("from"):
                sender["name"] = sender.get("name") or attrs["from"]
                sender["aliases"] = sorted(set(sender.get("aliases") or []) | {attrs["from"]})
            sender["route"] = "inbox-fetched"
            sender["reminders"] = 0


def context(event, lines):
    if lines:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": "\n".join(lines)}}))


def on_sync(payload):
    event = payload.get("hook_event_name") or "PostToolUse"
    session_id = str(payload.get("session_id") or "")
    if payload.get("agent_id") or not session_id:
        return 0
    with state(session_id) as data:
        if event == "UserPromptSubmit":
            scan(data, payload)
            scan_prompt(data, payload)
            context(event, reminders(data))
            return 0
        if event == "PostToolUse":
            scan(data, payload)
            tool = payload.get("tool_name") or ""
            notes = []
            if tool in SEND_TOOLS:
                notes = record_send(data, payload)
            elif tool in PROJECT_TOOLS:
                record_project_send(data, payload)
            elif tool == INBOX_TOOL:
                record_fetch(data, payload)
            context(event, reminders(data) + notes)
            return 0
        if event == "Stop":
            scan(data, payload)
            owed = [s for s in data["senders"].values() if s.get("owed") == "owed" or s.get("ack_pending")]
            if not owed or payload.get("stop_hook_active"):
                return 0
            lines = []
            for sender in owed:
                to = sender.get("address") or sender.get("name") or "the sender"
                need = "an ACK and a real reply" if sender.get("ack_pending") and sender.get("owed") == "owed" else ("an ACK" if sender.get("ack_pending") else "a real reply")
                if sender.get("route", "").startswith("inbox"):
                    lines.append(f"- the inbox message{' from ' + sender['name'] if sender.get('name') else ''} still needs {need}: fetch it with FetchInboxMessage if you have not, then answer it the way it asks.")
                else:
                    lines.append(f"- {label(sender)} still needs {need}: SendMessage to \"{to}\".")
            log("stop-blocked", session_id=session_id, owed=[s.get("session") or s.get("address") for s in owed])
            print(json.dumps({
                "decision": "block",
                "reason": (
                    f"{TAG} Do not end the turn yet. You owe a reply to:\n" + "\n".join(lines)
                    + f"\nA real reply is a result, blocker, question, or \"Still working on X\", and ends with \"{TRAILER}\""
                ),
            }))
            return 0
    return 0


def inbound_since(data, ident, since):
    key, target = find(data["targets"], ident)
    if target is None:
        return None, None
    acked = (target.get("last_inbound") or 0) >= since
    real = (target.get("last_real") or 0) >= since
    return acked, real


def delivery_notice(data, payload, ident, since):
    transcript = payload.get("transcript_path") or ""
    entries, _ = read_new(transcript, max(0, int(data.get("notice_offset") or 0)))
    for entry in entries:
        ts = parse_ts(entry.get("timestamp")) or 0
        if ts < since:
            continue
        for text in texts(entry):
            if "[Cross-session delivery notice]" in text and (any(a in text for a in ident["aliases"]) or not ident["aliases"]):
                return True
    return False


def on_chase(payload):
    session_id = str(payload.get("session_id") or "")
    tool_input = payload.get("tool_input") or {}
    ident = target_of(tool_input)
    if payload.get("agent_id") or not session_id or ident is None:
        return 0
    text = str(tool_input.get("message") or "")
    if not text or kind_of(text) == "ack":
        return 0
    begun = now()
    started = begun - 0.5
    send_id = str(payload.get("tool_use_id") or started)
    with state(session_id) as data:
        key, target = find(data["targets"], ident)
        if target is None:
            key = ident["key"]
            target = data["targets"].setdefault(key, {"misses": 0, "dead": False, "aliases": ident["aliases"], "address": ident["address"], "session": ident["session"]})
        if target.get("dead"):
            return 0
        if remote_name(ident):
            target["pending_bind"] = target.get("pending_bind") or begun
        _, sender = find(data["senders"], ident)
        if not (is_hooked(ident, target) or (sender is not None and is_hooked(ident, sender))):
            log("chase-skipped", session_id=session_id, target=ident["address"], target_session=target.get("session"), reason="target not known to run the messaging hooks")
            return 0
        target["chase"] = send_id
        size = 0
        try:
            size = os.path.getsize(payload.get("transcript_path") or "")
        except OSError:
            pass
        data["notice_offset"] = max(0, size - 65536)
    missed = send_failed(payload.get("tool_response"))
    deadline = begun + ACK_SECONDS
    while not missed and now() < deadline:
        time.sleep(POLL_SECONDS)
        with state(session_id) as data:
            scan(data, payload)
            key, target = find(data["targets"], ident)
            if target is None or target.get("chase") != send_id:
                return 0
            acked, _ = inbound_since(data, ident, started)
            if acked:
                target["misses"] = 0
                return 0
            if delivery_notice(data, payload, ident, started):
                missed = True
    with state(session_id) as data:
        scan(data, payload)
        key, target = find(data["targets"], ident)
        if target is None or target.get("chase") != send_id:
            return 0
        acked, _ = inbound_since(data, ident, started)
        if acked:
            target["misses"] = 0
            return 0
        target["misses"] = int(target.get("misses") or 0) + 1
        misses = target["misses"]
        who = label({"name": target.get("name") or ident["name"] or ident["address"], "address": ident["address"], "session": target.get("session") or ident["session"]})
        if misses <= RESENDS:
            log("ack-missed", session_id=session_id, target=ident["address"], target_session=target.get("session"), attempt=misses)
            print(
                f"{TAG} No ACK from {who} {ACK_SECONDS} s after your message (resend {misses} of {RESENDS}). "
                f"Resend the same message now with SendMessage to \"{tool_input.get('to')}\".",
                file=sys.stderr,
            )
            return 2
        target["dead"] = True
        log("target-dead", session_id=session_id, target=ident["address"], target_session=target.get("session"), attempts=misses)
        print(
            f"{TAG} {who} has not ACKed after {RESENDS} resends. Treat it as dead: stop waiting on it and escalate now "
            "to your coordinator (or your person, if you have no coordinator) with SendMessage, saying what you sent, "
            "when, and that the target never answered.",
            file=sys.stderr,
        )
        return 2


def on_reply_timer(payload):
    session_id = str(payload.get("session_id") or "")
    tool_input = payload.get("tool_input") or {}
    ident = target_of(tool_input)
    if payload.get("agent_id") or not session_id or ident is None:
        return 0
    if kind_of(tool_input.get("message")) != "request" or send_failed(payload.get("tool_response")):
        return 0
    begun = now()
    started = begun - 0.5
    send_id = str(payload.get("tool_use_id") or started)
    with state(session_id) as data:
        key, target = find(data["targets"], ident)
        if target is None:
            key = ident["key"]
            target = data["targets"].setdefault(key, {"misses": 0, "dead": False, "aliases": ident["aliases"], "address": ident["address"], "session": ident["session"]})
        target["timer"] = send_id
    deadline = begun + REPLY_SECONDS
    while now() < deadline:
        time.sleep(min(30, max(1, deadline - now())))
        with state(session_id) as data:
            scan(data, payload)
            key, target = find(data["targets"], ident)
            if target is None or target.get("timer") != send_id or target.get("dead"):
                return 0
            if (target.get("last_real") or 0) >= started:
                return 0
    with state(session_id) as data:
        scan(data, payload)
        key, target = find(data["targets"], ident)
        if target is None or target.get("timer") != send_id or target.get("dead"):
            return 0
        acked, real = inbound_since(data, ident, started)
        if real or not acked:
            return 0
        who = label({"name": target.get("name") or ident["name"] or ident["address"], "address": ident["address"], "session": target.get("session") or ident["session"]})
        log("reply-overdue", session_id=session_id, target=ident["address"], target_session=target.get("session"), minutes=round(REPLY_SECONDS / 60))
        print(
            f"{TAG} {who} ACKed your message but has sent no real reply in about {round(REPLY_SECONDS / 60)} minutes. "
            f"Ask it for status now with SendMessage to \"{tool_input.get('to')}\".",
            file=sys.stderr,
        )
        return 2


def main():
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        return 0
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    try:
        if mode == "chase":
            return on_chase(payload)
        if mode == "reply-timer":
            return on_reply_timer(payload)
        return on_sync(payload)
    except Exception:
        return 0


if __name__ == "__main__":
    sys.exit(main())
