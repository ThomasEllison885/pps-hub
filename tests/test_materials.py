"""Materials — supplier receipts read from the receipts@ mailbox, tied to jobs,
with next-day price flags.

Run: python -m pytest tests/test_materials.py -v
The DB test at the end needs TEST_DATABASE_URL (a throwaway Postgres); the
rest run anywhere.

Thomas, 2026-12-04. The fixture text below copies the layout pdftotext gives
for a real Sherwin-Williams Daily Invoices PDF and a real Home Depot
e-receipt, with made-up stores, invoice numbers and amounts.
"""
import email.message
import json
import os
import re
import sys
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import materials as m  # noqa: E402
import receipts_parse as rp  # noqa: E402

SW_TEXT = """\
          1111-2222-3 1210-5 12/03 J-01 00001700000
          BN46_12105100000000
          THE SHERWIN-WILLIAMS CO.
          70 EXAMPLE ST
          DAYTON OH 45402 2257
                                                                                Visit www.sherwin-williams.com              CHARGE
                                                                                Store 700001
                                                                                (937) 555-0100                              INVOICE
          ACCOUNT: 1111-2222-3
                                                                                Fax: (937) 555-0101                         No. 12105100000000
                                                                                JOB 1 PPS - CINCINNATI-DAYTON
                                                                                                                            PO# AP26448 DAYTON
                                                                                                                            TOWERS

          PPS - CINCINNATI-DAYTON                                                                                           DATE: 12/03/2026
          97 DARST RD                                                                                                       TIME: 09:58 AM

SALES NUMBER            SIZE       PRODUCT        DESCRIPTION                                                               QTY        PRICE    VALUE
     154-0939          EACH        383565         +3 JT COMP 4.5G PAIL                                                         3        26.95     80.85
    6514-01143         EACH                       8511 N95 RESP 15PK                                                           1        49.99     49.99
                                                  DISCOUNT (% 15.00)                                                                              -7.50
                                                  MFG NBR:8511H15-DC
    6513-44764         5 GAL       B66T1354       PI SHER-CRYL SG UD                                                         20        74.52    1490.40
                                                  Color: SW6258 TRICORN BLACK
                                                  CCE*Color Cast         OZ 32        64 128
                                                  B1 Black               50  -         -  -
                                                  DISCOUNT ($)                                                                                  -574.60
                                                  Pricing Accommodation
.
                                 Thank You                                                         SUBTOTAL BEFORE TAX                          1039.14
                        receipt required for refund                                                 7.500% SALES TAX:1-364540200                  77.94
                                                                                                   CHARGE                                     $1117.08
          1111-2222-3 1476-2 12/03 J-01 00001700001
          BN46_14762100000001
          THE SHERWIN-WILLIAMS CO.
          2088 N EXAMPLE ST
          HUNTINGTON IN 46750 1353
                                                                                Store 700002
                                                                                (260) 555-0100                             CREDIT
          ACCOUNT: 1111-2222-3
                                                                                                                           No. 14762100000001
APPRVL                                                                                                                     PO# 461828
                                                                                                                           DATE: 11/04/2026
SALES NUMBER            SIZE       PRODUCT       DESCRIPTION                                                                  QTY        PRICE         VALUE
     112-2498          EACH        78908M        M1 MILDEW 5 GL TREAT                                                            2           -16.39     -32.78
                                                  DISCOUNT (% 15.00)                                                                                       4.92
.
        ORIGINAL                                             Thank You                               SUBTOTAL BEFORE TAX                                -27.86
                                                                                                      7.000% SALES TAX:1-154675000                       -1.95
        TRAN: 20501                                                                                  DUE CUSTOMER
        DATE: 11/02/2026                                                                             CHARGE CREDIT                                     $-29.81
        REASON: Charged to Wrong Account
"""

SW_STATEMENT = """\
                     THE SHERWIN-WILLIAMS CO.
                     STATEMENT OF ACCOUNT
          ACCOUNT: 1111-2222-3                     STATEMENT DATE 11/30/2026
"""

HD_TEXT = """\
         Customer Receipt                                                                        Sales Person X72BOK5              Store Phone # (937) 555-9053

         7/17/2026, 11:40 AM EDT                                                  Store # 3857          Location 345 N EXAMPLE PIKE, DAYTON, OH 45449

Customer Information

THOMAS ELLISON                                                 PURE PROPERTY SOLUTIONS                     Order # H3857-367458
(937) 555-0669                                                 97 DARST ROAD                               Receipt # TBD after payment is processed
OFFICE@EXAMPLE.COM                                             BEAVERCREEK, OH 45440                       PO / Job Name 460617
       Carryout

#    Item Description                                                           Model #                   SKU #                Unit Price       Qty       Subtotal

01   The Home Depot 5 Gal Homer Bucket in Orange                                     N/A                131227               $3.98 / each          1        $3.98

02   EX 2X9GAX48 KK BK                                                               57710044           1001266520         $217.76 / each          6     $1,175.88
     DISCOUNT $21.78 OFF EACH
                                                                                                                           $195.98 / each

90 DAY RETURN POLICY. The Home Depot reserves the right to limit / deny returns.

                                                                                                             Subtotal                            $1,310.54
Pro Xtra 2026                                                Pro Xtra Spend      Pro Xtra Savings
                                                                                                             Discounts                           -$130.68
                                                                                                             Sales Tax                           $79.00
                                                                                                             Order Total                         $1,258.86
"""


# ── Parsing ────────────────────────────────────────────────────────────────


def test_sherwin_invoice_lines_prices_and_discounts():
    docs = rp.parse(SW_TEXT)
    assert len(docs) == 2
    inv = docs[0]
    assert inv['supplier'] == rp.SUPPLIER_SW and inv['kind'] == 'invoice'
    assert inv['doc_number'] == '12105100000000'
    assert inv['doc_date'] == '2026-12-03'
    assert inv['po_raw'] == 'AP26448 DAYTON'
    assert inv['po_norm'] == 'AP26448DAYTON'
    assert inv['store_number'] == '700001'
    assert len(inv['lines']) == 3
    pail, mask, paint = inv['lines']
    assert pail['sku'] == '154-0939' and pail['qty'] == 3 and pail['line_total'] == Decimal('80.85')
    # The 15% sundries discount is in what we paid.
    assert mask['line_total'] == Decimal('42.49')
    assert mask['unit_paid'] == Decimal('42.4900')
    # A dollar "pricing accommodation" too: 1490.40 - 574.60 over 20 pails.
    assert paint['sku'] == '6513-44764' and paint['size'] == '5 GAL'
    assert paint['color'] == 'SW6258 TRICORN BLACK'
    assert paint['line_total'] == Decimal('915.80')
    assert paint['unit_paid'] == Decimal('45.7900')
    assert paint['item_key'] == 'SW:6513-44764'
    assert not inv['notes'], inv['notes']


def test_sherwin_credit_memo_stays_negative():
    credit = rp.parse(SW_TEXT)[1]
    assert credit['kind'] == 'credit'
    assert credit['po_norm'] == '461828'
    (line,) = credit['lines']
    assert line['qty'] == -2
    assert line['line_total'] == Decimal('-27.86')
    assert any('Charged to Wrong Account' in n for n in credit['notes'])


def test_sherwin_statement_is_skipped():
    docs = rp.parse(SW_STATEMENT, sender='customerfinancialservices05@sherwin.com')
    assert [d['kind'] for d in docs] == [rp.KIND_STATEMENT]


def test_home_depot_receipt():
    (doc,) = rp.parse(HD_TEXT)
    assert doc['supplier'] == rp.SUPPLIER_HD and doc['kind'] == 'receipt'
    assert doc['doc_number'] == 'H3857-367458'
    assert doc['doc_date'] == '2026-07-17'
    assert doc['store_number'] == '3857'
    assert doc['po_norm'] == '460617'
    bucket, fence = doc['lines']
    assert bucket['item_key'] == 'HD:131227' and bucket['unit_paid'] == Decimal('3.9800')
    # Struck list price on the row; what we paid is the subtotal over qty.
    assert fence['unit_list'] == Decimal('217.76')
    assert fence['unit_paid'] == Decimal('195.9800')
    # Shared special-order SKU: the model tells the parts apart.
    assert fence['item_key'] == 'HD:1001266520:57710044'
    # The $21.78 off each is kept, separate from the $195.98 we paid.
    assert fence['price_type'] == 'sale'
    assert fence['discount'] == Decimal('-130.68')
    assert fence['discount_pct'] == Decimal('10.00')
    assert bucket['price_type'] == 'list'
    assert not doc['notes'], doc['notes']


def test_home_depot_special_buy_is_not_the_shelf_price():
    text = """\
         Customer Receipt
         7/17/2026, 11:40 AM EDT                                                  Store # 3857          Location 345 N EXAMPLE PIKE, DAYTON, OH 45449
Order # H3857-1
PO / Job Name 460617
01   WIDGET                                                                MODEL99              55555                $10.00 / each          1        $10.00
     SPECIAL BUY
     DISCOUNT $2.00 OFF EACH
                                                                                                                           $8.00 / each
                                                                                                             Subtotal                            $10.00
"""
    (doc,) = rp.parse(text)
    (line,) = doc['lines']
    assert line['price_type'] == 'special'
    assert line['unit_list'] == Decimal('10.00')
    assert line['unit_paid'] == Decimal('8.0000')
    assert line['discount'] == Decimal('-2.00')
    assert not doc['notes'], doc['notes']


@pytest.mark.parametrize('raw,norm', [
    ('AP26448 DAYTON', 'AP26448DAYTON'),
    ('PO 503028 Rosewood', '503028ROSEWOOD'),
    ('PO# 470253', '470253'),
    ('tc 7257 u1', 'TC7257U1'),
    ('', ''),
])
def test_normalize_po(raw, norm):
    assert rp.normalize_po(raw) == norm


def test_unknown_text_gives_nothing():
    assert rp.parse('Hello, this is a newsletter.') == []


def test_pdf_attachments_finds_pdf_in_forwarded_email():
    msg = email.message.EmailMessage()
    msg['From'] = 'Thomas <thomas@example.com>'
    msg['Subject'] = 'Fwd: Daily Invoices'
    msg.set_content('see attached')
    msg.add_attachment(b'%PDF-1.4 fake', maintype='application', subtype='octet-stream',
                       filename='INVOICES-E_20261204.pdf')
    msg.add_attachment(b'GIF89a', maintype='image', subtype='gif', filename='logo.gif')
    found = m.pdf_attachments(email.message_from_bytes(msg.as_bytes()))
    assert [n for n, _ in found] == ['INVOICES-E_20261204.pdf']


def test_pdf_attachments_inside_forward_as_attachment():
    """Gmail's "Forward as attachment" wraps each email as message/rfc822.
    That is how past invoices get to receipts@, since a filter only forwards
    new mail."""
    inner = email.message.EmailMessage()
    inner['Subject'] = 'Daily Invoices'
    inner.set_content('x')
    inner.add_attachment(b'%PDF-1.4 a', maintype='application', subtype='pdf', filename='INVOICES-E_1.pdf')
    outer = email.message.EmailMessage()
    outer['Subject'] = 'Fwd: 2 messages'
    outer.set_content('see attached')
    outer.add_attachment(inner)
    outer.add_attachment(inner)
    found = m.pdf_attachments(email.message_from_bytes(outer.as_bytes()))
    assert [n for n, _ in found] == ['INVOICES-E_1.pdf', 'INVOICES-E_1.pdf']


# ── Matching ───────────────────────────────────────────────────────────────


JOBS = [
    {'job_id': 1, 'proposal_number': '470253'},
    {'job_id': 2, 'proposal_number': 'TC7257'},
    {'job_id': 3, 'proposal_number': 'AP26448'},
    {'job_id': 4, 'proposal_number': 'AP2644'},
    {'job_id': 5, 'proposal_number': '460617'},
    {'job_id': 6, 'proposal_number': '460617'},
    {'job_id': 7, 'proposal_number': 'wtn#87095987'},
]


@pytest.mark.parametrize('po,expected', [
    ('470253', (1, 'po')),
    ('TC7257U1', (2, 'po_prefix')),
    ('AP26448DAYTON', (3, 'po_prefix')),      # the longer proposal number wins
    ('460617', (None, 'ambiguous')),          # two jobs share it: never guess
    ('4702119', (None, '')),                  # a typo is not "close enough"
    ('WTN87095987', (7, 'po')),
    ('', (None, '')),
])
def test_match_po(po, expected):
    assert m.match_po(po, m.build_job_index(JOBS), {}) == expected


def test_assigned_po_wins_and_zero_means_not_a_job():
    index = m.build_job_index(JOBS)
    assert m.match_po('4702119', index, {'4702119': 1}) == (1, 'assigned')
    assert m.match_po('MENDOZA', index, {'MENDOZA': 0}) == (0, 'assigned')


def test_no_name_matching():
    """A PO that is a property name never matches a job by its name."""
    jobs = [{'job_id': 9, 'proposal_number': '', 'name': 'Cross Creek -- Fence Repair'}]
    assert m.match_po('CROSSCREEK', m.build_job_index(jobs), {}) == (None, '')


# ── Flags ──────────────────────────────────────────────────────────────────


def test_price_jump_the_pilot_fence_ties():
    # $28.09 in April, $33.68 in September, one bag.
    j = m.price_jump(Decimal('28.09'), Decimal('33.68'), 1)
    assert j and j['extra'] == 5.59 and round(j['pct'], 3) == 0.199


@pytest.mark.parametrize('prev,price,qty,flag', [
    ('0.51', '0.52', 100, False),     # 2% on bolts: noise
    ('2.87', '3.21', 24, True),       # 12%, $8.16 on the line
    ('10.00', '10.90', 1, False),     # 9%: under the bar
    ('10.00', '12.00', 1, False),     # 20% but only $2 on the line
    ('100.00', '104.00', 10, True),   # 4% but $40 on the line
    ('30.00', '29.00', 5, False),     # went down
    (None, '29.00', 5, False),        # first time we bought it
])
def test_price_jump_thresholds(prev, price, qty, flag):
    prev = Decimal(prev) if prev else None
    assert bool(m.price_jump(prev, Decimal(price), qty)) is flag


def test_cheaper_elsewhere():
    others = [{'unit_paid': Decimal('18.00'), 'supplier': 'Home Depot', 'store': '#2009 Fort Wayne IN',
               'doc_date': date(2026, 4, 3)},
              {'unit_paid': Decimal('21.00'), 'supplier': 'Home Depot', 'store': '#3857 Dayton OH',
               'doc_date': date(2026, 4, 9)}]
    c = m.cheaper_elsewhere(Decimal('22.00'), 10, others)
    assert c['other_price'] == 18.0 and c['other_store'] == '#2009 Fort Wayne IN'
    assert m.cheaper_elsewhere(Decimal('19.00'), 10, others) is None   # only 5% more


def test_plan_price_skips_a_one_time_special_and_keeps_a_repeated_discount():
    special = {'supplier': 'Home Depot', 'store': '#3857 Dayton OH', 'doc_date': date(2026, 12, 1),
               'price_type': 'special', 'unit_list': Decimal('10.00'), 'unit_paid': Decimal('8.00'),
               'discount_pct': Decimal('20.00')}
    price, basis = m.plan_unit(special, [special])
    assert price == Decimal('10.00') and basis == 'special'
    assert 'special' in m.plan_note(basis, price, special['unit_paid'], special['unit_list'],
                                    special['discount_pct'], 1).lower()

    once = {'supplier': 'Home Depot', 'store': '#3857 Dayton OH', 'doc_date': date(2026, 12, 1),
            'price_type': 'sale', 'unit_list': Decimal('217.76'), 'unit_paid': Decimal('195.98'),
            'discount_pct': Decimal('10.00')}
    price, basis = m.plan_unit(once, [once])
    assert price == Decimal('217.76') and basis == 'sale'

    older = dict(once, doc_date=date(2026, 11, 1))
    price, basis = m.plan_unit(once, [once, older])
    assert price == Decimal('195.98') and basis == 'standing'
    note = m.plan_note(basis, price, once['unit_paid'], once['unit_list'], once['discount_pct'], 2)
    assert '2 buys' in note and '$195.98' in note

    # A repeated job special is still not the price to plan on.
    again = dict(special, doc_date=date(2026, 11, 1))
    price, basis = m.plan_unit(special, [special, again])
    assert price == Decimal('10.00') and basis == 'special'


def test_suggested_and_new_supplier():
    today = date(2026, 12, 4)
    history = [
        {'supplier': 'Home Depot', 'store': '#2305 Louisville KY', 'doc_date': date(2026, 4, 9), 'unit_paid': Decimal('28.09')},
        {'supplier': 'Home Depot', 'store': '#2301 Louisville KY', 'doc_date': date(2026, 9, 23), 'unit_paid': Decimal('33.68')},
        {'supplier': 'Home Depot', 'store': '#2305 Louisville KY', 'doc_date': date(2025, 1, 1), 'unit_paid': Decimal('20.00')},
    ]
    quotes = [{'supplier': 'Merchants Metals', 'price': Decimal('26.50'), 'source': 'quote'},
              {'supplier': 'Home Depot', 'price': Decimal('25.00'), 'source': 'published'}]
    current, new = m.suggest_suppliers(history, quotes, today=today)
    # Lowest latest price per store in the last year; the 2025 one is too old.
    assert current['store'] == '#2305 Louisville KY' and current['price'] == Decimal('28.09')
    # A price from a supplier we already buy from is not a "new" supplier.
    assert new['supplier'] == 'Merchants Metals'


def test_alert_recipients_pm_by_display_name():
    users = {'thomas_ellison': {'display': 'Thomas Ellison', 'email': 't@x.com', 'role': 'admin'},
             'stephanie_whetstone': {'display': 'Stephanie Whetstone', 'email': 's@x.com', 'role': 'office_manager'},
             'james_boling': {'display': 'James Boling', 'email': 'j@x.com', 'role': 'pm'},
             'demo': {'display': 'Demo', 'email': 'd@x.com', 'role': 'guest'}}
    os.environ.pop('MATERIALS_ALERT_EMAILS', None)
    got = m.alert_recipients(users, [{'pm': 'James Boling, Somebody Else'}, {'pm': ''}])
    assert got == ['t@x.com', 's@x.com', 'j@x.com']


def test_alert_email_text():
    alerts = [{'kind': m.KIND_PRICE_JUMP, 'label': 'Price went up', 'description': 'PRETIED TIE 100BAG',
               'item_key': 'HD:1', 'unit_paid': Decimal('33.68'), 'detail': {'prev_price': 28.09, 'pct': 0.199, 'extra': 5.59},
               'supplier': 'Home Depot', 'store': '#2301 Louisville KY', 'doc_date': date(2026, 9, 23),
               'job_name': "Colt's Crossing -- Dog Park Refresh", 'po_raw': '460617'}]
    subject, text, html = m.build_alert_email(alerts, 2, 'https://hub.example.com')
    assert subject == "Material prices: 1 flag from yesterday's receipts"
    assert '$33.68 vs $28.09 last time (+20%' in text
    assert '2 purchases still need a job.' in text
    assert 'https://hub.example.com/materials' in html
    assert "Colt&#x27;s Crossing" in html


def test_nothing_writes_to_monday():
    src = open(os.path.join(ROOT, 'materials.py')).read()
    assert not re.search(r'mutation\s*[({]', src)
    assert not re.search(r'change_(multiple_|simple_)?column_values?\s*\(', src)


def test_everyone_but_guests():
    users = {'a': {'role': 'pm'}, 'g': {'role': 'guest'}}
    assert m.can_use(users, 'a') and not m.can_use(users, 'g') and not m.can_use(users, 'nobody')


def test_imap_date():
    assert m.imap_date(date(2026, 3, 5)) == '05-Mar-2026'


def test_store_label():
    assert m.store_label({'store_number': '3857', 'store_location': '345 N SPRINGBORO PIKE, DAYTON, OH 45449'}) == '#3857 Dayton OH'


# ── One sync, against a real Postgres ──────────────────────────────────────

DB_URL = os.environ.get('TEST_DATABASE_URL')


class FakeBox:
    def __init__(self, messages):
        self.messages = messages

    def search(self, *_):
        return 'OK', [b' '.join(str(i + 1).encode() for i in range(len(self.messages)))]

    header_fetches = 0

    def fetch(self, num, what):
        if isinstance(num, bytes):
            num = num.decode()
        if 'HEADER.FIELDS' in what:
            # Like Gmail: one tuple per message, then b')'.
            self.header_fetches += 1
            out = []
            for n in str(num).split(','):
                mid = re.search(rb'Message-ID: (<[^>]+>)', self.messages[int(n) - 1]).group(1)
                out += [(n.encode() + b' (BODY[HEADER.FIELDS (MESSAGE-ID)] {60}',
                         b'Message-ID: ' + mid + b'\r\n\r\n'), b')']
            return 'OK', out
        raw = self.messages[int(num) - 1]
        return 'OK', [(b'b', raw)]

    def close(self):
        pass

    def logout(self):
        pass


def _mail(mid, pdf_name):
    msg = email.message.EmailMessage()
    msg['From'] = 'customerfinancialservices03@sherwin.com'
    msg['Subject'] = 'Daily Invoices'
    msg['Message-ID'] = mid
    msg['Date'] = 'Thu, 03 Dec 2026 12:27:05 +0000'
    msg.set_content('Attached is a PDF containing your Sherwin-Williams Invoices.')
    msg.add_attachment(b'%PDF-1.4 ' + pdf_name.encode(), maintype='application', subtype='pdf',
                       filename=pdf_name)
    return msg.as_bytes()


@pytest.mark.skipif(not DB_URL, reason='needs TEST_DATABASE_URL')
def test_sync_end_to_end(monkeypatch):
    import psycopg2

    def get_db():
        return psycopg2.connect(DB_URL)

    conn = get_db()
    cur = conn.cursor()
    for t in ('materials_alerts', 'materials_lines', 'materials_docs', 'materials_messages',
              'materials_jobs', 'materials_po_map', 'materials_supplier_prices', 'materials_sync_status'):
        cur.execute(f'DROP TABLE IF EXISTS {t} CASCADE')
    m.init_tables(cur)
    conn.commit()
    conn.close()

    earlier = SW_TEXT.replace('DATE: 12/03/2026', 'DATE: 09/01/2026').replace(
        'No. 12105100000000', 'No. 12105100009999').replace('49.99     49.99', '40.00     40.00').replace(
        '-7.50', '-6.00')
    texts = {'a.pdf': SW_TEXT, 'b.pdf': earlier}
    monkeypatch.setattr(rp, 'pdf_text', lambda data: texts[data.decode().split(' ', 1)[1]])
    box = FakeBox([_mail('<one@x>', 'a.pdf'), _mail('<two@x>', 'b.pdf'), _mail('<one@x>', 'a.pdf')])
    jobs = [{'job_id': 101, 'board_id': '1', 'name': 'Dayton Towers', 'proposal_number': 'AP26448',
             'pm': 'James Boling', 'job_size': '10000'},
            {'job_id': 102, 'board_id': '1', 'name': 'Willows', 'proposal_number': '461828'}]
    now = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
    r = m.run_sync(get_db, fetch_jobs_fn=lambda: jobs, open_mailbox_fn=lambda: box, now=now)
    assert r['ok'], r
    assert r['messages'] == 2 and r['docs'] == 3   # a repeated message or invoice is kept once
    # Running again changes nothing.
    r2 = m.run_sync(get_db, fetch_jobs_fn=lambda: jobs, open_mailbox_fn=lambda: box, now=now)
    assert r2['docs'] == 0 and r2['alerts'] == 0

    conn = get_db()
    try:
        assert m.counts(conn)['unmatched'] == 0
        job, docs, lines = m.job_detail(conn, 101)
        assert len(docs) == 2
        # The N95 masks' list price went from 40.00 to 49.99 (both bought at
        # 15% off): flagged, in date order even though the September invoice
        # was read second. Compared by list price, so a sale is not a jump.
        alerts = m.list_alerts(conn)
        assert [(a['kind'], a['description']) for a in alerts] == [('price_jump', '8511 N95 RESP 15PK')]
        assert alerts[0]['detail']['prev_price'] == 40.0
        # Credits net out on the Willows job.
        _, wdocs, _ = m.job_detail(conn, 102)
        assert sum(d['lines_total'] for d in wdocs) == Decimal('-27.86')
        sent = []
        n = m.send_new_alerts(get_db, {'thomas_ellison': {'email': 't@x.com', 'display': 'Thomas Ellison'},
                                       'james_boling': {'email': 'j@x.com', 'display': 'James Boling', 'role': 'pm'}},
                              lambda *a: sent.append(a) or True, 'https://hub', today=date(2026, 12, 4))
        assert n == 1 and sent[0][3] == ['t@x.com', 'j@x.com']
        assert m.send_new_alerts(get_db, {}, lambda *a: True, 'https://hub', today=date(2026, 12, 4)) == 0
    finally:
        conn.close()


def test_group_alerts_by_job_item_and_min():
    from datetime import date
    def a(i, job, item, extra, d):
        return {'id': i, 'job_id': job, 'job_name': f'Job {job}' if job else None, 'pm': 'James',
                'po_raw': 'X1', 'item_key': item, 'description': item, 'sku': '', 'supplier': 'SW',
                'store': '#1', 'doc_date': d, 'detail': {'extra': extra}}
    rows = [a(1, 7, 'rags', 1.3, date(2026, 12, 1)), a(2, 7, 'film', 4.2, date(2026, 12, 1)),
            a(3, 9, 'rags', 30.0, date(2026, 11, 23)), a(4, None, 'rags', 2.0, date(2026, 11, 20))]
    groups, kept = m.group_alerts([dict(r) for r in rows], 'job')
    assert [g['title'] for g in groups] == ['Job 9', 'Job 7', 'No job (PO X1)']
    assert groups[1]['extra'] == pytest.approx(5.5) and len(groups[1]['flags']) == 2
    groups, kept = m.group_alerts([dict(r) for r in rows], 'item', min_extra=2)
    assert {g['title']: len(g['flags']) for g in groups} == {'rags': 2, 'film': 1}
    assert len(kept) == 3
    groups, _ = m.group_alerts([dict(r) for r in rows], 'date')
    assert [len(g['flags']) for g in groups] == [2, 1, 1]


SW_PRICING_TEXT = """\
          THE SHERWIN-WILLIAMS CO.
          70 WALNUT ST
          DAYTON OH 45402 2257
                                                                                Store 701217
          ACCOUNT: 5266-2429-1
                                                                                Fax: (937) 223-4111                         No. 12105107201226
                                                                                JOB 7 VPW ELEVATOR
                                                                                                                            PO# AP26448
          PPS - CINCINNATI-DAYTON                                                                                           DATE: 12/03/2026
SALES NUMBER            SIZE       PRODUCT        DESCRIPTION                                                               QTY        PRICE    VALUE
     154-0939          EACH        383565         +3 JT COMP 4.5G PAIL                                                         3        26.95     80.85
    6514-01143         EACH                       8511 N95 RESP 15PK                                                           1        49.99     49.99
                                                  DISCOUNT (% 15.00)                                                                              -7.50
     413-1637          EACH        PRPD-100       SANDING PAD 100 GRIT                                                       18          1.59     28.62
                                                  DISCOUNT ($)                                                                                   -26.82
                                                  Pricing Accommodation
.
                                                                                                   SUBTOTAL BEFORE TAX                           125.14
                                                                                                   CHARGE                                       $125.14
"""


def test_sw_price_book_and_price_types():
    import receipts_parse as rp
    (doc,) = rp.parse_sherwin(SW_PRICING_TEXT)
    assert doc['price_book'] == 'SW 5266-2429-1 job 7'
    assert doc['sw_job'] == '7 VPW ELEVATOR'
    types = [(l['description'], l['price_type']) for l in doc['lines']]
    assert types == [('+3 JT COMP 4.5G PAIL', 'list'), ('8511 N95 RESP 15PK', 'sale'),
                     ('SANDING PAD 100 GRIT', 'special')]
    assert float(doc['lines'][1]['discount_pct']) == 15.0


def test_compare_and_book_prices():
    from decimal import Decimal as D
    sale = {'price_type': 'sale', 'unit_list': D('49.99'), 'unit_paid': D('42.49')}
    special = {'price_type': 'special', 'unit_list': D('1.59'), 'unit_paid': D('0.10')}
    plain = {'price_type': 'list', 'unit_list': D('26.95'), 'unit_paid': D('26.95')}
    # Someone else's sale is not held against us; their special price is.
    assert m.compare_price(sale) == D('49.99')
    assert m.compare_price(special) == D('0.10')
    # Inside a price book a sale ending is not a price jump.
    assert m.book_price(sale) == D('49.99') and m.book_price(plain) == D('26.95')
    assert m.price_jump(m.book_price(sale), m.book_price(plain), 1) is None


def test_group_alerts_sorts_by_potential_and_hides_other_special():
    from datetime import date
    def a(i, job, item, extra, pot, d, special=False, kind='cheaper_elsewhere'):
        return {'id': i, 'kind': kind, 'job_id': job, 'job_name': f'Job {job}', 'pm': '', 'po_raw': '',
                'item_key': item, 'description': item, 'sku': '', 'supplier': 'SW', 'store': '#1',
                'doc_date': d, 'potential': pot, 'detail': {'extra': extra, 'other_special': special}}
    rows = [a(1, 1, 'tape', 2, 10, date(2026, 12, 3)), a(2, 2, 'paint', 30, 900, date(2026, 11, 1)),
            a(3, 2, 'paint', 20, 900, date(2026, 11, 5)), a(4, 3, 'rags', 9, 400, date(2026, 12, 2), True)]
    groups, kept = m.group_alerts([dict(r) for r in rows], 'job')
    assert [g['title'] for g in groups] == ['Job 2', 'Job 3', 'Job 1']
    assert groups[0]['potential'] == 900          # one item flagged twice counts once
    groups, _ = m.group_alerts([dict(r) for r in rows], 'job', sort='newest')
    assert [g['title'] for g in groups] == ['Job 1', 'Job 3', 'Job 2']
    groups, kept = m.group_alerts([dict(r) for r in rows], 'job', skip_special=True)
    assert 'Job 3' not in [g['title'] for g in groups] and len(kept) == 3


@pytest.mark.skipif(not DB_URL, reason='needs TEST_DATABASE_URL')
def test_flags_respect_sales_and_special_pricing():
    import psycopg2
    from decimal import Decimal as D
    conn = psycopg2.connect(DB_URL)
    cur = conn.cursor()
    for t in ('materials_alerts', 'materials_lines', 'materials_docs', 'materials_messages',
              'materials_jobs', 'materials_po_map', 'materials_supplier_prices', 'materials_sync_status'):
        cur.execute(f'DROP TABLE IF EXISTS {t} CASCADE')
    m.init_tables(cur)
    conn.commit()
    n = [0]

    def doc(day, store, book, lines):
        n[0] += 1
        m.save_document(conn, {
            'supplier': 'Sherwin-Williams', 'kind': 'invoice', 'doc_number': f'9{n[0]:011d}',
            'doc_date': date(2026, 11, day), 'store_number': store, 'price_book': book,
            'sw_job': book[-1], 'lines': [dict(sku=k, item_key='SW:' + k, description=k, qty=D(q),
                                               unit_list=D(lst), unit_paid=D(paid), price_type=t)
                                          for k, q, lst, paid, t in lines]}, f'<{n[0]}@x>', 'a.pdf', str(n[0]))

    A, B = 'SW 1 job 1', 'SW 1 job 2'
    # Pads: special price 0.10 on job 1, then full list 1.59 on job 1 -> special not applied.
    doc(2, '701', A, [('PAD', 18, '1.59', '0.10', 'special')])
    doc(9, '701', A, [('PAD', 18, '1.59', '1.59', 'list')])
    # Masks: 30% sale, then regular list -> no flag (sale ended).
    doc(3, '701', A, [('N95', 2, '49.99', '34.99', 'sale')])
    doc(10, '701', A, [('N95', 2, '49.99', '49.99', 'list')])
    # Primer: another store on a sale; we paid list -> not cheaper "elsewhere".
    doc(4, '702', A, [('PRIMER', 5, '30.00', '21.00', 'sale')])
    doc(11, '701', A, [('PRIMER', 5, '30.00', '30.00', 'list')])
    # Caulk: job 2's special price is lower -> flagged, marked as another job's special.
    doc(5, '702', B, [('CAULK', 10, '8.00', '5.00', 'special')])
    doc(12, '701', A, [('CAULK', 10, '8.00', '8.00', 'list')])
    conn.commit()
    m.check_alerts(conn)
    conn.commit()
    got = {a['item_key']: a for a in m.list_alerts(conn)}
    assert set(got) == {'SW:PAD', 'SW:CAULK'}
    assert got['SW:PAD']['kind'] == 'special_missing' and got['SW:PAD']['detail']['prev_price'] == 0.1
    assert got['SW:CAULK']['kind'] == 'cheaper_elsewhere' and got['SW:CAULK']['detail']['other_special']
    # Potential: 1.49 a pad x 36 pads bought this year.
    assert round(got['SW:PAD']['potential'], 2) == round(1.49 * 36, 2)
    conn.close()


def test_message_ids_one_round_trip():
    box = FakeBox([_mail(f'<m{i}@x>', 'a.pdf') for i in range(7)])
    nums = [str(i + 1).encode() for i in range(7)]
    got = m.message_ids(box, nums)
    assert got[b'3'] == '<m2@x>' and len(got) == 7 and box.header_fetches == 1
    box2 = FakeBox([_mail(f'<m{i}@x>', 'a.pdf') for i in range(7)])
    m.message_ids(box2, nums, chunk=3)
    assert box2.header_fetches == 3


@pytest.mark.skipif(not DB_URL, reason='needs TEST_DATABASE_URL')
def test_estimate_builder_prices_lines():
    import psycopg2
    from decimal import Decimal as D
    conn = psycopg2.connect(DB_URL)
    cur = conn.cursor()
    for t in ('materials_estimate_lines', 'materials_estimates', 'materials_alerts', 'materials_lines',
              'materials_docs', 'materials_messages', 'materials_jobs', 'materials_po_map',
              'materials_supplier_prices', 'materials_sync_status'):
        cur.execute(f'DROP TABLE IF EXISTS {t} CASCADE')
    m.init_tables(cur)
    conn.commit()
    today = date.today()
    for i, (store, lst, paid, kind) in enumerate([('701', '30.00', '30.00', 'list'),
                                                  ('702', '28.00', '19.60', 'sale'),
                                                  ('703', '27.50', '27.50', 'list')]):
        m.save_document(conn, {'supplier': 'Sherwin-Williams', 'kind': 'invoice', 'doc_number': f'1{i:011d}',
                               'doc_date': today - timedelta(days=10 + i), 'store_number': store,
                               'lines': [dict(sku='P1', item_key='SW:P1', description='SUPERPAINT SAT', size='1 GAL',
                                              qty=D(5), unit_list=D(lst), unit_paid=D(paid), price_type=kind)]},
                        f'<{i}@x>', 'a.pdf', str(i))
    conn.commit()
    # A sale at store 702 counts at its list price (28.00); 703 at 27.50 is best.
    bp = m.best_price(conn, 'SW:P1')
    assert bp['price'] == D('27.5000') and bp['store'].startswith('#703')
    assert m.search_items(conn, 'superpaint')[0]['price'] == 27.5

    est = m.create_estimate(conn, 'Willows Bldg 4', None, 'thomas_ellison')
    m.add_estimate_line(conn, est, 'SW:P1', '', '12', '')
    m.add_estimate_line(conn, est, '', 'Dumpster', '1', '450')
    m.add_estimate_line(conn, est, '', 'Mystery item', '2', '')
    e, lines, summary = m.estimate_detail(conn, est)
    assert e['name'] == 'Willows Bldg 4'
    assert [ln['description'] for ln in lines] == ['SUPERPAINT SAT', 'Dumpster', 'Mystery item']
    assert lines[0]['amount'] == D('330.00') and lines[0]['unit'] == '1 GAL'
    assert summary['total'] == D('780.00') and summary['unpriced'] == 1
    assert summary['by_place'][0]['place'] == 'Price typed in'
    # A typed price beats the best price; clearing it goes back.
    m.update_estimate_line(conn, lines[0]['id'], {'price': '25'})
    _, lines, summary = m.estimate_detail(conn, est)
    assert lines[0]['amount'] == D('300.00')
    m.update_estimate_line(conn, lines[0]['id'], {'price': ''})
    m.update_estimate_line(conn, lines[2]['id'], {'delete': True})
    _, lines, summary = m.estimate_detail(conn, est)
    assert summary['total'] == D('780.00') and len(lines) == 2 and summary['unpriced'] == 0
    csv_text = m.estimate_csv(*m.estimate_detail(conn, est))
    assert 'SUPERPAINT SAT' in csv_text and '780.00' in csv_text
    with pytest.raises(ValueError):
        m.add_estimate_line(conn, est, '', '', '1', '')
    with pytest.raises(ValueError):
        m.add_estimate_line(conn, est, '', 'Tape', '-1', '')
    assert [x['name'] for x in m.list_estimates(conn)] == ['Willows Bldg 4']
    m.update_estimate(conn, est, {'archived': True})
    assert m.list_estimates(conn) == []
    conn.close()


@pytest.mark.skipif(not DB_URL, reason='needs TEST_DATABASE_URL')
def test_negotiation_list_ranks_spend_and_waste():
    import psycopg2
    from decimal import Decimal as D
    conn = psycopg2.connect(DB_URL)
    cur = conn.cursor()
    for t in ('materials_estimate_lines', 'materials_estimates', 'materials_alerts', 'materials_lines',
              'materials_docs', 'materials_messages', 'materials_jobs', 'materials_po_map',
              'materials_supplier_prices', 'materials_sync_status'):
        cur.execute(f'DROP TABLE IF EXISTS {t} CASCADE')
    m.init_tables(cur)
    conn.commit()
    today = date.today()
    buys = [('Sherwin-Williams', 'PAINT', 10, '30.00', 0), ('Sherwin-Williams', 'PAINT', 10, '27.00', 40),
            ('Sherwin-Williams', 'TAPE', 20, '4.00', 10), ('Home Depot', 'POST', 5, '20.00', 5)]
    for i, (sup, sku, q, price, ago) in enumerate(buys):
        m.save_document(conn, {'supplier': sup, 'kind': 'invoice', 'doc_number': f'2{i:011d}',
                               'doc_date': today - timedelta(days=ago), 'store_number': str(700 + i),
                               'lines': [dict(sku=sku, item_key=sku, description=sku, qty=D(q), unit_list=D(price),
                                              unit_paid=D(price), line_total=D(price) * q, price_type='list')]},
                        f'<n{i}@x>', 'a.pdf', f'n{i}')
    conn.commit()
    rows, s = m.negotiation_list(conn, 'Sherwin-Williams')
    assert [r['item_key'] for r in rows] == ['PAINT', 'TAPE']
    assert rows[0]['spend'] == D('570.00') and rows[0]['over_best'] == D('30.00')
    assert s['spend'] == D('650.00') and s['items_80'] == 1
    assert s['factor'] > 1   # 41 days of receipts, scaled to a year
    assert 'Save a year at 10% off' in m.negotiation_csv(rows, s, 10, 'Sherwin-Williams')
    rows, _ = m.negotiation_list(conn, '')
    assert len(rows) == 3
    conn.close()
