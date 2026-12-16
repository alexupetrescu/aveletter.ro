#!/usr/bin/env python3
"""Read-only mail delivery diagnostics. Does not send mail or change services.

Run on avestudio2 with sudo. Output omits passwords, message bodies, and
recipient addresses; it includes sender configuration and recipient domains.
"""
import collections
import datetime
import json
import os
import re
import socket
import subprocess
import sys


def run(*args, timeout=40):
    result = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    return result.returncode, result.stdout, result.stderr


def scrub(value):
    value = re.sub(r"[\w.!#$%&'*+/=?^`{|}~-]+@([\w.-]+)", r"[address]@\1", value)
    value = re.sub(r"(?i)(password|passwd|token|secret)\s*[=:]\s*\S+", r"\1=[redacted]", value)
    return value[:600]


def domain(address):
    return address.rsplit('@', 1)[-1].lower().strip('<>') if '@' in address else '[local]'


def main():
    if os.geteuid() != 0:
        sys.exit('Run with sudo; no configuration or services will be changed.')
    if socket.gethostname() != 'avestudio-ro':
        sys.exit('Refusing to inspect an unexpected server.')
    report = {'checked_at_utc': datetime.datetime.now(datetime.timezone.utc).isoformat(),
              'read_only': True, 'mail_sent': False, 'containers': [], 'errors': []}
    code, out, err = run('docker', 'ps', '--format', '{{json .}}')
    if code:
        sys.exit(scrub(err))
    containers = [json.loads(line) for line in out.splitlines() if line.strip()]
    allowed_env = {'EMAIL_BACKEND', 'EMAIL_HOST', 'EMAIL_PORT', 'EMAIL_USE_TLS',
                   'EMAIL_USE_SSL', 'EMAIL_HOST_USER', 'DEFAULT_FROM_EMAIL',
                   'SERVER_EMAIL', 'RUNTIME_EMAIL_ENABLED'}
    for container in containers:
        name = container['Names']
        if not any(part in name for part in ('mail', 'aveletter', 'avestudio')):
            continue
        info = {'name': name, 'image': container['Image'], 'status': container['Status']}
        if any(part in name for part in ('backend', 'worker')):
            code, out, err = run('docker', 'inspect', name, '--format', '{{json .Config.Env}}')
            if code == 0:
                values = dict(value.split('=', 1) for value in json.loads(out) if '=' in value)
                info['email_environment'] = {key: value for key, value in values.items() if key in allowed_env}
        report['containers'].append(info)
    mailservers = [c['Names'] for c in containers if 'mailserver' in c['Names']]
    for name in mailservers:
        def mail(*args):
            return run('docker', 'exec', name, *args)
        postfix_keys = ['myhostname', 'myorigin', 'smtp_helo_name', 'inet_protocols',
                        'smtp_address_preference', 'smtp_bind_address', 'smtp_bind_address6',
                        'smtp_tls_security_level', 'smtpd_milters', 'non_smtpd_milters',
                        'milter_default_action', 'relayhost']
        code, out, err = mail('postconf', *postfix_keys)
        report['postfix'] = out.strip() if code == 0 else scrub(err)
        code, out, err = mail('rspamadm', 'configdump', '-j', 'dkim_signing')
        if code == 0:
            try:
                config = json.loads(out)
                safe_keys = {'selector', 'domain', 'path', 'sign_authenticated', 'sign_local',
                             'use_domain', 'use_esld', 'allow_username_mismatch',
                             'allow_hdrfrom_mismatch', 'enabled', 'try_fallback'}
                def safe_config(value):
                    if not isinstance(value, dict):
                        return value
                    return {k: safe_config(v) for k, v in value.items()
                            if k in safe_keys or k in ('avestudio.ro', 'aveletter.ro', 'dkim_signing')}
                report['dkim_signing'] = safe_config(config)
            except ValueError:
                report['errors'].append('DKIM configuration output was not JSON.')
        else:
            report['errors'].append(scrub(err))
        code, out, err = mail('postqueue', '-j')
        if code == 0:
            queued = [json.loads(line) for line in out.splitlines() if line.strip()]
            report['queue'] = {'count': len(queued), 'sender_domains': dict(collections.Counter(
                domain(item.get('sender', '')) for item in queued)),
                'delay_reasons': [scrub(recipient['delay_reason']) for item in queued
                                  for recipient in item.get('recipients', []) if recipient.get('delay_reason')][:20]}
        code, out, err = run('docker', 'logs', '--since', '168h', '--tail', '50000', name, timeout=60)
        statuses = collections.Counter()
        issues = collections.Counter()
        sender_domains = collections.Counter()
        for line in (out + '\n' + err).splitlines():
            delivery = re.search(r'to=<([^>]+)>.*?status=(\w+)(.*)', line)
            if delivery:
                statuses[(domain(delivery[1]), delivery[2])] += 1
                if delivery[2] != 'sent':
                    issues[scrub(delivery[3])] += 1
            sender = re.search(r'from=<([^>]+)>', line)
            if sender:
                sender_domains[domain(sender[1])] += 1
            if re.search(r'(?i)(dkim.*(fail|error|cannot|unable|not found)|signing.*(fail|error)|5\.7\.\d+|blocked.*(spam|reputation)|rate.limit)', line):
                detail = re.sub(r'^.*?(?=(?:postfix|rspamd)[/\[])', '', line)
                issues[scrub(detail)] += 1
        report['recent_delivery'] = {
            'window': 'up to 50000 container log lines from the last 7 days',
            'statuses': [{'recipient_domain': d, 'status': s, 'count': n}
                         for (d, s), n in statuses.most_common()],
            'sender_domains': dict(sender_domains),
            'issues': [{'detail': detail, 'count': count} for detail, count in issues.most_common(20)]}
    if not mailservers:
        report['errors'].append('No running mailserver container was found.')
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
