"""Materials — what we paid for materials, job by job, and a flag the next day
when a price is out of line.

Thomas, 2026-12-04. The pilot on Morgan Properties jobs showed the receipts
posted on monday are not enough to price a job from, but the suppliers
already email us everything: Sherwin-Williams "Daily Invoices" and Home
Depot e-receipts, both as text PDFs with the PO / Job Name on them. Thomas's
Gmail and Stephanie's now forward both to a Google Group (invoices@) whose
members include the receipts@purepropsolutions.com mailbox. This module
reads that mailbox, keeps every purchase line, ties it to a Production Board
job by PO, and raises a flag the next day when a price is out of line.

Why: one source of material cost for monday (Supply Cost), QuickBooks job
costing, margins, estimating, and holding suppliers to the best price we
have been given. Thomas: "a notification from the hub that sees a price out
of whack as soon as it comes in (the next day) allows us to get in front of
pricing issues."

── Decided 2026-12-04 (Thomas, in the build conversation) ──────────────────

* **Mailbox access is IMAP with a Google app password** on receipts@
  (``MATERIALS_IMAP_USER`` / ``MATERIALS_IMAP_PASSWORD`` on Render, both
  ``sync: false``). Read-only: the folder is opened with ``readonly=True``,
  nothing is marked read, moved or deleted. Chosen over a "Connect Google"
  OAuth button because it needs no Google Cloud project.
* **Everyone on the Hub sees the Materials pages**, all jobs and all prices.
  Guests never (``can_use``).
* **Nothing is written to monday.** The job's material total shows in the
  Hub only. Filling Supply Cost waits until Stephanie trusts the numbers.
  ``fetch_jobs`` issues read queries only; a test checks there is no
  ``change_`` mutation in this file.
* **Past receipts come in by re-forwarding to receipts@ alone**, so the first
  sync reads back ``MATERIALS_LOOKBACK_DAYS`` (400) days of mail. A run stops
  at its time budget and says ``more``; the cron calls again until done.
  Every message is recorded by Message-ID and every document by a hash of
  the PDF plus its document number, so a repeat or an interrupted run never
  doubles a purchase.

── Matching a purchase to a job ────────────────────────────────────────────

The PO typed at the counter is matched to the Production Board's "Proposal
Number" column, in this order, and only when exactly one job fits:

1. A PO someone assigned by hand on the Needs a job list (``materials_po_map``).
   Job 0 there means "not a job" (shop stock, tools): it leaves the list.
2. The same letters and digits (``470253`` = ``470253``).
3. The PO starts with a proposal number of 5+ characters
   (``TC7257U1`` -> ``TC7257``, ``AP26448DAYTON`` -> ``AP26448``).

Looks like it could go further (job names, fuzzy matching). It must not:
two jobs share a property name all the time, and a wrong match puts one
job's cost on another's margin silently. An unmatched purchase is visible
and costs one pick; a wrong match is invisible.

── Next-day flags ──────────────────────────────────────────────────────────

* **Price jump**: same item (``item_key``) cost more than the last time we
  bought it, by at least ``JUMP_PCT`` and ``JUMP_MIN_DOLLARS`` on the line, or
  by ``JUMP_BIG_DOLLARS`` on the line whatever the percent.
* **Cheaper elsewhere**: in the last ``ELSEWHERE_DAYS`` days we paid at least
  ``ELSEWHERE_PCT`` less for the same item at another store.
* **No job**: a purchase whose PO matches no job (shown on Needs a job, and
  counted in the alert email).

Flags are worked out in date order on lines not yet checked, so history
loaded out of order still compares each purchase with the one before it.
Only purchases dated within ``EMAIL_RECENT_DAYS`` are emailed; older ones
(the history load) are on the page and not in anyone's inbox.
"""
from __future__ import annotations

import email
import email.header
import email.utils
import hashlib
import imaplib
import json
import os
import re
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import receipts_parse as rp

FEATURE = 'materials'

IMAP_HOST = os.environ.get('MATERIALS_IMAP_HOST', 'imap.gmail.com')
IMAP_FOLDERS = ('"[Gmail]/All Mail"', 'INBOX')
DEFAULT_LOOKBACK_DAYS = 400
# Re-read a few days before the last run, in case a message was delayed.
OVERLAP_DAYS = 3
# Never read mail older than this. receipts@ is Derek's old account renamed,
# so it still holds his own mail; only what arrived after the switch matters.
# Forwarded history still counts: a forward is dated the day it was sent.
DEFAULT_READ_FROM = date(2026, 11, 1)
MAX_PDF_BYTES = 15 * 1024 * 1024

# Production boards whose jobs a PO can match. The 2027 board holds jobs sold
# for next year; both are read-only here.
DEFAULT_JOB_BOARDS = ('672538971', '4122193102')
JOBS_REFRESH_SECONDS = 6 * 3600

JUMP_PCT = Decimal('0.10')
JUMP_MIN_DOLLARS = Decimal('5')
JUMP_BIG_DOLLARS = Decimal('25')
ELSEWHERE_PCT = Decimal('0.10')
ELSEWHERE_DAYS = 180
HISTORY_DAYS = 365
EMAIL_RECENT_DAYS = 3

KIND_PRICE_JUMP = 'price_jump'
KIND_ELSEWHERE = 'cheaper_elsewhere'
KIND_SPECIAL_MISSING = 'special_missing'
# Bump when the parser learns something old rows lack; the next sync then
# clears documents and flags and reads the mail again. 2: price books and
# list / sale / special pricing per line. 3: Home Depot per-item discounts
# (a plain "$ off each" versus SPECIAL BUY), so old receipts can advise
# the next purchase.
PARSE_VERSION = 3
ALERT_LABELS = {
    KIND_PRICE_JUMP: 'Price went up',
    KIND_ELSEWHERE: 'Cheaper at another store',
    KIND_SPECIAL_MISSING: 'Special price not applied',
}
ALERT_STATUSES = {
    'open': 'Open',
    'expected': 'Expected',
    'wrong_job': 'Wrong job',
    'called': 'Called the supplier',
}

PURCHASE_KINDS = ('invoice', 'receipt', 'credit')


class MaterialsConfigError(Exception):
    """Something the owner has to set on Render. Safe to show and email."""


# ── Tables ──────────────────────────────────────────────────────────────────


def init_tables(cur):
    import db_ddl
    cur = db_ddl.checkpointed(cur)
    cur.execute('''
        CREATE TABLE IF NOT EXISTS materials_messages (
            message_id TEXT PRIMARY KEY,
            received_at TIMESTAMPTZ,
            sender TEXT NOT NULL DEFAULT '',
            subject TEXT NOT NULL DEFAULT '',
            pdfs INTEGER NOT NULL DEFAULT 0,
            docs INTEGER NOT NULL DEFAULT 0,
            note TEXT NOT NULL DEFAULT '',
            read_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    ''')
    cur.execute('''
        CREATE TABLE IF NOT EXISTS materials_docs (
            id SERIAL PRIMARY KEY,
            source_key TEXT NOT NULL UNIQUE,
            message_id TEXT NOT NULL DEFAULT '',
            filename TEXT NOT NULL DEFAULT '',
            supplier TEXT NOT NULL DEFAULT '',
            kind TEXT NOT NULL DEFAULT '',
            doc_number TEXT NOT NULL DEFAULT '',
            doc_date DATE,
            store_number TEXT NOT NULL DEFAULT '',
            store_location TEXT NOT NULL DEFAULT '',
            account TEXT NOT NULL DEFAULT '',
            po_raw TEXT NOT NULL DEFAULT '',
            po_norm TEXT NOT NULL DEFAULT '',
            subtotal NUMERIC(12,2),
            tax NUMERIC(12,2),
            total NUMERIC(12,2),
            lines_total NUMERIC(12,2),
            notes TEXT NOT NULL DEFAULT '',
            job_id BIGINT,
            match_how TEXT NOT NULL DEFAULT '',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    ''')
    cur.execute('CREATE INDEX IF NOT EXISTS materials_docs_job_idx ON materials_docs (job_id)')
    cur.execute('CREATE INDEX IF NOT EXISTS materials_docs_po_idx ON materials_docs (po_norm)')
    cur.execute('''
        CREATE TABLE IF NOT EXISTS materials_lines (
            id SERIAL PRIMARY KEY,
            doc_id INTEGER NOT NULL REFERENCES materials_docs(id) ON DELETE CASCADE,
            line_no INTEGER NOT NULL DEFAULT 0,
            item_key TEXT NOT NULL DEFAULT '',
            sku TEXT NOT NULL DEFAULT '',
            model TEXT NOT NULL DEFAULT '',
            description TEXT NOT NULL DEFAULT '',
            size TEXT NOT NULL DEFAULT '',
            color TEXT NOT NULL DEFAULT '',
            qty NUMERIC(12,3),
            unit_list NUMERIC(12,4),
            unit_paid NUMERIC(12,4),
            discount NUMERIC(12,2),
            line_total NUMERIC(12,2),
            alert_checked BOOLEAN NOT NULL DEFAULT FALSE
        )
    ''')
    cur.execute('CREATE INDEX IF NOT EXISTS materials_lines_item_idx ON materials_lines (item_key)')
    cur.execute('CREATE INDEX IF NOT EXISTS materials_lines_doc_idx ON materials_lines (doc_id)')
    cur.execute('''
        CREATE TABLE IF NOT EXISTS materials_jobs (
            job_id BIGINT PRIMARY KEY,
            board_id TEXT NOT NULL DEFAULT '',
            name TEXT NOT NULL DEFAULT '',
            group_title TEXT NOT NULL DEFAULT '',
            proposal_number TEXT NOT NULL DEFAULT '',
            proposal_norm TEXT NOT NULL DEFAULT '',
            pm TEXT NOT NULL DEFAULT '',
            consultant TEXT NOT NULL DEFAULT '',
            mgmt_company TEXT NOT NULL DEFAULT '',
            job_size NUMERIC(14,2),
            supply_cost NUMERIC(14,2),
            url TEXT NOT NULL DEFAULT '',
            seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    ''')
    cur.execute('CREATE INDEX IF NOT EXISTS materials_jobs_prop_idx ON materials_jobs (proposal_norm)')
    cur.execute('''
        CREATE TABLE IF NOT EXISTS materials_po_map (
            po_norm TEXT PRIMARY KEY,
            job_id BIGINT NOT NULL,
            set_by TEXT,
            set_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    ''')
    cur.execute('''
        CREATE TABLE IF NOT EXISTS materials_alerts (
            id SERIAL PRIMARY KEY,
            line_id INTEGER NOT NULL REFERENCES materials_lines(id) ON DELETE CASCADE,
            kind TEXT NOT NULL,
            item_key TEXT NOT NULL DEFAULT '',
            detail TEXT NOT NULL DEFAULT '{}',
            status TEXT NOT NULL DEFAULT 'open',
            status_by TEXT,
            status_at TIMESTAMPTZ,
            emailed_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE (line_id, kind)
        )
    ''')
    cur.execute('''
        CREATE TABLE IF NOT EXISTS materials_supplier_prices (
            id SERIAL PRIMARY KEY,
            item_key TEXT NOT NULL,
            supplier TEXT NOT NULL,
            price NUMERIC(12,4) NOT NULL,
            unit TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL DEFAULT 'quote',
            note TEXT NOT NULL DEFAULT '',
            entered_by TEXT,
            entered_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            archived BOOLEAN NOT NULL DEFAULT FALSE
        )
    ''')
    cur.execute('''
        CREATE TABLE IF NOT EXISTS materials_sync_status (
            id INTEGER PRIMARY KEY DEFAULT 1 CHECK (id = 1),
            last_run_at TIMESTAMPTZ,
            last_ok_at TIMESTAMPTZ,
            last_error TEXT NOT NULL DEFAULT '',
            last_result TEXT NOT NULL DEFAULT '{}',
            read_since DATE,
            jobs_refreshed_at TIMESTAMPTZ
        )
    ''')
    # Estimates: a material list for a new job, priced at today's best
    # price from what we have paid (or a price typed in).
    cur.execute('''
        CREATE TABLE IF NOT EXISTS materials_estimates (
            id SERIAL PRIMARY KEY,
            name TEXT NOT NULL DEFAULT '',
            job_id BIGINT,
            notes TEXT NOT NULL DEFAULT '',
            created_by TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            archived BOOLEAN NOT NULL DEFAULT FALSE
        )
    ''')
    cur.execute('''
        CREATE TABLE IF NOT EXISTS materials_estimate_lines (
            id SERIAL PRIMARY KEY,
            estimate_id INTEGER NOT NULL REFERENCES materials_estimates(id) ON DELETE CASCADE,
            position INTEGER NOT NULL DEFAULT 0,
            item_key TEXT NOT NULL DEFAULT '',
            description TEXT NOT NULL DEFAULT '',
            unit TEXT NOT NULL DEFAULT '',
            qty NUMERIC(12,3) NOT NULL DEFAULT 1,
            price NUMERIC(12,4),
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    ''')
    cur.execute('CREATE INDEX IF NOT EXISTS materials_estimate_lines_est_idx ON materials_estimate_lines (estimate_id)')
    # 2026-12-04: price books (SW account + job) and how each line was priced
    # (list, sale/promo, special/PRC), so flags compare like with like.
    cur.execute("ALTER TABLE materials_docs ADD COLUMN IF NOT EXISTS price_book TEXT NOT NULL DEFAULT ''")
    cur.execute("ALTER TABLE materials_docs ADD COLUMN IF NOT EXISTS sw_job TEXT NOT NULL DEFAULT ''")
    cur.execute("ALTER TABLE materials_lines ADD COLUMN IF NOT EXISTS price_type TEXT NOT NULL DEFAULT 'list'")
    cur.execute("ALTER TABLE materials_lines ADD COLUMN IF NOT EXISTS discount_pct NUMERIC(6,2)")
    cur.execute("ALTER TABLE materials_sync_status ADD COLUMN IF NOT EXISTS parse_version INTEGER NOT NULL DEFAULT 0")


# ── Matching ────────────────────────────────────────────────────────────────


def build_job_index(jobs):
    """proposal_norm -> [job_id, ...] from rows with a proposal number."""
    index = {}
    for j in jobs:
        key = rp.normalize_po(j.get('proposal_number') or '')
        if key:
            index.setdefault(key, []).append(int(j['job_id']))
    return index


def match_po(po_norm, job_index, po_map):
    """(job_id or None, how). See the module docstring for the order."""
    if not po_norm:
        return None, ''
    if po_norm in po_map:
        return int(po_map[po_norm]), 'assigned'
    exact = job_index.get(po_norm) or []
    if len(set(exact)) == 1:
        return exact[0], 'po'
    if len(set(exact)) > 1:
        return None, 'ambiguous'
    best_len, hits = 0, set()
    for key, ids in job_index.items():
        if len(key) >= 5 and po_norm.startswith(key):
            if len(key) > best_len:
                best_len, hits = len(key), set(ids)
            elif len(key) == best_len:
                hits |= set(ids)
    if len(hits) == 1:
        return next(iter(hits)), 'po_prefix'
    if len(hits) > 1:
        return None, 'ambiguous'
    return None, ''


# ── Flags ───────────────────────────────────────────────────────────────────


def price_jump(prev_price, price, qty):
    """{'pct', 'extra'} when this price is out of line with the last one."""
    if prev_price in (None, 0) or price is None or qty in (None, 0):
        return None
    prev_price, price, qty = Decimal(prev_price), Decimal(price), abs(Decimal(qty))
    if price <= prev_price:
        return None
    pct = (price - prev_price) / prev_price
    extra = ((price - prev_price) * qty).quantize(Decimal('0.01'))
    if (pct >= JUMP_PCT and extra >= JUMP_MIN_DOLLARS) or (extra >= JUMP_BIG_DOLLARS and pct >= Decimal('0.02')):
        return {'pct': float(round(pct, 4)), 'extra': float(extra)}
    return None


def cheaper_elsewhere(price, qty, others):
    """The cheapest recent price at another store, if it beats ours enough.

    ``others`` is a list of dicts with unit_paid, supplier, store, doc_date.
    """
    if price is None or qty in (None, 0):
        return None
    price, qty = Decimal(price), abs(Decimal(qty))
    best = None
    for o in others:
        p = o.get('unit_paid')
        if p is None:
            continue
        if best is None or Decimal(p) < Decimal(best['unit_paid']):
            best = o
    if not best or price <= 0:
        return None
    low = Decimal(best['unit_paid'])
    if low >= price or (price - low) / price < ELSEWHERE_PCT:
        return None
    return {
        'pct': float(round((price - low) / price, 4)),
        'extra': float(((price - low) * qty).quantize(Decimal('0.01'))),
        'other_price': float(low),
        'other_store': best.get('store') or '',
        'other_supplier': best.get('supplier') or '',
        'other_date': str(best.get('doc_date') or ''),
        'other_special': bool(best.get('special_elsewhere')),
        'other_job': best.get('sw_job') or '',
    }


def suggest_suppliers(history, quotes, today=None):
    """Suggested supplier (one we buy from) and suggested new supplier.

    ``history``: purchases of one item, each with supplier, store, doc_date,
    unit_paid, and when the receipt had it, unit_list, price_type and
    discount_pct. ``quotes``: supplier prices someone entered (a quote or a
    published price), each with supplier, price, source, entered_at.

    Suggested supplier = the store whose planned next price is lowest. That
    price is what we last paid, except a one-time sale or a special, which
    plans on the list price (see ``plan_unit``). Suggested new supplier =
    the lowest entered price from a supplier we have not bought this item
    from. With none entered, the page says to request a quote.
    """
    today = today or date.today()
    cutoff = today - timedelta(days=HISTORY_DAYS)
    latest = {}
    for h in history:
        d = h.get('doc_date')
        if d is None or h.get('unit_paid') is None:
            continue
        if isinstance(d, str):
            d = date.fromisoformat(d[:10])
        if d < cutoff:
            continue
        place = (h.get('supplier') or '', h.get('store') or '')
        if place not in latest or d > latest[place]['doc_date']:
            price, basis = plan_unit(h, history)
            if price is None:
                continue
            latest[place] = {'supplier': place[0], 'store': place[1], 'doc_date': d,
                             'price': price, 'basis': basis, 'paid': h.get('unit_paid'),
                             'list': h.get('unit_list'), 'off_pct': off_pct(h),
                             'held': discount_held(history, h)}
    for v in latest.values():
        v['note'] = plan_note(v['basis'], v['price'], v['paid'], v['list'], v['off_pct'], v['held'])
    current = None
    for v in latest.values():
        if current is None or v['price'] < current['price']:
            current = v
    bought_from = {k[0].lower() for k in latest}
    new = None
    for q in quotes or []:
        if (q.get('supplier') or '').lower() in bought_from:
            continue
        if new is None or Decimal(q['price']) < Decimal(new['price']):
            new = q
    return current, new


# ── Mailbox ─────────────────────────────────────────────────────────────────


_IMAP_MONTHS = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')


def message_ids(box, nums, chunk=500):
    """{message number: Message-ID} for ``nums``, fetched in batches."""
    out = {}
    for i in range(0, len(nums), chunk):
        part = nums[i:i + chunk]
        typ, data = box.fetch(b','.join(part).decode(), '(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])')
        if typ != 'OK':
            continue
        for item in data or []:
            if not isinstance(item, tuple) or len(item) < 2:
                continue
            nm = re.match(rb'\s*(\d+)', item[0] or b'')
            mm = re.search(rb'<[^>]+>', item[1] or b'')
            if nm and mm:
                out[nm.group(1)] = mm.group(0).decode('utf-8', errors='replace')
    return out


def read_from():
    """Oldest mail date the sync reads (MATERIALS_READ_FROM, YYYY-MM-DD)."""
    raw = (os.environ.get('MATERIALS_READ_FROM') or '').strip()
    try:
        return date.fromisoformat(raw) if raw else DEFAULT_READ_FROM
    except ValueError:
        return DEFAULT_READ_FROM


def imap_date(d):
    """'03-Dec-2026'. IMAP wants English month names whatever the server's
    locale is, so this is spelled out rather than strftime('%b')."""
    return f'{d.day:02d}-{_IMAP_MONTHS[d.month - 1]}-{d.year}'


def imap_config():
    user = (os.environ.get('MATERIALS_IMAP_USER') or '').strip()
    password = (os.environ.get('MATERIALS_IMAP_PASSWORD') or '').replace(' ', '').strip()
    return user, password


def imap_configured():
    user, password = imap_config()
    return bool(user and password)


def _decode(value):
    if not value:
        return ''
    try:
        parts = email.header.decode_header(value)
    except Exception:
        return str(value)
    out = []
    for text, enc in parts:
        if isinstance(text, bytes):
            out.append(text.decode(enc or 'utf-8', errors='replace'))
        else:
            out.append(text)
    return ''.join(out)


def pdf_attachments(msg):
    """(filename, bytes) for each PDF in an email, forwarded ones included."""
    found = []
    for part in msg.walk():
        if part.is_multipart():
            continue
        ctype = (part.get_content_type() or '').lower()
        name = _decode(part.get_filename() or '')
        is_pdf = ctype == 'application/pdf' or name.lower().endswith('.pdf') \
            or (ctype == 'application/octet-stream' and name.lower().endswith('.pdf'))
        if not is_pdf:
            continue
        data = part.get_payload(decode=True) or b''
        if not data or len(data) > MAX_PDF_BYTES or not data.startswith(b'%PDF'):
            continue
        found.append((name or 'receipt.pdf', data))
    return found


def _open_mailbox():
    user, password = imap_config()
    if not (user and password):
        raise MaterialsConfigError(
            'MATERIALS_IMAP_USER and MATERIALS_IMAP_PASSWORD are not set on Render.')
    try:
        box = imaplib.IMAP4_SSL(IMAP_HOST, 993, timeout=30)
    except Exception as exc:
        raise MaterialsConfigError(f'Could not reach {IMAP_HOST} ({type(exc).__name__}).')
    try:
        box.login(user, password)
    except imaplib.IMAP4.error:
        raise MaterialsConfigError(
            f'Google refused the sign-in for {user}. Check the app password on Render.')
    for folder in IMAP_FOLDERS:
        typ, _ = box.select(folder, readonly=True)
        if typ == 'OK':
            return box
    raise MaterialsConfigError('Could not open the mailbox folder.')


def _close(box):
    try:
        box.close()
    except Exception:
        pass
    try:
        box.logout()
    except Exception:
        pass


# ── Database helpers ────────────────────────────────────────────────────────


def _q(conn, sql, params=(), one=False):
    from psycopg2.extras import RealDictCursor
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute(sql, params)
    if cur.description is None:
        return None
    rows = cur.fetchall()
    return (rows[0] if rows else None) if one else rows


def _status(conn):
    row = _q(conn, 'SELECT * FROM materials_sync_status WHERE id = 1', one=True)
    if row is None:
        _q(conn, 'INSERT INTO materials_sync_status (id) VALUES (1) ON CONFLICT DO NOTHING')
        conn.commit()
        row = _q(conn, 'SELECT * FROM materials_sync_status WHERE id = 1', one=True)
    return row or {}


def store_label(doc):
    num = doc.get('store_number') or ''
    loc = doc.get('store_location') or ''
    city = ''
    m = re.search(r',\s*([A-Z][A-Za-z .]+?),?\s+([A-Z]{2})\b', loc)
    if m:
        city = f'{m.group(1).title()} {m.group(2)}'
    elif loc:
        city = loc.split(',')[-1].strip()[:30]
    return ' '.join(x for x in (f'#{num}' if num else '', city) if x)


def save_document(conn, doc, message_id, filename, pdf_sha):
    """Insert one parsed document and its lines. False if it is already in.

    A document with a number is known by supplier + number, so the same
    invoice in two PDFs (a resend, a re-forward) is kept once. One without
    a number is known by the PDF's hash.
    """
    number = (doc.get('doc_number') or '').strip()
    source_key = f"{doc.get('supplier') or ''}:{number}" if number else f'sha:{pdf_sha}'

    cur = conn.cursor()
    cur.execute(
        '''INSERT INTO materials_docs
           (source_key, message_id, filename, supplier, kind, doc_number, doc_date,
            store_number, store_location, account, po_raw, po_norm,
            subtotal, tax, total, lines_total, notes, price_book, sw_job)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT (source_key) DO NOTHING RETURNING id''',
        (source_key, message_id or '', filename or '', doc.get('supplier') or '',
         doc.get('kind') or '', doc.get('doc_number') or '', doc.get('doc_date'),
         doc.get('store_number') or '', doc.get('store_location') or '',
         doc.get('account') or '', (doc.get('po_raw') or '')[:200],
         (doc.get('po_norm') or '')[:80], doc.get('subtotal'), doc.get('tax'),
         doc.get('total'), doc.get('lines_total'), ' '.join(doc.get('notes') or []),
         (doc.get('price_book') or doc.get('supplier') or '')[:120], (doc.get('sw_job') or '')[:120]),
    )
    row = cur.fetchone()
    if not row:
        return False
    doc_id = row[0]
    for i, ln in enumerate(doc.get('lines') or [], start=1):
        cur.execute(
            '''INSERT INTO materials_lines
               (doc_id, line_no, item_key, sku, model, description, size, color,
                qty, unit_list, unit_paid, discount, line_total, price_type, discount_pct)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)''',
            (doc_id, i, ln.get('item_key') or '', ln.get('sku') or '', ln.get('model') or '',
             (ln.get('description') or '')[:300], ln.get('size') or '', (ln.get('color') or '')[:120],
             ln.get('qty'), ln.get('unit_list'), ln.get('unit_paid'), ln.get('discount'),
             ln.get('line_total'), ln.get('price_type') or 'list', ln.get('discount_pct')),
        )
    return True


# ── Jobs from monday (read only) ────────────────────────────────────────────

JOB_COLUMN_TITLES = {
    'proposal_number': ('proposal number',),
    'pm': ('project manager',),
    'consultant': ('consultant',),
    'job_size': ('job size',),
    'supply_cost': ('supply cost',),
    'mgmt_company': ('mgmt company', 'management company'),
}


def job_boards():
    raw = os.environ.get('MATERIALS_JOB_BOARDS') or ','.join(DEFAULT_JOB_BOARDS)
    return [b.strip() for b in raw.split(',') if b.strip()]


def fetch_jobs(graphql=None, boards=None):
    """Every item on the job boards with the columns matching needs.

    Read only: ``boards`` and ``next_items_page`` queries, nothing else.
    """
    import monday_client
    graphql = graphql or monday_client.monday_graphql
    out = []
    for board_id in boards or job_boards():
        meta = graphql('query($b:[ID!]){boards(ids:$b){id columns{id title}}}', {'b': [board_id]})
        cols = ((meta.get('boards') or [{}])[0] or {}).get('columns') or []
        ids = {}
        for c in cols:
            title = (c.get('title') or '').strip().lower()
            for field, titles in JOB_COLUMN_TITLES.items():
                if title in titles and field not in ids:
                    ids[field] = c['id']
        col_json = json.dumps(sorted(set(ids.values())))
        fields = f'id name url group {{ title }} column_values(ids: {col_json}) {{ id text }}'
        first = graphql(
            f'query($b:[ID!]){{boards(ids:$b){{items_page(limit:200){{cursor items{{ {fields} }}}}}}}}',
            {'b': [board_id]})
        page = ((first.get('boards') or [{}])[0] or {}).get('items_page') or {}
        while True:
            for it in page.get('items') or []:
                vals = {cv['id']: (cv.get('text') or '') for cv in it.get('column_values') or []}
                rec = {'job_id': int(it['id']), 'board_id': str(board_id), 'name': it.get('name') or '',
                       'group_title': ((it.get('group') or {}).get('title') or ''), 'url': it.get('url') or ''}
                for field, cid in ids.items():
                    rec[field] = vals.get(cid, '')
                out.append(rec)
            cursor = page.get('cursor')
            if not cursor:
                break
            nxt = graphql(
                f'query($c:String!){{next_items_page(cursor:$c, limit:200){{cursor items{{ {fields} }}}}}}',
                {'c': cursor})
            page = nxt.get('next_items_page') or {}
    return out


def _num(text):
    try:
        return Decimal(str(text).replace('$', '').replace(',', '').strip())
    except Exception:
        return None


def save_jobs(conn, jobs):
    cur = conn.cursor()
    for j in jobs:
        cur.execute(
            '''INSERT INTO materials_jobs (job_id, board_id, name, group_title, proposal_number,
               proposal_norm, pm, consultant, mgmt_company, job_size, supply_cost, url, seen_at)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NOW())
               ON CONFLICT (job_id) DO UPDATE SET board_id=EXCLUDED.board_id, name=EXCLUDED.name,
               group_title=EXCLUDED.group_title, proposal_number=EXCLUDED.proposal_number,
               proposal_norm=EXCLUDED.proposal_norm, pm=EXCLUDED.pm, consultant=EXCLUDED.consultant,
               mgmt_company=EXCLUDED.mgmt_company, job_size=EXCLUDED.job_size,
               supply_cost=EXCLUDED.supply_cost, url=EXCLUDED.url, seen_at=NOW()''',
            (j['job_id'], j.get('board_id') or '', (j.get('name') or '')[:300],
             j.get('group_title') or '', (j.get('proposal_number') or '')[:80],
             rp.normalize_po(j.get('proposal_number') or ''), j.get('pm') or '',
             j.get('consultant') or '', (j.get('mgmt_company') or '')[:200],
             _num(j.get('job_size')), _num(j.get('supply_cost')), j.get('url') or ''),
        )


def rematch(conn):
    """Point every unassigned or auto-matched document at its job again."""
    jobs = _q(conn, 'SELECT job_id, proposal_number FROM materials_jobs')
    index = build_job_index(jobs)
    po_map = {r['po_norm']: r['job_id'] for r in _q(conn, 'SELECT po_norm, job_id FROM materials_po_map')}
    docs = _q(conn, "SELECT id, po_norm, job_id, match_how FROM materials_docs")
    cur = conn.cursor()
    changed = 0
    for d in docs:
        job_id, how = match_po(d['po_norm'] or '', index, po_map)
        if job_id == 0:
            job_id, how = None, 'not_a_job'
        if (d['job_id'], d['match_how']) != (job_id, how):
            cur.execute('UPDATE materials_docs SET job_id=%s, match_how=%s WHERE id=%s', (job_id, how, d['id']))
            changed += 1
    return changed


# ── Flags, in date order ────────────────────────────────────────────────────


def compare_price(row):
    """What a purchase says about the store's regular price for us.

    A sale or promo (a percent discount) is temporary, so the list price is
    what we would pay next time. A special (job or PRC) price is the price
    for that account and job. Otherwise what we paid.
    """
    if row.get('price_type') == 'sale' and row.get('unit_list') is not None:
        return row['unit_list']
    return row.get('unit_paid')


def off_pct(row):
    """Percent off list on this line, from the receipt or from the two prices."""
    if row.get('discount_pct') is not None:
        return Decimal(row['discount_pct'])
    lst, paid = row.get('unit_list'), row.get('unit_paid')
    if lst in (None, 0) or paid is None:
        return None
    lst = Decimal(lst)
    if lst <= 0:
        return None
    return ((lst - Decimal(paid)) / lst * Decimal('100')).quantize(Decimal('0.01'))


def discount_held(history, row):
    """How many buys at this store, including this one, carried about the same sale percent."""
    if row.get('price_type') != 'sale':
        return 0
    pct = off_pct(row)
    if pct is None:
        return 0
    place = (row.get('supplier') or '', row.get('store') or '')
    n = 0
    for other in history:
        if (other.get('supplier') or '', other.get('store') or '') != place:
            continue
        if other.get('price_type') != 'sale':
            continue
        got = off_pct(other)
        if got is not None and abs(got - pct) <= Decimal('1.5'):
            n += 1
    return n


def plan_unit(row, history):
    """Price to plan on next time, and why.

    A one-time sale or a special is not the next price: plan on list. A sale
    percent that has already shown up on another buy at that store is the
    price to plan on. A special is never the planned price, even when it
    repeats, because a job price or a Special Buy may not be offered again.
    """
    paid, lst = row.get('unit_paid'), row.get('unit_list')
    kind = row.get('price_type') or 'list'
    if kind == 'special' and lst is not None:
        return Decimal(lst), 'special'
    if kind == 'sale' and lst is not None:
        if paid is not None and discount_held(history, row) >= 2:
            return Decimal(paid), 'standing'
        return Decimal(lst), 'sale'
    if paid is None and lst is None:
        return None, 'paid'
    if paid is None:
        return Decimal(lst), 'paid'
    return Decimal(paid), 'paid'


def _dollars(amount):
    return f"${Decimal(amount):,.2f}"


def plan_note(basis, price, paid, lst, pct, times):
    """One sentence for the item page and an estimate line. Empty when the last price is the plan."""
    if basis == 'special' and paid is not None and lst is not None:
        return (f"Last buy was a special at {_dollars(paid)}, against {_dollars(lst)} list. "
                f"Plan on {_dollars(price)} unless they offer the special again.")
    if basis == 'sale' and paid is not None:
        off = f"{Decimal(pct):.0f}% off, " if pct is not None else ''
        return (f"Last buy was a discount ({off}paid {_dollars(paid)}). "
                f"Plan on {_dollars(price)} unless that discount is offered again.")
    if basis == 'standing' and pct is not None:
        return (f"This {Decimal(pct):.0f}% discount has been on {times} buys at this store. "
                f"Plan on {_dollars(price)}.")
    return ''


def discount_label(row):
    """One or two words for a past buy. The dollars stay behind the click."""
    kind = row.get('price_type') or 'list'
    if kind == 'list':
        return ''
    pct = off_pct(row)
    if kind == 'special':
        return 'Special'
    if pct is not None:
        return f"{pct:.0f}% off"
    return 'Discount'


def book_price(row):
    """The price a line is compared by inside its own price book: the special
    price when there is one, else the list price (so a sale ending is not a
    price increase), else what we paid."""
    if row.get('price_type') == 'special':
        return row.get('unit_paid')
    return row.get('unit_list') if row.get('unit_list') is not None else row.get('unit_paid')


def check_alerts(conn):
    """Work out flags for lines not yet checked. Returns how many were made.

    Like is compared with like:
    - Within one price book (an SW account + job, or a Home Depot), the last
      purchase of the item. A list price that went up is a price jump; a sale
      that ended is not. A special price last time and none this time is
      "special price not applied".
    - Against other stores and price books in the last 180 days, by their
      regular price (sale prices are not held against us). A special price
      from another account or job is named as such, since it may not apply.
    """
    lines = _q(conn, '''
        SELECT l.id, l.item_key, l.qty, l.unit_list, l.unit_paid, l.price_type, d.doc_date,
               d.supplier, d.store_number, d.store_location, d.kind, d.price_book
        FROM materials_lines l JOIN materials_docs d ON d.id = l.doc_id
        WHERE NOT l.alert_checked
        ORDER BY d.doc_date NULLS LAST, l.id''')
    made = 0
    cur = conn.cursor()
    for ln in lines:
        if ln['kind'] in PURCHASE_KINDS and ln['kind'] != 'credit' and ln['unit_paid'] is not None \
                and ln['doc_date'] is not None and (ln['qty'] or 0) > 0 and ln['item_key']:
            prev = _q(conn, '''
                SELECT l.unit_list, l.unit_paid, l.price_type, d.doc_date
                FROM materials_lines l JOIN materials_docs d ON d.id = l.doc_id
                WHERE l.item_key = %s AND l.id <> %s AND d.kind IN ('invoice','receipt')
                  AND d.price_book = %s
                  AND l.qty > 0 AND d.doc_date < %s AND d.doc_date >= %s
                ORDER BY d.doc_date DESC, l.id DESC LIMIT 1''',
                (ln['item_key'], ln['id'], ln['price_book'] or '', ln['doc_date'],
                 ln['doc_date'] - timedelta(days=HISTORY_DAYS)),
                one=True)
            kind = detail = None
            if prev:
                if prev['price_type'] == 'special' and ln['price_type'] != 'special':
                    miss = price_jump(prev['unit_paid'], ln['unit_paid'], ln['qty'])
                    if miss:
                        kind, detail = KIND_SPECIAL_MISSING, dict(miss, prev_price=float(prev['unit_paid']),
                                                                  prev_date=str(prev['doc_date']))
                else:
                    jump = price_jump(book_price(prev), book_price(ln), ln['qty'])
                    if jump:
                        kind, detail = KIND_PRICE_JUMP, dict(jump, prev_price=float(book_price(prev)),
                                                             prev_date=str(prev['doc_date']),
                                                             prev_type=prev['price_type'])
            others = _q(conn, '''
                SELECT l.unit_list, l.unit_paid, l.price_type, d.supplier, d.store_number,
                       d.store_location, d.doc_date, d.price_book, d.sw_job
                FROM materials_lines l JOIN materials_docs d ON d.id = l.doc_id
                WHERE l.item_key = %s AND d.kind IN ('invoice','receipt') AND l.qty > 0 AND l.id <> %s
                  AND (d.store_number <> %s OR d.price_book <> %s)
                  AND d.doc_date <= %s AND d.doc_date >= %s''',
                (ln['item_key'], ln['id'], ln['store_number'] or '', ln['price_book'] or '',
                 ln['doc_date'], ln['doc_date'] - timedelta(days=ELSEWHERE_DAYS)))
            for o in others:
                o['store'] = store_label(o)
                o['unit_paid'] = compare_price(o)
                o['special_elsewhere'] = (o['price_type'] == 'special' and o['price_book'] != ln['price_book'])
            cheaper = cheaper_elsewhere(ln['unit_paid'], ln['qty'], others)
            # One flag per purchase. When both apply, it is the price-book
            # flag that also names the cheaper store, not two rows.
            if kind and cheaper:
                detail['elsewhere'] = cheaper
            elif cheaper:
                kind, detail = KIND_ELSEWHERE, cheaper
            if kind:
                detail['price_type'] = ln['price_type']
                cur.execute(
                    'INSERT INTO materials_alerts (line_id, kind, item_key, detail) VALUES (%s,%s,%s,%s) '
                    'ON CONFLICT (line_id, kind) DO NOTHING',
                    (ln['id'], kind, ln['item_key'], json.dumps(detail)))
                made += cur.rowcount
        cur.execute('UPDATE materials_lines SET alert_checked = TRUE WHERE id = %s', (ln['id'],))
    return made


# ── One run ─────────────────────────────────────────────────────────────────


def _record(get_db_fn, ok, error, result, read_since=None, jobs_refreshed=False):
    conn = get_db_fn()
    if not conn:
        return
    try:
        _status(conn)
        _q(conn, '''UPDATE materials_sync_status SET last_run_at = NOW(),
                    last_ok_at = CASE WHEN %s THEN NOW() ELSE last_ok_at END,
                    last_error = %s, last_result = %s,
                    read_since = COALESCE(%s, read_since),
                    jobs_refreshed_at = CASE WHEN %s THEN NOW() ELSE jobs_refreshed_at END
                    WHERE id = 1''',
           (ok, (error or '')[:500], json.dumps(result, default=str), read_since, jobs_refreshed))
        conn.commit()
    finally:
        conn.close()


def run_sync(get_db_fn, *, budget_seconds=80, force_jobs=False, fetch_jobs_fn=None,
             open_mailbox_fn=None, now=None):
    """Read new mail, save documents, match jobs, work out flags.

    Returns a dict: ok, more (call again: mail left to read), messages, docs,
    lines, alerts, unmatched, error. Safe to repeat and to interrupt.
    """
    started = time.monotonic()
    now = now or datetime.now(timezone.utc)
    result = {'ok': True, 'more': False, 'messages': 0, 'docs': 0, 'lines': 0,
              'alerts': 0, 'error': '', 'jobs': None}
    conn = get_db_fn()
    if not conn:
        return dict(result, ok=False, error='The Hub database is not answering.')
    jobs_refreshed = False
    read_since = None
    try:
        status = _status(conn)

        # 1. Jobs, at most every few hours: they change slowly.
        last_jobs = status.get('jobs_refreshed_at')
        if force_jobs or not last_jobs or (now - last_jobs).total_seconds() > JOBS_REFRESH_SECONDS:
            try:
                jobs = (fetch_jobs_fn or fetch_jobs)()
                save_jobs(conn, jobs)
                conn.commit()
                jobs_refreshed = True
                result['jobs'] = len(jobs)
            except Exception as exc:
                conn.rollback()
                result['jobs_error'] = f'monday: {type(exc).__name__}'
                print(f'materials: job refresh failed: {type(exc).__name__}: {exc}')

        # 2. Mail. A parser upgrade clears what the old parser saved and
        # reads the mail again (only mail on or after read_from()).
        if int(status.get('parse_version') or 0) < PARSE_VERSION:
            _q(conn, 'DELETE FROM materials_alerts')
            _q(conn, 'DELETE FROM materials_lines')
            _q(conn, 'DELETE FROM materials_docs')
            _q(conn, 'DELETE FROM materials_messages')
            _q(conn, 'UPDATE materials_sync_status SET read_since = NULL, parse_version = %s WHERE id = 1',
               (PARSE_VERSION,))
            conn.commit()
            status['read_since'] = None
        since = status.get('read_since')
        if since:
            since = since - timedelta(days=OVERLAP_DAYS)
        else:
            lookback = int(os.environ.get('MATERIALS_LOOKBACK_DAYS') or DEFAULT_LOOKBACK_DAYS)
            since = (now - timedelta(days=lookback)).date()
        floor = read_from()
        if since < floor:
            since = floor
        # Old rows from before the floor (Derek's mail) hold no documents:
        # drop them so his senders and subjects do not sit in the Hub.
        _q(conn, 'DELETE FROM materials_messages WHERE docs = 0 AND received_at < %s', (floor,))
        conn.commit()
        box = (open_mailbox_fn or _open_mailbox)()
        finished = True
        try:
            typ, data = box.search(None, 'SINCE', imap_date(since))
            nums = (data[0] or b'').split() if typ == 'OK' else []
            seen = {r['message_id'] for r in _q(conn, 'SELECT message_id FROM materials_messages')}
            # Message-IDs for every message in one round trip per 500, not
            # one per message: with a few thousand messages the one-by-one
            # check used the whole call before reaching new mail (found
            # 2026-12-04: 100+ calls that each read nothing).
            mids = message_ids(box, nums)
            todo = [n for n in reversed(nums)  # newest first
                    if mids.get(n, f'imap:{n.decode()}') not in seen]
            for num in todo:
                if time.monotonic() - started > budget_seconds:
                    finished = False
                    break
                mid = mids.get(num) or f'imap:{num.decode()}'
                if mid in seen:  # the same message twice (e.g. in two labels)
                    continue
                typ, raw = box.fetch(num, '(BODY.PEEK[])')
                if typ != 'OK' or not raw or not isinstance(raw[0], tuple):
                    continue
                msg = email.message_from_bytes(raw[0][1])
                sender = _decode(msg.get('From'))
                subject = _decode(msg.get('Subject'))
                try:
                    received = email.utils.parsedate_to_datetime(msg.get('Date'))
                except Exception:
                    received = None
                pdfs = pdf_attachments(msg)
                saved = 0
                notes = []
                for name, blob in pdfs:
                    sha = hashlib.sha256(blob).hexdigest()
                    text = rp.pdf_text(blob)
                    for doc in rp.parse(text, sender):
                        if doc.get('kind') == rp.KIND_STATEMENT:
                            notes.append('statement skipped')
                            continue
                        if save_document(conn, doc, mid, name, sha):
                            saved += 1
                            result['docs'] += 1
                            result['lines'] += len(doc.get('lines') or [])
                _q(conn, '''INSERT INTO materials_messages (message_id, received_at, sender, subject, pdfs, docs, note)
                            VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (message_id) DO NOTHING''',
                   (mid, received, sender[:200],
                    # Keep the subject only for mail with a PDF; the rest is
                    # ordinary mail that has no business in the Hub.
                    subject[:300] if pdfs else '',
                    len(pdfs), saved, '; '.join(notes)[:300]))
                conn.commit()
                seen.add(mid)
                result['messages'] += 1
        finally:
            _close(box)
        result['more'] = not finished
        if finished:
            read_since = now.date()

        # 3. Jobs, 4. flags.
        rematch(conn)
        result['alerts'] = check_alerts(conn)
        conn.commit()
        row = _q(conn, "SELECT COUNT(*) AS n FROM materials_docs WHERE job_id IS NULL "
                       "AND match_how <> 'not_a_job' AND kind IN ('invoice','receipt','credit')", one=True)
        result['unmatched'] = int(row['n']) if row else 0
    except MaterialsConfigError as exc:
        conn.rollback()
        result.update(ok=False, error=str(exc))
    except Exception as exc:
        conn.rollback()
        result.update(ok=False, error=f'{type(exc).__name__}: {str(exc)[:200]}')
        print(f'materials sync failed: {type(exc).__name__}: {exc}')
    finally:
        conn.close()
    _record(get_db_fn, result['ok'], result['error'], result, read_since, jobs_refreshed)
    return result


# ── Reading for pages and email ─────────────────────────────────────────────


def sync_status(conn):
    s = dict(_status(conn))
    try:
        s['last_result'] = json.loads(s.get('last_result') or '{}')
    except Exception:
        s['last_result'] = {}
    s['configured'] = imap_configured()
    return s


def counts(conn):
    row = _q(conn, '''
        SELECT
          (SELECT COUNT(*) FROM materials_docs WHERE kind IN ('invoice','receipt','credit')) AS docs,
          (SELECT COUNT(*) FROM materials_lines l JOIN materials_docs d ON d.id=l.doc_id
             WHERE d.kind IN ('invoice','receipt','credit')) AS lines,
          (SELECT COUNT(*) FROM materials_docs WHERE job_id IS NULL AND match_how <> 'not_a_job'
             AND kind IN ('invoice','receipt','credit')) AS unmatched,
          (SELECT COUNT(*) FROM materials_alerts WHERE status = 'open') AS open_alerts,
          (SELECT MIN(doc_date) FROM materials_docs) AS first_date,
          (SELECT MAX(doc_date) FROM materials_docs) AS last_date''', one=True)
    return row or {}


def list_alerts(conn, status='open', limit=1000):
    rows = _q(conn, '''
        SELECT a.id, a.kind, a.item_key, a.detail, a.status, a.status_by, a.status_at, a.created_at,
               l.description, l.sku, l.model, l.size, l.qty, l.unit_paid, l.line_total,
               l.unit_list, l.price_type, l.discount_pct,
               d.id AS doc_id, d.supplier, d.store_number, d.store_location, d.doc_date, d.doc_number,
               d.po_raw, d.job_id, d.sw_job, j.name AS job_name, j.pm, j.url AS job_url,
               COALESCE(y.year_qty, 0) AS year_qty
        FROM materials_alerts a
        JOIN materials_lines l ON l.id = a.line_id
        JOIN materials_docs d ON d.id = l.doc_id
        LEFT JOIN materials_jobs j ON j.job_id = d.job_id
        LEFT JOIN (SELECT l2.item_key, SUM(l2.qty) AS year_qty
                   FROM materials_lines l2 JOIN materials_docs d2 ON d2.id = l2.doc_id
                   WHERE d2.kind IN ('invoice','receipt') AND l2.qty > 0
                     AND d2.doc_date >= CURRENT_DATE - 365
                   GROUP BY l2.item_key) y ON y.item_key = a.item_key
        WHERE (%s = 'all' OR a.status = %s)
        ORDER BY d.doc_date DESC NULLS LAST, a.id DESC LIMIT %s''', (status, status, limit))
    for r in rows:
        try:
            r['detail'] = json.loads(r['detail'] or '{}')
        except Exception:
            r['detail'] = {}
        r['store'] = store_label(r)
        r['label'] = ALERT_LABELS.get(r['kind'], r['kind'])
        # Potential savings: the gap per unit on this purchase times how
        # much of the item we bought in the last year.
        extra = float(r['detail'].get('extra') or 0)
        qty = abs(float(r['qty'] or 0))
        per_unit = extra / qty if qty else 0
        r['per_unit'] = per_unit
        r['potential'] = per_unit * max(float(r['year_qty'] or 0), qty)
    return rows


ALERT_GROUPS = (('job', 'Job'), ('date', 'Date'), ('item', 'Item'), ('supplier', 'Store'))


def group_alerts(alerts, by='job', min_extra=0, sort='savings', skip_special=False):
    """Price flags folded into groups for the page: one row per job (or
    purchase date, item, store), with the flag count, dollars over on these
    purchases, and potential savings a year. Biggest savings first, or
    newest first. Each flag keeps its own row inside its group.

    ``skip_special`` drops "cheaper elsewhere" flags whose cheaper price was
    another account's or job's special price, which may not apply here.
    """
    groups = {}
    order = []
    kept = []
    for a in alerts:
        d = a.get('detail') or {}
        a['extra'] = float(d.get('extra') or 0)
        a.setdefault('potential', a['extra'])
        if min_extra and a['extra'] < min_extra:
            continue
        if skip_special and a.get('kind') == KIND_ELSEWHERE and d.get('other_special'):
            continue
        kept.append(a)
        if by == 'date':
            key, title, sub = str(a.get('doc_date') or ''), a.get('doc_date'), ''
        elif by == 'item':
            key, title, sub = a.get('item_key'), a.get('description') or a.get('item_key'), a.get('sku') or ''
        elif by == 'supplier':
            key = f"{a.get('supplier')} {a.get('store')}"
            title, sub = key, ''
        else:
            key = a.get('job_id') or f"po:{a.get('po_raw') or ''}"
            title = a.get('job_name') or f"No job (PO {a.get('po_raw') or 'blank'})"
            sub = f"PM {a['pm']}" if a.get('pm') else ''
        if key not in groups:
            groups[key] = {'key': key, 'title': title, 'sub': sub, 'by': by, 'flags': [],
                           'extra': 0.0, 'potential': 0.0, 'last': a.get('doc_date'), '_items': {}}
            order.append(key)
        g = groups[key]
        g['flags'].append(a)
        g['extra'] += a['extra']
        # Potential is a yearly figure per item, so an item flagged twice in
        # one group counts once (its larger figure).
        item = a.get('item_key')
        if a['potential'] > g['_items'].get(item, 0):
            g['_items'][item] = a['potential']
        if a.get('doc_date') and (not g['last'] or a['doc_date'] > g['last']):
            g['last'] = a['doc_date']
    out = [groups[k] for k in order]
    for g in out:
        g['potential'] = sum(g.pop('_items').values())
        if sort == 'savings':
            g['flags'].sort(key=lambda a: -a['potential'])
    if by == 'date':
        pass  # already newest first
    elif sort == 'savings':
        out.sort(key=lambda g: -g['potential'])
    else:
        out.sort(key=lambda g: str(g['last'] or ''), reverse=True)
    return out, kept


def unmatched(conn):
    """Documents with no job, grouped by the PO as typed."""
    rows = _q(conn, '''
        SELECT d.po_norm, MIN(d.po_raw) AS po_raw, COUNT(*) AS docs, SUM(d.lines_total) AS total,
               MIN(d.doc_date) AS first_date, MAX(d.doc_date) AS last_date,
               array_agg(DISTINCT d.supplier) AS suppliers, MAX(d.match_how) AS how
        FROM materials_docs d
        WHERE d.job_id IS NULL AND d.match_how <> 'not_a_job' AND d.kind IN ('invoice','receipt','credit')
        GROUP BY d.po_norm ORDER BY MAX(d.doc_date) DESC NULLS LAST''')
    return rows


def unmatched_docs(conn, po_norm):
    return _q(conn, '''
        SELECT d.*, (SELECT string_agg(l.description, '; ' ORDER BY l.line_no)
                     FROM materials_lines l WHERE l.doc_id = d.id) AS items
        FROM materials_docs d WHERE d.job_id IS NULL AND d.po_norm = %s
        ORDER BY d.doc_date DESC''', (po_norm,))


def jobs_with_materials(conn):
    return _q(conn, '''
        SELECT j.job_id, j.name, j.group_title, j.proposal_number, j.pm, j.consultant, j.mgmt_company,
               j.job_size, j.supply_cost, j.url, COUNT(DISTINCT d.id) AS docs,
               SUM(d.lines_total) AS materials, MAX(d.doc_date) AS last_date
        FROM materials_jobs j JOIN materials_docs d ON d.job_id = j.job_id
        WHERE d.kind IN ('invoice','receipt','credit')
        GROUP BY j.job_id ORDER BY MAX(d.doc_date) DESC NULLS LAST''')


def job_detail(conn, job_id):
    job = _q(conn, 'SELECT * FROM materials_jobs WHERE job_id = %s', (job_id,), one=True)
    docs = _q(conn, '''SELECT * FROM materials_docs WHERE job_id = %s
                       AND kind IN ('invoice','receipt','credit') ORDER BY doc_date DESC, id DESC''', (job_id,))
    lines = _q(conn, '''SELECT l.*, d.doc_date, d.supplier, d.store_number, d.store_location, d.doc_number
                        FROM materials_lines l JOIN materials_docs d ON d.id = l.doc_id
                        WHERE d.job_id = %s AND d.kind IN ('invoice','receipt','credit')
                        ORDER BY d.doc_date DESC, l.doc_id, l.line_no''', (job_id,))
    for ln in lines:
        ln['store'] = store_label(ln)
    return job, docs, lines


def items_summary(conn, query='', limit=300):
    like = f"%{query.strip()}%" if query.strip() else '%'
    rows = _q(conn, '''
        SELECT l.item_key, MAX(l.description) AS description, MAX(l.size) AS size,
               MAX(d.supplier) AS supplier, COUNT(*) AS times, SUM(l.qty) AS qty,
               SUM(l.line_total) AS spent, MIN(l.unit_paid) AS low, MAX(l.unit_paid) AS high,
               MAX(d.doc_date) AS last_date,
               (SELECT l2.unit_paid FROM materials_lines l2 JOIN materials_docs d2 ON d2.id=l2.doc_id
                 WHERE l2.item_key = l.item_key AND d2.kind IN ('invoice','receipt') AND l2.qty > 0
                 ORDER BY d2.doc_date DESC, l2.id DESC LIMIT 1) AS last_price
        FROM materials_lines l JOIN materials_docs d ON d.id = l.doc_id
        WHERE d.kind IN ('invoice','receipt') AND l.qty > 0
          AND (l.description ILIKE %s OR l.sku ILIKE %s OR l.model ILIKE %s OR l.item_key ILIKE %s)
        GROUP BY l.item_key
        ORDER BY SUM(l.line_total) DESC NULLS LAST LIMIT %s''', (like, like, like, like, limit))
    return rows


def item_detail(conn, item_key):
    history = _q(conn, '''
        SELECT l.*, d.doc_date, d.supplier, d.store_number, d.store_location, d.doc_number, d.po_raw,
               d.job_id, j.name AS job_name
        FROM materials_lines l JOIN materials_docs d ON d.id = l.doc_id
        LEFT JOIN materials_jobs j ON j.job_id = d.job_id
        WHERE l.item_key = %s AND d.kind IN ('invoice','receipt') AND l.qty > 0
        ORDER BY d.doc_date DESC, l.id DESC''', (item_key,))
    for h in history:
        h['store'] = store_label(h)
        h['discount_label'] = discount_label(h)
    quotes = _q(conn, '''SELECT * FROM materials_supplier_prices WHERE item_key = %s AND NOT archived
                         ORDER BY entered_at DESC''', (item_key,))
    current, new = suggest_suppliers(history, quotes)
    return history, quotes, current, new


def assign_po(conn, po_norm, job_id, user_key):
    po_norm = rp.normalize_po(po_norm or '')
    if not po_norm:
        raise ValueError('That purchase has no PO to remember. Ask the store to add one next time.')
    if job_id:
        row = _q(conn, 'SELECT job_id FROM materials_jobs WHERE job_id = %s', (job_id,), one=True)
        if not row:
            raise ValueError('That job is not on the Production Board list.')
    _q(conn, '''INSERT INTO materials_po_map (po_norm, job_id, set_by, set_at) VALUES (%s,%s,%s,NOW())
                ON CONFLICT (po_norm) DO UPDATE SET job_id=EXCLUDED.job_id, set_by=EXCLUDED.set_by, set_at=NOW()''',
       (po_norm, int(job_id or 0), user_key))
    rematch(conn)
    conn.commit()


def set_alert_status(conn, alert_id, status, user_key):
    if status not in ALERT_STATUSES:
        raise ValueError('Unknown status.')
    _q(conn, 'UPDATE materials_alerts SET status=%s, status_by=%s, status_at=NOW() WHERE id=%s',
       (status, user_key, alert_id))
    conn.commit()


def add_supplier_price(conn, item_key, supplier, price, unit, source, note, user_key):
    supplier = (supplier or '').strip()[:120]
    if not item_key or not supplier:
        raise ValueError('Give the supplier and the price.')
    p = _num(price)
    if p is None or p <= 0:
        raise ValueError('The price has to be a number above zero.')
    source = source if source in ('quote', 'published') else 'quote'
    _q(conn, '''INSERT INTO materials_supplier_prices (item_key, supplier, price, unit, source, note, entered_by)
                VALUES (%s,%s,%s,%s,%s,%s,%s)''',
       (item_key, supplier, p, (unit or '')[:40], source, (note or '')[:300], user_key))
    conn.commit()


def job_choices(conn):
    return _q(conn, '''SELECT job_id, name, proposal_number, group_title FROM materials_jobs
                       ORDER BY (group_title ILIKE '%%completed%%'), name''')


# ── What to ask suppliers for ───────────────────────────────────────────────


def negotiation_list(conn, supplier='', days=365, limit=60):
    """Items ranked by what a better price would be worth, for a discount ask.

    Per item over the last ``days``: spend, quantity, how often and at how
    many stores; our best price, the average we paid, and what paying our
    best every time would have saved ("paid over our best"). Also annualized
    spend, since the receipts may cover less than a year. Credits are left
    out. ``supplier`` filters by name (Sherwin-Williams, Home Depot).
    """
    rows = _q(conn, '''
        SELECT l.item_key, MAX(l.description) AS description, MAX(l.size) AS size,
               MAX(l.sku) AS sku, MAX(d.supplier) AS supplier,
               COUNT(*) AS times, COUNT(DISTINCT d.store_number) AS stores,
               COUNT(DISTINCT d.job_id) AS jobs,
               SUM(l.qty) AS qty, SUM(l.line_total) AS spend,
               MIN(l.unit_paid) AS best, MAX(l.unit_paid) AS worst,
               SUM(CASE WHEN l.price_type = 'special' THEN 1 ELSE 0 END) AS special_times,
               SUM(CASE WHEN l.price_type = 'sale' THEN 1 ELSE 0 END) AS sale_times,
               MIN(d.doc_date) AS first_date, MAX(d.doc_date) AS last_date
        FROM materials_lines l JOIN materials_docs d ON d.id = l.doc_id
        WHERE d.kind IN ('invoice','receipt') AND l.qty > 0 AND l.unit_paid IS NOT NULL
          AND l.line_total > 0 AND d.doc_date >= CURRENT_DATE - %s
          AND (%s = '' OR d.supplier = %s)
        GROUP BY l.item_key''', (days, supplier or '', supplier or ''))
    span = _q(conn, '''SELECT MIN(d.doc_date) AS a, MAX(d.doc_date) AS b FROM materials_docs d
                       WHERE d.kind IN ('invoice','receipt') AND d.doc_date >= CURRENT_DATE - %s
                         AND (%s = '' OR d.supplier = %s)''', (days, supplier or '', supplier or ''), one=True)
    covered = 0
    if span and span['a'] and span['b']:
        covered = max((span['b'] - span['a']).days + 1, 30)
    factor = (Decimal(days) / Decimal(covered)) if covered and covered < days else Decimal('1')
    total = Decimal('0')
    for r in rows:
        spend = Decimal(r['spend'] or 0)
        qty = Decimal(r['qty'] or 0)
        r['avg'] = (spend / qty) if qty else None
        r['over_best'] = max(spend - qty * Decimal(r['best'] or 0), Decimal('0')) if qty else Decimal('0')
        r['year_spend'] = spend * factor
        total += spend
    rows.sort(key=lambda r: -r['spend'])
    running = Decimal('0')
    for i, r in enumerate(rows, start=1):
        running += Decimal(r['spend'] or 0)
        r['rank'] = i
        r['cum_share'] = float(running / total) if total else 0.0
    summary = {
        'items': len(rows), 'spend': total, 'year_spend': total * factor, 'covered_days': covered,
        'factor': float(factor), 'first': span['a'] if span else None, 'last': span['b'] if span else None,
        'over_best': sum((r['over_best'] for r in rows), Decimal('0')),
    }
    # How many items make up 80% of spend: the list worth taking to a rep.
    summary['items_80'] = next((r['rank'] for r in rows if r['cum_share'] >= 0.8), len(rows))
    return rows[:limit], summary


def negotiation_csv(rows, summary, pct, supplier):
    import csv
    import io
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([f"Items to ask {supplier or 'suppliers'} for a better price on"])
    w.writerow([f"Purchases {summary['first']} to {summary['last']}; yearly figures scaled to 12 months"])
    w.writerow([])
    w.writerow(['Rank', 'Item', 'Size', 'Code', 'Times bought', 'Qty', 'Spend', 'Yearly spend (est.)',
                'Avg paid', 'Best paid', f'Save a year at {pct}% off', 'Paid over our best',
                'Times on special price'])
    p = Decimal(pct) / 100
    for r in rows:
        w.writerow([r['rank'], r['description'], r['size'], r['sku'], r['times'], format(float(r['qty']), 'g'),
                    f"{r['spend']:.2f}", f"{r['year_spend']:.2f}",
                    '' if r['avg'] is None else f"{r['avg']:.2f}", f"{Decimal(r['best']):.2f}",
                    f"{r['year_spend'] * p:.2f}", f"{r['over_best']:.2f}", r['special_times']])
    return buf.getvalue()


# ── Estimates ───────────────────────────────────────────────────────────────


def item_history(conn, item_key, days=HISTORY_DAYS):
    rows = _q(conn, '''
        SELECT l.unit_paid, l.unit_list, l.price_type, l.discount_pct, l.description, l.size,
               d.doc_date, d.supplier, d.store_number, d.store_location
        FROM materials_lines l JOIN materials_docs d ON d.id = l.doc_id
        WHERE l.item_key = %s AND d.kind IN ('invoice','receipt') AND l.qty > 0
          AND d.doc_date >= CURRENT_DATE - %s
        ORDER BY d.doc_date DESC, l.id DESC''', (item_key, days))
    for r in rows:
        r['store'] = store_label(r)
    return rows


def best_price(conn, item_key):
    """Today's best price for an item: the suggested supplier (lowest recent
    price among stores we buy it from, sales counted at list) and, if lower,
    an entered quote from a new supplier. None when we have no price."""
    history = item_history(conn, item_key)
    quotes = _q(conn, '''SELECT * FROM materials_supplier_prices WHERE item_key = %s AND NOT archived
                         ORDER BY entered_at DESC''', (item_key,))
    current, new = suggest_suppliers(history, quotes)
    out = None
    if current:
        out = {'price': current['price'], 'supplier': current['supplier'], 'store': current['store'],
               'date': current['doc_date'], 'source': 'paid', 'basis': current.get('basis') or 'paid',
               'note': current.get('note') or ''}
    if new and (out is None or Decimal(new['price']) < out['price']):
        out = {'price': Decimal(new['price']), 'supplier': new['supplier'], 'store': '',
               'date': new.get('entered_at'), 'source': new.get('source') or 'quote',
               'basis': 'quote', 'note': ''}
    return out


def search_items(conn, query, limit=15):
    """Items we have bought, for the estimate builder: best price and where."""
    query = (query or '').strip()
    if len(query) < 2:
        return []
    rows = items_summary(conn, query, limit=limit)
    out = []
    for r in rows:
        bp = best_price(conn, r['item_key'])
        out.append({'item_key': r['item_key'], 'description': r['description'] or r['item_key'],
                    'size': r['size'] or '', 'supplier': r['supplier'] or '', 'times': r['times'],
                    'price': float(bp['price']) if bp else None,
                    'where': f"{bp['supplier']} {bp['store']}".strip() if bp else '',
                    'note': (bp or {}).get('note') or ''})
    return out


def list_estimates(conn):
    return _q(conn, '''
        SELECT e.*, j.name AS job_name, COUNT(l.id) AS lines
        FROM materials_estimates e
        LEFT JOIN materials_jobs j ON j.job_id = e.job_id
        LEFT JOIN materials_estimate_lines l ON l.estimate_id = e.id
        WHERE NOT e.archived
        GROUP BY e.id, j.name ORDER BY e.updated_at DESC''')


def create_estimate(conn, name, job_id, user_key):
    name = (name or '').strip()[:200]
    if not name:
        raise ValueError('Give the estimate a name.')
    row = _q(conn, '''INSERT INTO materials_estimates (name, job_id, created_by) VALUES (%s,%s,%s)
                      RETURNING id''', (name, int(job_id) if job_id else None, user_key), one=True)
    conn.commit()
    return row['id']


def update_estimate(conn, est_id, fields):
    sets, vals = [], []
    if 'name' in fields:
        name = (fields.get('name') or '').strip()[:200]
        if not name:
            raise ValueError('Give the estimate a name.')
        sets.append('name = %s'); vals.append(name)
    if 'job_id' in fields:
        sets.append('job_id = %s'); vals.append(int(fields['job_id']) if fields.get('job_id') else None)
    if 'notes' in fields:
        sets.append('notes = %s'); vals.append((fields.get('notes') or '')[:2000])
    if 'archived' in fields:
        sets.append('archived = %s'); vals.append(bool(fields.get('archived')))
    if not sets:
        return
    _q(conn, f"UPDATE materials_estimates SET {', '.join(sets)}, updated_at = NOW() WHERE id = %s",
       tuple(vals) + (est_id,))
    conn.commit()


def add_estimate_line(conn, est_id, item_key, description, qty, price, unit=''):
    if not _q(conn, 'SELECT id FROM materials_estimates WHERE id = %s', (est_id,), one=True):
        raise ValueError('That estimate is gone.')
    q = _num(qty) if qty not in (None, '') else Decimal('1')
    if q is None or q <= 0:
        raise ValueError('The quantity has to be a number above zero.')
    p = None
    if price not in (None, ''):
        p = _num(price)
        if p is None or p < 0:
            raise ValueError('The price has to be a number.')
    item_key = (item_key or '').strip()
    description = (description or '').strip()
    if item_key and not description:
        row = _q(conn, 'SELECT description, size FROM materials_lines WHERE item_key = %s LIMIT 1',
                 (item_key,), one=True)
        if row:
            description = row['description']
            unit = unit or row['size'] or ''
    if not item_key and not description:
        raise ValueError('Pick an item or type what it is.')
    pos = _q(conn, 'SELECT COALESCE(MAX(position), 0) + 1 AS p FROM materials_estimate_lines WHERE estimate_id = %s',
             (est_id,), one=True)['p']
    _q(conn, '''INSERT INTO materials_estimate_lines (estimate_id, position, item_key, description, unit, qty, price)
                VALUES (%s,%s,%s,%s,%s,%s,%s)''',
       (est_id, pos, item_key, description[:300], (unit or '')[:40], q, p))
    _q(conn, 'UPDATE materials_estimates SET updated_at = NOW() WHERE id = %s', (est_id,))
    conn.commit()


def update_estimate_line(conn, line_id, fields):
    row = _q(conn, 'SELECT estimate_id FROM materials_estimate_lines WHERE id = %s', (line_id,), one=True)
    if not row:
        raise ValueError('That line is gone.')
    if fields.get('delete'):
        _q(conn, 'DELETE FROM materials_estimate_lines WHERE id = %s', (line_id,))
    else:
        if 'qty' in fields:
            q = _num(fields.get('qty'))
            if q is None or q <= 0:
                raise ValueError('The quantity has to be a number above zero.')
            _q(conn, 'UPDATE materials_estimate_lines SET qty = %s WHERE id = %s', (q, line_id))
        if 'price' in fields:
            raw = fields.get('price')
            p = None if raw in (None, '') else _num(raw)
            if raw not in (None, '') and (p is None or p < 0):
                raise ValueError('The price has to be a number.')
            _q(conn, 'UPDATE materials_estimate_lines SET price = %s WHERE id = %s', (p, line_id))
    _q(conn, 'UPDATE materials_estimates SET updated_at = NOW() WHERE id = %s', (row['estimate_id'],))
    conn.commit()


def estimate_detail(conn, est_id):
    """The estimate, its lines priced, totals, and a buy-from list.

    A line's price is the one typed on it, else today's best price for the
    item (see best_price). Lines with neither are counted as unpriced.
    """
    est = _q(conn, '''SELECT e.*, j.name AS job_name FROM materials_estimates e
                      LEFT JOIN materials_jobs j ON j.job_id = e.job_id WHERE e.id = %s''', (est_id,), one=True)
    if not est:
        return None, [], {}
    lines = _q(conn, '''SELECT * FROM materials_estimate_lines WHERE estimate_id = %s
                        ORDER BY position, id''', (est_id,))
    total = Decimal('0')
    unpriced = 0
    by_place = {}
    for ln in lines:
        bp = best_price(conn, ln['item_key']) if ln['item_key'] else None
        ln['best'] = bp
        if ln['price'] is not None:
            ln['unit_price'], ln['price_from'] = Decimal(ln['price']), 'typed'
            place = 'Price typed in'
        elif bp:
            ln['unit_price'], ln['price_from'] = bp['price'], bp['source']
            place = f"{bp['supplier']} {bp['store']}".strip()
        else:
            ln['unit_price'], ln['price_from'] = None, ''
            place = 'No price yet'
        ln['place'] = place
        if ln['unit_price'] is None:
            unpriced += 1
            ln['amount'] = None
        else:
            ln['amount'] = (ln['unit_price'] * Decimal(ln['qty'])).quantize(Decimal('0.01'))
            total += ln['amount']
        b = by_place.setdefault(place, {'place': place, 'lines': 0, 'amount': Decimal('0')})
        b['lines'] += 1
        b['amount'] += ln['amount'] or 0
    summary = {'total': total, 'unpriced': unpriced,
               'by_place': sorted(by_place.values(), key=lambda b: -b['amount'])}
    return est, lines, summary


def estimate_csv(est, lines, summary):
    import csv
    import io
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(['Estimate', est['name']])
    if est.get('job_name'):
        w.writerow(['Job', est['job_name']])
    w.writerow([])
    w.writerow(['Item', 'Unit', 'Qty', 'Unit price', 'Amount', 'Buy at', 'Item code'])
    for ln in lines:
        w.writerow([ln['description'], ln['unit'], format(float(ln['qty']), 'g'),
                    '' if ln['unit_price'] is None else f"{ln['unit_price']:.2f}",
                    '' if ln['amount'] is None else f"{ln['amount']:.2f}", ln['place'], ln['item_key']])
    w.writerow([])
    w.writerow(['Total', '', '', '', f"{summary['total']:.2f}"])
    return buf.getvalue()


# ── Alert email ─────────────────────────────────────────────────────────────


def alert_recipients(users, alerts):
    """Thomas and Stephanie always (MATERIALS_ALERT_EMAILS overrides), plus the
    PM named on each flagged job.

    The PM is found by the Production Board's Project Manager text equalling
    a Hub display name. This is routing an email, not merging records, so a
    miss only means the PM is left off; Thomas and Stephanie still get it.
    """
    raw = os.environ.get('MATERIALS_ALERT_EMAILS') or ''
    base = [e.strip() for e in raw.split(',') if e.strip()]
    if not base:
        for key in ('thomas_ellison', 'stephanie_whetstone'):
            em = (users.get(key) or {}).get('email')
            if em:
                base.append(em)
    by_name = {(u.get('display') or '').strip().lower(): u.get('email')
               for u in users.values() if u.get('email') and u.get('role') != 'guest'}
    extra = []
    for a in alerts:
        for name in (a.get('pm') or '').split(','):
            em = by_name.get(name.strip().lower())
            if em and em.lower() not in {x.lower() for x in base + extra}:
                extra.append(em)
    return base + extra


def build_alert_email(alerts, unmatched_count, hub_url):
    from html import escape
    lines = []
    rows = []
    for a in alerts:
        det = a.get('detail') or {}
        what = a.get('description') or a.get('item_key')
        job = a.get('job_name') or f"no job (PO {a.get('po_raw') or 'blank'})"
        if a['kind'] == KIND_SPECIAL_MISSING:
            why = (f"${a['unit_paid']:,.2f} vs the ${det.get('prev_price', 0):,.2f} special (job/PRC) price "
                   f"last time; ask the store to apply it")
        elif a['kind'] == KIND_PRICE_JUMP:
            why = (f"${a['unit_paid']:,.2f} vs ${det.get('prev_price', 0):,.2f} last time "
                   f"(+{det.get('pct', 0) * 100:.0f}%, ${det.get('extra', 0):,.2f} more on this line)")
            other = det.get('elsewhere')
            if other:
                why += (f"; ${other.get('other_price', 0):,.2f} at {other.get('other_supplier', '')} "
                        f"{other.get('other_store', '')}")
        else:
            why = (f"${a['unit_paid']:,.2f} here vs ${det.get('other_price', 0):,.2f} at "
                   f"{det.get('other_supplier', '')} {det.get('other_store', '')} "
                   f"({det.get('pct', 0) * 100:.0f}% less)")
            if det.get('other_special'):
                why += ' (a special price on another account or job, may not apply)'
        where = f"{a['supplier']} {a['store']}, {a['doc_date']}"
        lines.append(f"- {a['label']}: {what}. {why}. {where}. Job: {job}.")
        rows.append(
            f"<tr><td style='padding:8px;border-bottom:1px solid #e2e8f0;'><strong>{escape(a['label'])}</strong><br>"
            f"{escape(what)}<br><span style='color:#64748b;'>{escape(where)} · {escape(job)}</span></td>"
            f"<td style='padding:8px;border-bottom:1px solid #e2e8f0;'>{escape(why)}</td></tr>")
    link = f"{hub_url.rstrip('/')}/materials"
    tail = ''
    if unmatched_count:
        tail = f"{unmatched_count} purchase{'s' if unmatched_count != 1 else ''} still need a job."
    n = len(alerts)
    subject = f"Material prices: {n} flag{'s' if n != 1 else ''} from yesterday's receipts"
    text = ('Prices to look at from the latest receipts:\n\n' + '\n'.join(lines)
            + (f'\n\n{tail}' if tail else '') + f'\n\nOpen Materials: {link}\n')
    html = (
        "<div style='font-family:Arial,sans-serif;max-width:680px;'>"
        "<p style='font-size:15px;color:#004C8C;font-weight:bold;'>Prices to look at from the latest receipts</p>"
        f"<table style='border-collapse:collapse;font-size:13px;color:#334155;width:100%;'>{''.join(rows)}</table>"
        + (f"<p style='font-size:13px;color:#334155;'>{escape(tail)}</p>" if tail else '')
        + f"<p><a href='{escape(link)}'>Open Materials in the Hub</a></p></div>")
    return subject, text, html


def send_new_alerts(get_db_fn, users, send_email_fn, hub_url, today=None):
    """Email flags not yet emailed, for purchases dated in the last few days."""
    today = today or date.today()
    conn = get_db_fn()
    if not conn:
        return 0
    try:
        recent = today - timedelta(days=EMAIL_RECENT_DAYS)
        alerts = [a for a in list_alerts(conn, 'open', 500)
                  if a['doc_date'] and a['doc_date'] >= recent]
        ids = {r['id'] for r in _q(conn, 'SELECT id FROM materials_alerts WHERE emailed_at IS NULL')}
        alerts = [a for a in alerts if a['id'] in ids]
        if not alerts:
            return 0
        n_unmatched = int((counts(conn) or {}).get('unmatched') or 0)
        subject, text, html = build_alert_email(alerts, n_unmatched, hub_url)
        recipients = alert_recipients(users, alerts)
        if send_email_fn(subject, text, html, recipients):
            _q(conn, 'UPDATE materials_alerts SET emailed_at = NOW() WHERE id = ANY(%s)',
               ([a['id'] for a in alerts],))
            conn.commit()
            return len(alerts)
        return 0
    finally:
        conn.close()


# ── Routes ──────────────────────────────────────────────────────────────────


def can_use(users, user_key):
    """Everyone on the roster (Thomas, 2026-12-04). Guests never."""
    u = users.get(user_key) or {}
    return bool(u) and u.get('role') != 'guest'


def register_routes(app, get_db_fn, users, require_login, is_leadership_fn,
                    internal_api_ok, send_email_fn, hub_url):
    from flask import jsonify, redirect, render_template, request, session, url_for
    from hub_usage import record_open, record_usage

    def _who():
        return session.get('user_key')

    def _display(key):
        return (users.get(key) or {}).get('display') or (key or '')

    def _deny():
        return jsonify({'error': 'Not available on this login.'}), 403

    @app.route('/materials')
    @require_login
    def materials_page():
        key = _who()
        if not can_use(users, key):
            return redirect(url_for('dashboard'))
        view = request.args.get('view') or 'alerts'
        q = request.args.get('q') or ''
        conn = get_db_fn()
        ctx = {'view': view, 'q': q, 'db_error': False, 'can_sync': is_leadership_fn(key),
               'alert_statuses': ALERT_STATUSES, 'notice': request.args.get('notice') or ''}
        if not conn:
            ctx['db_error'] = True
            return render_template('materials.html', **ctx)
        try:
            ctx['status'] = sync_status(conn)
            ctx['counts'] = counts(conn)
            if view == 'alerts':
                by = request.args.get('by') or 'job'
                if by not in dict(ALERT_GROUPS):
                    by = 'job'
                try:
                    min_extra = float(request.args.get('min') or 0)
                except ValueError:
                    min_extra = 0
                sort = 'newest' if request.args.get('sort') == 'newest' else 'savings'
                skip_special = request.args.get('special') == 'hide'
                alerts = list_alerts(conn, request.args.get('status') or 'open')
                ctx['groups'], ctx['alerts'] = group_alerts(alerts, by, min_extra, sort, skip_special)
                ctx['alert_sort'] = sort
                ctx['alert_special'] = 'hide' if skip_special else 'show'
                # Potential across everything shown, one figure per item.
                per_item = {}
                for a in ctx['alerts']:
                    per_item[a['item_key']] = max(per_item.get(a['item_key'], 0), a['potential'])
                ctx['alerts_potential'] = sum(per_item.values())
                ctx['alert_by'] = by
                ctx['alert_min'] = min_extra
                ctx['alert_groups'] = ALERT_GROUPS
                ctx['alerts_extra'] = sum(a['extra'] for a in ctx['alerts'])
                ctx['alert_filter'] = request.args.get('status') or 'open'
            elif view == 'unmatched':
                ctx['unmatched'] = unmatched(conn)
                ctx['jobs'] = job_choices(conn)
                po = request.args.get('po')
                if po is not None:
                    ctx['po'] = po
                    ctx['po_docs'] = unmatched_docs(conn, po)
            elif view == 'jobs':
                ctx['job_rows'] = jobs_with_materials(conn)
            elif view == 'job':
                job, docs, lines = job_detail(conn, int(request.args.get('id') or 0))
                total = sum((d['lines_total'] or 0) for d in docs)
                ctx.update(job=job, docs=docs, lines=lines, job_total=total)
            elif view == 'prices':
                ctx['items'] = items_summary(conn, q)
            elif view == 'negotiate':
                sup = request.args.get('supplier')
                sup = sup if sup in ('Sherwin-Williams', 'Home Depot', '') else 'Sherwin-Williams'
                try:
                    pct = int(request.args.get('pct') or 10)
                except ValueError:
                    pct = 10
                pct = pct if pct in (3, 5, 10, 15, 20) else 10
                rows, summary = negotiation_list(conn, sup)
                ctx.update(neg_rows=rows, neg_summary=summary, neg_supplier=sup, neg_pct=pct)
            elif view == 'estimates':
                ctx['estimates'] = list_estimates(conn)
                ctx['jobs'] = job_choices(conn)
            elif view == 'estimate':
                est, lines, summary = estimate_detail(conn, int(request.args.get('id') or 0))
                ctx.update(est=est, est_lines=lines, est_summary=summary, jobs=job_choices(conn))
            elif view == 'item':
                key_ = request.args.get('key') or ''
                history, quotes, current, new = item_detail(conn, key_)
                ctx.update(item_key=key_, history=history, quotes=quotes, current=current, new=new)
        finally:
            conn.close()
        try:
            record_open(get_db_fn, key, FEATURE)
        except Exception as e:
            print(f'materials usage: {e}')
        return render_template('materials.html', **ctx)

    @app.route('/api/materials/assign', methods=['POST'])
    @require_login
    def materials_assign():
        key = _who()
        if not can_use(users, key):
            return _deny()
        body = request.get_json(silent=True) or {}
        conn = get_db_fn()
        if not conn:
            return jsonify({'error': 'The Hub database is not answering. Try again in a minute.'}), 503
        try:
            assign_po(conn, body.get('po') or '', int(body.get('job_id') or 0), key)
        except ValueError as exc:
            return jsonify({'error': str(exc)}), 400
        finally:
            conn.close()
        record_usage(get_db_fn, key, FEATURE, 'assign_po', body.get('po') or '')
        return jsonify({'ok': True})

    @app.route('/api/materials/alerts/<int:alert_id>', methods=['POST'])
    @require_login
    def materials_alert_status(alert_id):
        key = _who()
        if not can_use(users, key):
            return _deny()
        body = request.get_json(silent=True) or {}
        conn = get_db_fn()
        if not conn:
            return jsonify({'error': 'The Hub database is not answering. Try again in a minute.'}), 503
        try:
            set_alert_status(conn, alert_id, body.get('status') or '', key)
        except ValueError as exc:
            return jsonify({'error': str(exc)}), 400
        finally:
            conn.close()
        record_usage(get_db_fn, key, FEATURE, 'alert_' + (body.get('status') or ''), str(alert_id))
        return jsonify({'ok': True, 'by': _display(key)})

    @app.route('/api/materials/supplier-price', methods=['POST'])
    @require_login
    def materials_supplier_price():
        key = _who()
        if not can_use(users, key):
            return _deny()
        body = request.get_json(silent=True) or {}
        conn = get_db_fn()
        if not conn:
            return jsonify({'error': 'The Hub database is not answering. Try again in a minute.'}), 503
        try:
            add_supplier_price(conn, body.get('item_key') or '', body.get('supplier'), body.get('price'),
                               body.get('unit'), body.get('source'), body.get('note'), key)
        except ValueError as exc:
            return jsonify({'error': str(exc)}), 400
        finally:
            conn.close()
        record_usage(get_db_fn, key, FEATURE, 'supplier_price', body.get('supplier') or '')
        return jsonify({'ok': True})

    @app.route('/materials/sync', methods=['POST'])
    @require_login
    def materials_sync_now():
        key = _who()
        if not is_leadership_fn(key):
            return redirect(url_for('materials_page'))
        result = run_sync(get_db_fn, budget_seconds=20, force_jobs=True)
        if result['ok']:
            send_new_alerts(get_db_fn, users, send_email_fn, hub_url)
        record_usage(get_db_fn, key, FEATURE, 'sync_now', '')
        notice = 'synced_more' if result.get('more') else ('synced' if result['ok'] else 'sync_failed')
        return redirect(url_for('materials_page', view=request.form.get('view') or 'alerts', notice=notice))

    # ── Estimates ──

    def _json_conn():
        conn = get_db_fn()
        if not conn:
            return None, (jsonify({'error': 'The Hub database is not answering. Try again in a minute.'}), 503)
        return conn, None

    @app.route('/api/materials/items')
    @require_login
    def materials_item_search():
        if not can_use(users, _who()):
            return _deny()
        conn, err = _json_conn()
        if err:
            return err
        try:
            return jsonify({'items': search_items(conn, request.args.get('q') or '')})
        finally:
            conn.close()

    @app.route('/api/materials/estimates', methods=['POST'])
    @require_login
    def materials_estimate_create():
        key = _who()
        if not can_use(users, key):
            return _deny()
        body = request.get_json(silent=True) or {}
        conn, err = _json_conn()
        if err:
            return err
        try:
            est_id = create_estimate(conn, body.get('name'), body.get('job_id'), key)
        except ValueError as exc:
            return jsonify({'error': str(exc)}), 400
        finally:
            conn.close()
        record_usage(get_db_fn, key, FEATURE, 'estimate_new', str(est_id))
        return jsonify({'ok': True, 'id': est_id})

    @app.route('/api/materials/estimates/<int:est_id>', methods=['POST'])
    @require_login
    def materials_estimate_update(est_id):
        key = _who()
        if not can_use(users, key):
            return _deny()
        body = request.get_json(silent=True) or {}
        conn, err = _json_conn()
        if err:
            return err
        try:
            update_estimate(conn, est_id, body)
        except ValueError as exc:
            return jsonify({'error': str(exc)}), 400
        finally:
            conn.close()
        return jsonify({'ok': True})

    @app.route('/api/materials/estimates/<int:est_id>/lines', methods=['POST'])
    @require_login
    def materials_estimate_add_line(est_id):
        key = _who()
        if not can_use(users, key):
            return _deny()
        body = request.get_json(silent=True) or {}
        conn, err = _json_conn()
        if err:
            return err
        try:
            add_estimate_line(conn, est_id, body.get('item_key'), body.get('description'),
                              body.get('qty'), body.get('price'), body.get('unit') or '')
        except ValueError as exc:
            return jsonify({'error': str(exc)}), 400
        finally:
            conn.close()
        return jsonify({'ok': True})

    @app.route('/api/materials/estimate-lines/<int:line_id>', methods=['POST'])
    @require_login
    def materials_estimate_line(line_id):
        key = _who()
        if not can_use(users, key):
            return _deny()
        body = request.get_json(silent=True) or {}
        conn, err = _json_conn()
        if err:
            return err
        try:
            update_estimate_line(conn, line_id, body)
        except ValueError as exc:
            return jsonify({'error': str(exc)}), 400
        finally:
            conn.close()
        return jsonify({'ok': True})

    @app.route('/materials/negotiate.csv')
    @require_login
    def materials_negotiate_csv():
        if not can_use(users, _who()):
            return redirect(url_for('dashboard'))
        sup = request.args.get('supplier') or ''
        sup = sup if sup in ('Sherwin-Williams', 'Home Depot') else ''
        try:
            pct = int(request.args.get('pct') or 10)
        except ValueError:
            pct = 10
        conn = get_db_fn()
        if not conn:
            return 'The Hub database is not answering.', 503
        try:
            rows, summary = negotiation_list(conn, sup)
        finally:
            conn.close()
        from flask import Response
        name = (sup or 'All suppliers').replace(' ', '-')
        return Response(negotiation_csv(rows, summary, pct, sup), mimetype='text/csv',
                        headers={'Content-Disposition': f'attachment; filename="Discount-ask-{name}.csv"'})

    @app.route('/materials/estimate/<int:est_id>.csv')
    @require_login
    def materials_estimate_csv(est_id):
        if not can_use(users, _who()):
            return redirect(url_for('dashboard'))
        conn = get_db_fn()
        if not conn:
            return 'The Hub database is not answering.', 503
        try:
            est, lines, summary = estimate_detail(conn, est_id)
        finally:
            conn.close()
        if not est:
            return 'Not found', 404
        from flask import Response
        safe = re.sub(r'[^A-Za-z0-9 _-]+', '', est['name']).strip() or f'estimate-{est_id}'
        return Response(estimate_csv(est, lines, summary), mimetype='text/csv',
                        headers={'Content-Disposition': f'attachment; filename="{safe}.csv"'})

    @app.route('/api/cron/materials-sync', methods=['POST'])
    def cron_materials_sync():
        if not internal_api_ok():
            return jsonify({'error': 'Unauthorized'}), 401
        # Short calls on purpose. pps-team-hub runs one gunicorn worker on
        # Render (the dashboard start command, not render.yaml's two), so
        # every other Hub page waits while this request runs. 20s calls
        # with a pause between them keep the Hub usable during a long
        # history load (found 2026-12-04: 85s calls froze /materials).
        result = run_sync(get_db_fn, budget_seconds=20)
        if result['ok'] and not result.get('more'):
            result['emailed'] = send_new_alerts(get_db_fn, users, send_email_fn, hub_url)
        try:
            import system_state
            system_state.record_job_run(get_db_fn, 'materials_sync', result)
        except Exception as exc:
            print(f'materials: record_job_run failed: {type(exc).__name__}')
        return jsonify(result), 200
