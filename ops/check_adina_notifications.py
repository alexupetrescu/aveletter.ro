#!/usr/bin/env python3
"""Read-only Aveletter staff-mail audit. Run with sudo on avestudio2.

Queries the existing CRM records in a PostgreSQL READ ONLY transaction, reads
mail delivery logs, and checks mailbox Message-ID headers. Does not send mail,
create orders, modify filters, restart services, or read message bodies.
Set AVELETTER_AUDIT_FORWARD_TO to include a forwarding address in the log search.
"""

import collections
import datetime as dt
import email.parser
import gzip
import json
import os
from pathlib import Path
import re
import socket
import subprocess


TARGET = "adina@aveletter.ro"
FORWARD_TO = os.environ.get("AVELETTER_AUDIT_FORWARD_TO", "").strip().lower()
MAIL_CONTAINER = "mail-staging-mailserver-1"

APP_CHECK = r'''
import datetime as dt
import json
import os
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django
django.setup()
from django.conf import settings
from django.db import connection, transaction
from django.db.models import Count
from django.utils import timezone
from apps.orders.models import EmailTemplate, NotificationConfig, Order, OutgoingEmail

target = "adina@aveletter.ro"
with transaction.atomic():
    if connection.vendor != "postgresql":
        raise RuntimeError("Expected the production PostgreSQL database")
    with connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION READ ONLY")
        cursor.execute("SET LOCAL statement_timeout = '10s'")
    config = NotificationConfig.objects.filter(pk=1).values(
        "staff_notifications_enabled", "order_recipients").first()
    template = EmailTemplate.objects.filter(key="staff_order").values("enabled").first()
    since = timezone.now() - dt.timedelta(days=30)
    staff = OutgoingEmail.objects.filter(template_key="staff_order")
    addressed = staff.filter(recipient__iexact=target)
    recent = list(addressed.order_by("-created_at", "-pk").values(
        "id", "order_id", "status", "attempts", "last_error", "created_at", "sent_at", "from_email")[:12])
    orders = list(Order.objects.order_by("-created_at", "-pk").values("id", "order_number", "created_at")[:6])
    for order in orders:
        messages = OutgoingEmail.objects.filter(order_id=order["id"])
        order["customer_confirmation"] = list(messages.filter(template_key="placed").values_list("status", flat=True))
        order["staff_to_adina"] = list(messages.filter(template_key="staff_order", recipient__iexact=target).values_list("status", flat=True))
        order["staff_to_other_recipient_count"] = messages.filter(template_key="staff_order").exclude(recipient__iexact=target).count()
    report = {
        "config": {
            "record_exists": config is not None,
            "staff_notifications_enabled": config["staff_notifications_enabled"] if config else None,
            "adina_is_recipient": any(str(x).lower() == target for x in config["order_recipients"]) if config else None,
            "recipient_count": len(config["order_recipients"]) if config else None,
            "staff_template_exists": template is not None,
            "staff_template_enabled": template["enabled"] if template else None,
            "email_backend": settings.EMAIL_BACKEND,
        },
        "staff_counts_all_recipients_30d": list(staff.filter(created_at__gte=since).values("status").annotate(count=Count("pk")).order_by("status")),
        "staff_counts_adina_30d": list(addressed.filter(created_at__gte=since).values("status").annotate(count=Count("pk")).order_by("status")),
        "staff_counts_adina_all_time": list(addressed.values("status").annotate(count=Count("pk")).order_by("status")),
        "recent_adina_messages": recent,
        "recent_orders": orders,
    }
print("ADINA_AUDIT_JSON=" + json.dumps(report, default=str))
'''


def scrub(value):
    value = str(value)
    value = re.sub(r"[\w.!#$%&'*+/=?^`{|}~-]+@[\w.-]+", lambda match:
                   match[0] if match[0].lower() in (TARGET, FORWARD_TO) else "[other-address]", value)
    return re.sub(r"(?i)(password|passwd|token|secret)\s*[=:]\s*\S+", r"\1=[redacted]", value)[:1000]


def run(args, data=None, timeout=40):
    result = subprocess.run(args, input=data, text=True, capture_output=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError(scrub(result.stderr or result.stdout))
    return result.stdout


def emit(label, value):
    print(label + "=" + json.dumps(value, default=str), flush=True)


def mounted_path(info, destination):
    for mount in sorted(info["Mounts"], key=lambda item: len(item["Destination"]), reverse=True):
        prefix = mount["Destination"].rstrip("/")
        if destination == prefix or destination.startswith(prefix + "/"):
            return Path(mount["Source"]) / destination[len(prefix):].lstrip("/")
    return None


def log_evidence(info, tracked_ids):
    root = mounted_path(info, "/var/log/mail")
    paths = []
    if root and root.is_dir():
        for pattern in ("mail.log*", "dovecot*.log*", "postfix*.log*"):
            paths.extend(p for p in root.glob(pattern) if p.is_file())
    paths = sorted(set(paths), key=lambda p: p.stat().st_mtime, reverse=True)[:12]
    lines = []
    bytes_read = 0
    budget = 64 * 1024 * 1024
    capped = False
    for path in paths:
        opener = gzip.open if path.suffix == ".gz" else open
        with opener(path, "rt", encoding="utf-8", errors="replace") as stream:
            if path.suffix != ".gz" and path.stat().st_size > 8 * 1024 * 1024:
                stream.seek(path.stat().st_size - 8 * 1024 * 1024)
                stream.readline()
                capped = True
            # Keep each file's newest lines, then combine the selected files.
            selected = collections.deque(maxlen=min(15000, 60000 - len(lines)))
            file_lines = 0
            for line in stream:
                file_lines += 1
                bytes_read += len(line.encode("utf-8", errors="replace"))
                if bytes_read > budget:
                    break
                selected.append(line.rstrip())
            capped = capped or file_lines > selected.maxlen
            lines.extend(selected)
        if bytes_read > budget or len(lines) >= 60000:
            capped = True
            break
    if not paths:
        # This is a fallback only; the earlier Docker-only search was empty.
        lines.extend(run(["docker", "logs", "--since", "720h", "--tail", "60000", MAIL_CONTAINER]).splitlines())
    queues = set()
    for line in lines:
        if any(message_id in line for message_id in tracked_ids):
            match = re.search(r"postfix/\S+\[\d+\]:\s+([A-Za-z0-9]+):", line)
            if match:
                queues.add(match[1])
    # Follow the queue IDs across a content-filter reinjection if present.
    for _ in range(3):
        for line in lines:
            if any(queue + ":" in line for queue in queues):
                match = re.search(r"queued as ([A-Za-z0-9]+)", line)
                if match:
                    queues.add(match[1])
    matches = []
    for line in lines:
        lower = line.lower()
        relevant = TARGET in lower or (FORWARD_TO and FORWARD_TO in lower) or any(message_id in line for message_id in tracked_ids)
        correlated = any(queue + ":" in line for queue in queues)
        if relevant or correlated:
            # Omit envelope-sender/IP details and keep delivery metadata only.
            line = re.sub(r"client=[^,\s]+", "client=[redacted]", line)
            line = re.sub(r"sasl_username=[^,\s]+", "sasl_username=[redacted]", line)
            matches.append({"website_queue_correlated": correlated, "line": scrub(line)})
    return {"files_checked": [p.name for p in paths], "log_lines_checked": len(lines),
            "scan_capped": capped,
            "matching_records": sorted(matches, key=lambda x: x["line"])[-24:]}


def mailbox_evidence(info, tracked_ids):
    if not tracked_ids:
        return {"checked": False, "reason": "No CRM notification Message-IDs were available to compare"}
    root = mounted_path(info, "/var/mail/aveletter.ro/adina")
    if root is None or not root.is_dir():
        return {"checked": False, "reason": "Mailbox directory not available through a persistent mount"}
    paths = []
    for folder, directories, filenames in os.walk(root, followlinks=False):
        directories[:] = [name for name in directories if name not in ("home", "tmp")]
        if Path(folder).name in ("new", "cur"):
            paths.extend(Path(folder) / name for name in filenames)
    paths = sorted((p for p in paths if not p.is_symlink() and p.is_file()), key=lambda p: p.stat().st_mtime, reverse=True)
    matched = []
    for path in paths[:3000]:
        headers = []
        header_bytes = 0
        with path.open("rb") as stream:
            for line in stream:
                header_bytes += len(line)
                if line in (b"\n", b"\r\n") or header_bytes > 65536:
                    break
                headers.append(line)
        parsed = email.parser.BytesHeaderParser().parsebytes(b"".join(headers))
        message_id = str(parsed.get("Message-ID", "")).strip()
        if message_id in tracked_ids:
            matched.append({"outgoing_email_id": tracked_ids[message_id], "folder": str(path.parent.relative_to(root)),
                            "file_modified_utc": dt.datetime.fromtimestamp(path.stat().st_mtime, dt.timezone.utc).isoformat()})
    return {"checked": True, "message_headers_checked": min(len(paths), 3000), "scan_capped": len(paths) > 3000,
            "website_messages_found": matched,
            "note": "Absence is inconclusive: messages may have been forwarded, moved, or deleted"}


def main():
    if os.geteuid() != 0 or socket.gethostname() != "avestudio-ro":
        raise SystemExit("Run with sudo on avestudio2 only. No configuration is changed.")
    emit("AUDIT", {"utc": dt.datetime.now(dt.timezone.utc).isoformat(), "read_only": True, "mail_sent": False})
    containers = [json.loads(line) for line in run(["docker", "ps", "--format", "json"]).splitlines() if line.strip()]
    emit("AVELETTER_CONTAINERS", [{"name": c["Names"], "status": c["Status"]} for c in containers
                                  if "aveletter" in c["Names"] or c["Names"] == MAIL_CONTAINER])
    backends = [c["Names"] for c in containers if "aveletter" in c["Names"] and "backend" in c["Names"]]
    app = None
    tracked_ids = {}
    try:
        if len(backends) != 1:
            raise RuntimeError("Expected one Aveletter backend, found: " + str(backends))
        raw = run(["docker", "exec", "-i", "-e", "PYTHONDONTWRITEBYTECODE=1", backends[0], "python", "-"], APP_CHECK)
        reports = [line.partition("=")[2] for line in raw.splitlines() if line.startswith("ADINA_AUDIT_JSON=")]
        if len(reports) != 1:
            raise RuntimeError("The backend did not return the expected read-only audit")
        app = json.loads(reports[0])
        for row in app["recent_adina_messages"]:
            sender = row.pop("from_email")
            message_id = "<aveletter-" + str(row["id"]) + "@" + sender.split("@")[-1].rstrip(">") + ">"
            tracked_ids[message_id] = row["id"]
            row["last_error"] = scrub(row["last_error"])
        for label, value in app.items():
            emit(label.upper(), value)
    except Exception as error:
        emit("APPLICATION_CHECK_ERROR", scrub(error))
    info = json.loads(run(["docker", "inspect", MAIL_CONTAINER]))[0]
    for label, check in (("MAIL_DELIVERY_LOGS", log_evidence), ("ADINA_MAILBOX", mailbox_evidence)):
        try:
            emit(label, check(info, tracked_ids))
        except Exception as error:
            emit(label + "_ERROR", scrub(error))
    emit("FINISHED", "Read-only inspection complete. No mail was submitted and no settings were changed.")


if __name__ == "__main__":
    main()
