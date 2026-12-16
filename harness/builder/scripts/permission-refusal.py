#!/usr/bin/env python3
import datetime
import fcntl
import json
import os
import re
import socket
import sys
import tempfile

STATE_DIR = os.environ.get("BUILDER_PERMISSION_STATE_DIR") or os.path.join(tempfile.gettempdir(), "permission-refusal")
POD_STDOUT = os.environ.get("AGENT_REPORT_STDOUT") or "/proc/1/fd/1"
ESCALATE_AFTER = int(os.environ.get("BUILDER_PERMISSION_ESCALATE_AFTER") or 3)
TAG = "[permission]"


def count(session_id):
    os.makedirs(STATE_DIR, exist_ok=True)
    path = os.path.join(STATE_DIR, re.sub(r"[^A-Za-z0-9_.-]", "_", session_id)[:128] + ".count")
    with open(path + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            with open(path) as fh:
                n = int(fh.read().strip() or 0)
        except (OSError, ValueError):
            n = 0
        n += 1
        with open(path, "w") as fh:
            fh.write(str(n))
    return n


def summary(tool, tool_input):
    if not isinstance(tool_input, dict):
        return tool
    for key in ("command", "file_path", "path", "url", "pattern"):
        if tool_input.get(key):
            return f"{tool}: {str(tool_input[key])[:200]}"
    return tool


def log(session_id, tool, n):
    record = {
        "time": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "level": "warn",
        "logger": "permission-refusal",
        "session": (os.environ.get("HOSTNAME") or socket.gethostname()) + "/" + session_id,
        "bank": os.environ.get("HINDSIGHT_BANK_ID") or "",
        "msg": "permission prompt refused",
        "tool": tool,
        "refusals": n,
    }
    try:
        with open(POD_STDOUT, "a") as out:
            out.write(json.dumps(record) + "\n")
    except OSError:
        pass


def message(action, n):
    head = (
        f"{TAG} Refused without asking anyone: \"{action}\" needed a permission prompt, and a builder session never "
        "waits on one. Do not retry it unchanged. "
    )
    if n < ESCALATE_AFTER:
        return head + (
            "Rewrite it more simply: one plain command per Bash call, no loops, pipes into interpreters or compound "
            "shell, and the Read, Edit and Write tools for files. If it cannot be done another way, escalate to your "
            f"coordinator. (Refusal {n} of {ESCALATE_AFTER} in this session.)"
        )
    return head + (
        f"This is refusal {n} in this session. Stop trying and escalate now: SendMessage to your coordinator (or your "
        "requester, if you have no coordinator) saying what you were trying to do and which actions were refused."
    )


def main():
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        payload = {}
    session_id = str(payload.get("session_id") or "unknown")
    tool = str(payload.get("tool_name") or "a tool")
    action = summary(tool, payload.get("tool_input"))
    try:
        n = count(session_id)
    except OSError:
        n = 1
    log(session_id, tool, n)
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PermissionRequest",
            "decision": {"behavior": "deny", "message": message(action, n)},
        }
    }))
    return 0


if __name__ == "__main__":
    sys.exit(main())
