#!/usr/bin/env python3
"""Render cron entrypoint: POST to the Hub's materials sync until it is done.

Reads new Sherwin-Williams invoices and Home Depot receipts from the
receipts@ mailbox, ties them to jobs, works out price flags and emails new
ones. One call stops at about 20 seconds, so the Hub's single web worker is
not tied up for long, and this script pauses between calls
and answers ``more: true`` when mail is left; this script calls again, up to
MATERIALS_SYNC_MAX_CALLS times. The first run after the history is
re-forwarded takes several calls; a normal day takes one.

This service holds no mailbox password. The reading happens on the web
service, which has MATERIALS_IMAP_USER / MATERIALS_IMAP_PASSWORD.
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request

READ_TIMEOUT = int(os.environ.get('MATERIALS_SYNC_TIMEOUT', '115'))
WAKE_TIMEOUT = int(os.environ.get('MATERIALS_SYNC_WAKE_TIMEOUT', '90'))
# About 30 minutes at most (a call is ~20s plus the pause). Render bills the
# cron by run time; a normal day needs one call.
MAX_CALLS = int(os.environ.get('MATERIALS_SYNC_MAX_CALLS', '60'))
# Stop when this many calls in a row read no mail: something is stuck, and
# looping on it only costs money (2026-12-04: 150 calls that read nothing).
STALL_CALLS = int(os.environ.get('MATERIALS_SYNC_STALL_CALLS', '3'))
# Pause between calls so pages waiting on the Hub's single worker get served.
PAUSE_SECONDS = int(os.environ.get('MATERIALS_SYNC_PAUSE', '8'))


def _wake_hub(base):
    try:
        with urllib.request.urlopen(base + '/health', timeout=WAKE_TIMEOUT) as resp:
            resp.read()
        print('pps-hub is responding.')
    except Exception as e:
        print(f'Wake ping: {e} (will still try the sync)')


def _post(url, api_key):
    req = urllib.request.Request(url, data=b'', headers={'X-API-Key': api_key}, method='POST')
    with urllib.request.urlopen(req, timeout=READ_TIMEOUT) as resp:
        body = resp.read().decode('utf-8', errors='replace')
        print(f'HTTP {resp.status}: {body[:600]}')
        return json.loads(body)


def main():
    api_key = (os.environ.get('INTERNAL_API_KEY') or '').strip()
    if not api_key:
        print('ERROR: INTERNAL_API_KEY is not set on this cron job.')
        return 1
    base = (os.environ.get('HUB_PUBLIC_URL') or 'https://hub.purepropsolutions.com').rstrip('/')
    url = base + '/api/cron/materials-sync'
    _wake_hub(base)
    time.sleep(3)

    failures = 0
    stalled = 0
    for call in range(1, MAX_CALLS + 1):
        try:
            data = _post(url, api_key)
        except urllib.error.HTTPError as e:
            print(f'HTTP {e.code}')
            if e.code == 401:
                print('ERROR: INTERNAL_API_KEY does not match pps-hub.')
                return 1
            data = None
        except Exception as e:
            print(f'Call {call} failed: {e}')
            data = None
        if data is None:
            failures += 1
            if failures >= 2:
                return 1
            time.sleep(10)
            continue
        if not data.get('ok'):
            print(f"ERROR: {data.get('error')}")
            return 1
        if data.get('more') and not data.get('messages'):
            stalled += 1
            if stalled >= STALL_CALLS:
                print(f'Stopped: {stalled} calls in a row read no mail. Check the materials sync.')
                return 1
        else:
            stalled = 0
        if not data.get('more'):
            print(f"OK: {data.get('docs', 0)} new documents, {data.get('alerts', 0)} new flags, "
                  f"{data.get('emailed', 0)} emailed, {data.get('unmatched', 0)} need a job.")
            return 0
        time.sleep(PAUSE_SECONDS)
    print('Stopped after the call limit with mail still to read; the next run continues.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
