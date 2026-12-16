#!/usr/bin/env python3
"""Exclude this server's local domains from SRS; preserve external forwarding.

Default: inspect and print the proposed exclusions. --apply: back up and update
one host environment setting and the running PostSRSd defaults, restart only
PostSRSd, and verify its forward/reverse lookup tables. No mail is submitted.
"""
import argparse
import datetime
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import socket
import subprocess
import tempfile
import time

CONTAINER = 'mail-staging-mailserver-1'
EXPECTED_IMAGE = 'ghcr.io/docker-mailserver/docker-mailserver:17.0.0@sha256:b9a5f5045b4dae139201281f68f976b7ae7a5f451e3e61aaa935ad6def026bcb'
ENV_FILE = Path('/etc/avestudio-infra/mail/mailserver.env')
DEFAULTS = '/etc/default/postsrsd'
LOCAL_DOMAINS = {'avestudio.ro', 'aveletter.ro'}
KEY = 'SRS_EXCLUDE_DOMAINS'
RESULT = Path('/home/alejandro/avestudio-deploy/mail-delivery-fix-result.json')


def run(args, data=None, allow_missing=False):
    result = subprocess.run(args, input=data, capture_output=True, timeout=45)
    if result.returncode and not (allow_missing and result.returncode == 1):
        raise RuntimeError(f'{args[0]} failed ({result.returncode}): ' + result.stderr.decode(errors='replace')[:500])
    return result.stdout.decode()


def mail(*args, data=None, allow_missing=False):
    return run(['docker', 'exec', '-i', CONTAINER, *args], data, allow_missing)


def setting(text, key):
    lines = re.findall(r'^' + re.escape(key) + r'=(.*)$', text, flags=re.M)
    if len(lines) > 1:
        raise ValueError('Duplicate setting: ' + key)
    return lines[0].strip().strip(chr(34) + chr(39)) if lines else ''


def replace_setting(text, key, value):
    setting(text, key)  # Refuse ambiguous duplicate assignments.
    pattern = r'^' + re.escape(key) + r'=.*$'
    if re.search(pattern, text, flags=re.M):
        return re.sub(pattern, lambda _: key + '=' + value, text, flags=re.M)
    return text.rstrip('\n') + '\n' + key + '=' + value + '\n'


def domains(value):
    result = set(filter(None, re.split(r'[,\s]+', value)))
    if any(not re.fullmatch(r'\.?[a-zA-Z0-9][a-zA-Z0-9.-]*', item) for item in result):
        raise ValueError('Unexpected exclusion-domain syntax; no changes made.')
    return result


def atomic_write(path, data, mode=0o600):
    if path.is_symlink():
        raise ValueError('Refusing symlink: ' + str(path))
    fd, name = tempfile.mkstemp(prefix='.mail-delivery-', dir=path.parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def inspect():
    return json.loads(run(['docker', 'inspect', CONTAINER]))[0]


def verify_image(current, pinned):
    if not pinned.get('Id') or current.get('Image') != pinned['Id']:
        raise RuntimeError('Running mail image differs from the verified 17.0.0 pin: '
                           + json.dumps({'reference': current.get('Config', {}).get('Image'),
                                         'running_id': current.get('Image'), 'expected_id': pinned.get('Id')}))


def signing_fingerprint():
    config = json.loads(mail('rspamadm', 'configdump', '-j', 'dkim_signing'))
    return hashlib.sha256(json.dumps(config, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def lookup(address, port):
    return mail('postmap', '-q', address, 'tcp:localhost:' + str(port), allow_missing=True).strip()


def verify_lookups():
    result = {}
    for local_domain in sorted(LOCAL_DOMAINS):
        address = 'office@' + local_domain
        value = lookup(address, 10001)
        if value not in ('', address):
            raise RuntimeError('Local sender is still rewritten: ' + local_domain)
        result[local_domain] = 'local sender preserved'
    external = 'mail-delivery-probe@example.net'
    rewritten = lookup(external, 10001)
    if not re.match(r'^SRS[01][=+\-]', rewritten, flags=re.I):
        raise RuntimeError('External forwarding no longer returns an SRS address.')
    if lookup(rewritten, 10002) != external:
        raise RuntimeError('External SRS reverse lookup did not recover the sender.')
    result['external_forwarding'] = 'SRS forward and reverse lookup passed'
    return result


def self_test():
    pinned = {'Id': 'sha256:verified-image-id'}
    for reference in [EXPECTED_IMAGE, 'sha256:verified-image-id',
                      'ghcr.io/docker-mailserver/docker-mailserver:17.0.0']:
        verify_image({'Image': pinned['Id'], 'Config': {'Image': reference}}, pinned)
    try:
        verify_image({'Image': 'sha256:wrong-image-id', 'Config': {'Image': EXPECTED_IMAGE}}, pinned)
    except RuntimeError:
        pass
    else:
        raise AssertionError('A different image with the expected reference was accepted')
    original = 'ENABLE_SRS=1\nSRS_SECRET=keep-this-value\nOTHER_SETTING=untouched\n'
    updated = replace_setting(original, KEY, 'aveletter.ro,avestudio.ro')
    assert updated.startswith(original)
    assert setting('SRS_EXCLUDE_DOMAINS="example.org"\n', KEY) == 'example.org'
    assert setting("SRS_EXCLUDE_DOMAINS='example.org'\n", KEY) == 'example.org'
    assert setting(updated, KEY) == 'aveletter.ro,avestudio.ro'
    assert replace_setting(updated, KEY, 'aveletter.ro,avestudio.ro') == updated
    assert domains('.existing.example,example.org') | LOCAL_DOMAINS == {
        '.existing.example', 'example.org', 'aveletter.ro', 'avestudio.ro'}
    for unsafe in ['example.org;command', 'example.org\n$(command)']:
        try:
            domains(unsafe)
        except ValueError:
            pass
        else:
            raise AssertionError('Unsafe domain syntax was accepted')
    try:
        replace_setting('SRS_EXCLUDE_DOMAINS=a\nSRS_EXCLUDE_DOMAINS=b\n', KEY, 'c')
    except ValueError:
        pass
    else:
        raise AssertionError('Duplicate assignments were accepted')
    print('Image identity, configuration preservation, repeat-run, domain-merge, and refusal checks passed.')


def main(apply):
    if os.geteuid() != 0 or socket.gethostname() != 'avestudio-ro':
        raise RuntimeError('Run with sudo on avestudio2 only.')
    if ENV_FILE.is_symlink() or ENV_FILE.stat().st_uid != 0 or ENV_FILE.stat().st_mode & 0o022:
        raise RuntimeError('Unexpected ownership or permissions on mailserver.env.')
    current = inspect()
    pinned = json.loads(run(['docker', 'image', 'inspect', EXPECTED_IMAGE]))[0]
    verify_image(current, pinned)
    if not current['State']['Running']:
        raise RuntimeError('The mail container is not running.')
    if not any(m['Source'] == '/srv/mail/config' and m['Destination'] == '/tmp/docker-mailserver'
               for m in current['Mounts']):
        raise RuntimeError('Unexpected mail configuration mount.')
    compose_files = current['Config'].get('Labels', {}).get('com.docker.compose.project.config_files', '').split(',')
    compose_text = ''
    for compose_file in filter(None, compose_files):
        compose_path = Path(compose_file)
        if not compose_path.is_relative_to('/srv/mail') or compose_path.is_symlink() or compose_path.stat().st_uid != 0:
            raise RuntimeError('Unexpected Compose configuration ownership or location.')
        compose_text += compose_path.read_text() + '\n'
    if str(ENV_FILE) not in compose_text:
        raise RuntimeError('Live Compose configuration does not reference the expected environment file.')
    environment = dict(item.split('=', 1) for item in current['Config']['Env'] if '=' in item)
    if environment.get('ENABLE_SRS') != '1':
        raise RuntimeError('SRS is not enabled; no applicable correction.')
    embedded = domains(environment.get(KEY, ''))
    if embedded and not LOCAL_DOMAINS.issubset(embedded):
        raise RuntimeError('The container has nonempty old exclusions; recreation is required instead.')
    before_env = ENV_FILE.read_bytes()
    before_env_mode = ENV_FILE.stat().st_mode & 0o777
    before_defaults = mail('cat', DEFAULTS).encode()
    excluded = LOCAL_DOMAINS | domains(setting(before_env.decode(), KEY)) | domains(setting(before_defaults.decode(), KEY)) | embedded
    desired = ','.join(sorted(excluded))
    after_env = replace_setting(before_env.decode(), KEY, desired).encode()
    after_defaults = replace_setting(before_defaults.decode(), KEY, desired).encode()
    if not re.search(r'^SRS_SECRET=/etc/postsrsd.secret$', before_defaults.decode(), re.M):
        raise RuntimeError('Unexpected PostSRSd secret location.')
    if 'tcp:localhost:10001' not in mail('postconf', '-h', 'sender_canonical_maps'):
        raise RuntimeError('Unexpected sender lookup table.')
    if 'tcp:localhost:10002' not in mail('postconf', '-h', 'recipient_canonical_maps'):
        raise RuntimeError('Unexpected recipient lookup table.')
    print('Proposed local-domain exclusions: ' + desired, flush=True)
    if not apply:
        print('Inspection only. Add --apply to back up, update, and verify.')
        return
    before_secret = mail('sha256sum', '/etc/postsrsd.secret').split()[0]
    before_signing = signing_fingerprint()
    before_services = {service: mail('supervisorctl', 'pid', service).strip()
                       for service in ('postfix', 'dovecot', 'rspamd')}
    if any(not pid.isdigit() or pid == '0' for pid in before_services.values()):
        raise RuntimeError('A core mail service is not running.')
    backup_root = Path('/var/lib/avestudio-mail-delivery')
    if backup_root.is_symlink():
        raise RuntimeError('Unexpected backup directory symlink.')
    backup_root.mkdir(mode=0o700, exist_ok=True)
    os.chmod(backup_root, 0o700)
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    backup = backup_root / stamp
    backup.mkdir(mode=0o700)
    shutil.copy2(ENV_FILE, backup / 'mailserver.env')
    os.chmod(backup / 'mailserver.env', 0o600)
    atomic_write(backup / 'postsrsd.defaults', before_defaults)
    result = {'checked_at_utc': stamp, 'backup_directory': str(backup), 'mail_sent': False}
    changed = False
    try:
        changed = True
        atomic_write(ENV_FILE, after_env, before_env_mode)
        mail('tee', DEFAULTS, data=after_defaults)
        mail('supervisorctl', 'restart', 'postsrsd')
        deadline = time.monotonic() + 15
        while True:
            try:
                checks = verify_lookups()
                break
            except RuntimeError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.5)
        after = inspect()
        if current['Id'] != after['Id'] or current['State']['StartedAt'] != after['State']['StartedAt']:
            raise RuntimeError('The mail container unexpectedly restarted.')
        for service, pid in before_services.items():
            if mail('supervisorctl', 'pid', service).strip() != pid:
                raise RuntimeError('A core mail service unexpectedly restarted: ' + service)
        if before_secret != mail('sha256sum', '/etc/postsrsd.secret').split()[0]:
            raise RuntimeError('The existing SRS secret unexpectedly changed.')
        if before_signing != signing_fingerprint():
            raise RuntimeError('DKIM signing configuration unexpectedly changed.')
        if setting(ENV_FILE.read_text(), KEY) != desired or setting(mail('cat', DEFAULTS), KEY) != desired:
            raise RuntimeError('Persistent and running exclusions do not match.')
        result.update(status='complete', excluded_domains=sorted(excluded), checks=checks,
                      mail_container_restarted=False, core_mail_services_restarted=False,
                      srs_secret_preserved=True, dkim_configuration_preserved=True)
    except BaseException as error:
        if changed:
            atomic_write(ENV_FILE, before_env, before_env_mode)
            mail('tee', DEFAULTS, data=before_defaults)
            mail('supervisorctl', 'restart', 'postsrsd')
        result.update(status='failed_and_rolled_back', error=str(error)[:500])
        raise
    finally:
        atomic_write(backup / 'result.json', json.dumps(result, indent=2).encode() + b'\n')
        atomic_write(RESULT, json.dumps(result, indent=2).encode() + b'\n')
        owner = pwd.getpwnam('alejandro')
        os.chown(RESULT, owner.pw_uid, owner.pw_gid)
        print(json.dumps(result, indent=2), flush=True)
    print('MAIL SENDER ALIGNMENT FIX COMPLETE', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--self-test', action='store_true')
    args = parser.parse_args()
    if args.self_test:
        self_test()
    else:
        main(args.apply)
