"""Contractors directory — trades, the spreadsheet, phones, Monday.

Run: python -m pytest tests/test_contractors.py -v
DB + route tests need TEST_DATABASE_URL (a throwaway Postgres), like
tests/test_crm_contact_sync_db.py; the rest run anywhere.

Thomas, 2026-12-03: Nick and Harrison keep a Columbus contractor spreadsheet
and want to search it by trade; Thomas wants a button that puts a contact on
your iPhone, and a way to add a contact from your phone into the Hub. The
fixture sheet below copies the real sheet's headers and its odd values
("unqualified", "N/A", "Carpentry/ Painting/ Wallpaper") with made-up people.
"""
import io
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import contractors as c  # noqa: E402

HEADERS = ['Contractor Name', 'Company name', 'Phone Number', 'email address', 'Trade(s)',
           'Based in', 'willing to travel?', 'contacted?', 'insurance and liability?',
           'do we want to work with them?', 'in the system?', 'Good for handyman jobs?',
           'Minimum pay?']
SHEET_ROWS = [
    ['Pat Example', 'Example Windows & wall decor', '614-555-0101', 'N/A', 'Windows/ Wallpaper',
     'Columbus', 'unqualified', 'No', 'unqualified', 'unqualified', 'unqualified', 'unqualified', 'unqualified'],
    ['Sam Sample', 'Sample Carpentry & Painting LLC', '(614) 555-0102', 'sam@example.com',
     'Carpentry/ Painting/ Wallpaper', 'Columbus', 'unsure', 'No', 'unqualified', 'unqualified',
     'unqualified', 'unqualified', 'unqualified'],
    ['Gail Test', "Gail's Painting LLC", '614-555-0103', 'N/A',
     'Wallpaper/ Faux finish/ Limewash/ Interior painting', 'Columbus', 'unsure', 'Yes', 'yes', 'yes',
     'pending', 'unlikely', 'unsure'],
]


def sheet_bytes(rows=SHEET_ROWS, second_tab=True):
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Unused subs'
    ws.append(HEADERS)
    for r in rows:
        ws.append(r)
    if second_tab:
        wb.create_sheet('Used subs')['A1'] = 'Contractor Name'
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ── trades and choices ──────────────────────────────────────────────────────

def test_the_sheets_trade_strings_split_into_searchable_trades():
    assert c.normalize_trades('Carpentry/ Painting/ Wallpaper') == ['Carpentry', 'Painting', 'Wallpaper']
    assert c.normalize_trades('Wallpaper/ Faux finish/ Limewash/ Interior painting') == [
        'Wallpaper', 'Faux Finish', 'Limewash', 'Painting']
    assert c.normalize_trades('Windows/ Wallpaper') == ['Windows', 'Wallpaper']


def test_mondays_paint_split_reads_as_one_painting_trade():
    assert c.normalize_trades(['Interior Paint', ' Exterior Paint']) == ['Painting']
    assert c.normalize_trades('Heating and Cooling') == ['HVAC']
    assert c.normalize_trades('HVAC') == ['HVAC']


def test_an_unknown_trade_is_kept_not_dropped():
    assert c.normalize_trades('pressure washing') == ['Pressure Washing']
    assert c.normalize_trades('') == []
    assert c.normalize_trades('N/A') == []


def test_unqualified_means_nobody_knows_yet():
    assert c.normalize_choice('insured', 'unqualified') == ''
    assert c.normalize_choice('insured', 'yes') == 'yes'
    assert c.normalize_choice('in_system', 'pending') == 'pending'
    assert c.normalize_choice('handyman', 'Unlikely') == 'unlikely'
    assert c.normalize_choice('contacted', 'No') == 'no'
    # a word the page has no option for does not get stored
    assert c.normalize_choice('contacted', 'pending') == ''


def test_phone_digits_ignore_formatting_and_a_leading_one():
    assert c.phone_digits('+1 (614) 555-0101') == '6145550101'
    assert c.format_phone('6145550101') == '614-555-0101'


def test_na_email_is_blank():
    rec = c.clean_record({'company': 'X', 'email': 'N/A'})
    assert rec['email'] == ''


# ── spreadsheet in ──────────────────────────────────────────────────────────

def test_the_sheet_imports_every_person_and_skips_the_empty_tab_quietly():
    rows, warnings = c.parse_sheet(sheet_bytes())
    assert [r['company'] for r in rows] == [
        'Example Windows & wall decor', 'Sample Carpentry & Painting LLC', "Gail's Painting LLC"]
    gail = rows[2]
    assert gail['insured'] == 'yes' and gail['in_system'] == 'pending' and gail['handyman'] == 'unlikely'
    assert gail['travel'] == 'unsure' and gail['contacted'] == 'yes'
    assert rows[0]['email'] == '' and rows[0]['insured'] == ''
    assert rows[1]['phone'] == '614-555-0102'
    assert warnings == []  # "Used subs" has a header and no rows


def test_a_tab_without_a_name_column_is_reported_not_guessed():
    import openpyxl
    wb = openpyxl.Workbook()
    wb.active.append(['Job', 'Amount'])
    wb.active.append(['Roof', 100])
    buf = io.BytesIO()
    wb.save(buf)
    rows, warnings = c.parse_sheet(buf.getvalue())
    assert rows == [] and 'no Name or Company column' in warnings[0]


def test_csv_works_and_old_xls_says_what_to_do():
    rows, _ = c.parse_sheet(b'Company,Phone,Trades\nAcme Drywall,6145550199,Drywall\n')
    assert rows[0]['trades'] == ['Drywall']
    with pytest.raises(ValueError, match='Save As .xlsx'):
        c.parse_sheet(b'\xd0\xcf\x11\xe0' + b'\x00' * 100)


def _rewrite_xlsx(raw, transform):
    import zipfile
    src = zipfile.ZipFile(io.BytesIO(raw))
    out = io.BytesIO()
    with zipfile.ZipFile(out, 'w') as dst:
        for name in src.namelist():
            blob = src.read(name)
            if name == 'xl/worksheets/sheet1.xml':
                blob = transform(blob)
            dst.writestr(name, blob)
    return out.getvalue()


def test_a_sheet_that_claims_too_many_rows_or_columns_is_refused():
    """openpyxl invents a row for every gap up to the stated dimension."""
    import re
    base = sheet_bytes(second_tab=False)

    def claim(ref):
        def transform(blob):
            text, n = re.subn(r'ref="[^"]+"', f'ref="{ref}"', blob.decode(), count=1)
            assert n == 1
            return text.encode()
        return _rewrite_xlsx(base, transform)

    with pytest.raises(ValueError, match='too big'):
        c.parse_sheet(claim('A1:E10000'))
    with pytest.raises(ValueError, match='too big'):
        c.parse_sheet(claim('A1:ZZ5'))


def test_a_cell_past_the_row_cap_is_not_imported_when_the_sheet_states_no_size():
    import re
    def transform(blob):
        text = re.sub(r'<dimension[^>]*/>', '', blob.decode(), count=1)
        far = '<row r="5000"><c r="B5000" t="inlineStr"><is><t>Evil Corp</t></is></c></row>'
        text = text.replace('</sheetData>', far + '</sheetData>', 1)
        return text.encode()
    rows, _ = c.parse_sheet(_rewrite_xlsx(sheet_bytes(second_tab=False), transform))
    companies = [r['company'] for r in rows]
    assert "Gail's Painting LLC" in companies
    assert 'Evil Corp' not in companies


# ── vCard out ───────────────────────────────────────────────────────────────

def test_save_to_iphone_card_has_name_company_phone_and_trades():
    card = c.build_vcard({'contact_name': 'Sam Sample', 'company': 'Sample Carpentry, Painting; LLC',
                          'phone': '614-555-0102', 'email': 'sam@example.com',
                          'trades': ['Carpentry', 'Painting'], 'based_in': 'Columbus'})
    assert card.startswith('BEGIN:VCARD\r\nVERSION:3.0\r\n')
    assert 'N:Sample;Sam;;;' in card and 'FN:Sam Sample' in card
    assert 'ORG:Sample Carpentry\\, Painting\\; LLC' in card
    assert 'TEL;TYPE=CELL,VOICE:614-555-0102' in card
    assert 'EMAIL;TYPE=INTERNET,WORK:sam@example.com' in card
    assert 'Trades: Carpentry\\, Painting' in card
    assert card.endswith('END:VCARD\r\n')


def test_a_company_with_no_person_shows_as_the_company_on_iphone():
    card = c.build_vcard({'company': 'Acme Drywall', 'phone': '6145550199'})
    assert 'FN:Acme Drywall' in card and 'X-ABShowAs:COMPANY' in card


def test_long_lines_are_folded_and_unfold_back():
    card = c.build_vcard({'company': 'X', 'notes': '', 'trades': ['Painting'] * 1,
                          'based_in': 'A very long city name ' * 6})
    assert all(len(l.encode()) <= 75 for l in card.split('\r\n'))
    assert c.parse_vcards(card)[0]['company'] == 'X'


def test_vcard_filename_is_safe():
    assert c.vcard_filename({'company': 'Gail\'s "Painting" / LLC'}) == 'Gails Painting  LLC.vcf'


def test_a_carriage_return_cannot_add_a_phone_to_the_card():
    card = c.build_vcard({
        'company': 'Acme\rTEL;TYPE=CELL:5551234567',
        'phone': '614-555-0101',
        'trades': ['Painting\rTEL;TYPE=CELL:5550009999'],
        'based_in': 'Columbus\rTEL;TYPE=HOME:5550000000',
    })
    props = [ln.split(':', 1)[0].split(';')[0] for ln in card.split('\r\n')
             if ln and not ln.startswith(' ')]
    assert props.count('TEL') == 1
    assert '\rTEL' not in card


def test_a_carriage_return_is_not_stored_in_a_trade_or_a_name():
    assert all('\r' not in t and '\n' not in t for t in c.normalize_trades('Painting\rTEL;TYPE=CELL:555'))
    rec = c.clean_record({'company': 'Acme\rTEL;TYPE=CELL:555', 'notes': 'line\r\nnext'})
    assert '\r' not in rec['company']
    assert rec['notes'] == 'line\nnext'


# ── vCard in (Add from my phone) ────────────────────────────────────────────

IPHONE_CARD = (
    'BEGIN:VCARD\r\nVERSION:3.0\r\nPRODID:-//Apple Inc.//iPhone OS 18.1//EN\r\n'
    'N:Test;Gail;;;\r\nFN:Gail Test\r\nORG:Gail’s Painting LLC;\r\n'
    'item1.TEL;type=pref:(614) 555-0103\r\nTEL;type=HOME;type=VOICE:937-555-0000\r\n'
    'item2.EMAIL;type=INTERNET;type=pref:gail@example.com\r\n'
    'PHOTO;ENCODING=b;TYPE=JPEG:/9j/4AAQSkZJRgABAQAASABIAAD/4QBMRXhpZgAATU0AKgAAAAgAAgESAA\r\n'
    ' MAAAABAAEAAIdpAAQAAAABAAAAJgAAAAAAAqACAAQAAAABAAAAMqADAAQAAAABAAAAMgAAAAD\r\n'
    'NOTE:Met at the Columbus job\\, does wallpaper\r\nEND:VCARD\r\n'
)


def test_an_iphone_contact_card_fills_the_form():
    got = c.parse_vcards(IPHONE_CARD.encode())
    assert got == [{'contact_name': 'Gail Test', 'first_name': 'Gail', 'last_name': 'Test',
                    'goes_by': '', 'company': 'Gail’s Painting LLC',
                    'phone': '614-555-0103', 'email': 'gail@example.com',
                    'notes': 'Met at the Columbus job, does wallpaper'}]


def test_a_card_file_with_several_people_returns_them_all():
    two = IPHONE_CARD + 'BEGIN:VCARD\nVERSION:3.0\nFN:Acme Drywall\nORG:Acme Drywall\nTEL;CELL:6145550199\nEND:VCARD\n'
    got = c.parse_vcards(two)
    assert len(got) == 2
    assert got[1]['contact_name'] == '' and got[1]['company'] == 'Acme Drywall'


def test_android_2_1_quoted_printable_card():
    card = ('BEGIN:VCARD\nVERSION:2.1\nN;CHARSET=UTF-8;ENCODING=QUOTED-PRINTABLE:Pe=C3=B1a;Jos=C3=A9;;;\n'
            'FN;CHARSET=UTF-8;ENCODING=QUOTED-PRINTABLE:Jos=C3=A9 Pe=C3=B1a\nTEL;CELL:+16145550111\nEND:VCARD\n')
    got = c.parse_vcards(card.encode())
    assert got[0]['contact_name'] == 'José Peña' and got[0]['phone'] == '614-555-0111'


def test_a_card_with_only_a_number_still_comes_through():
    got = c.parse_vcards('BEGIN:VCARD\nVERSION:3.0\nTEL:6145550123\nEND:VCARD\n')
    # no name: the number stands in as what they go by, so the card is not blank
    assert got[0]['goes_by'] == '614-555-0123' and got[0]['contact_name'] == ''
    assert c.parse_vcards('not a card') == []


# ── spreadsheet out ─────────────────────────────────────────────────────────

def test_download_has_first_last_goes_by_and_cities_then_the_teams_columns():
    import openpyxl
    data = c.export_xlsx([{'first_name': 'Sam', 'last_name': 'Sample', 'goes_by': 'Sammy',
                           'company': 'S Co', 'phone': '614-555-0102',
                           'trades': ['Carpentry', 'Painting'], 'work_areas': ['Columbus', 'Dayton'],
                           'insured': 'yes', 'monday_group': '', 'missing': []}])
    ws = openpyxl.load_workbook(io.BytesIO(data)).active
    headers = [x.value for x in ws[1]]
    assert headers[:3] == ['First name', 'Last name', 'Goes by']
    for h in HEADERS[1:]:  # every column of the team's sheet is still there
        assert h in headers, h
    cell = lambda h: ws.cell(2, headers.index(h) + 1).value
    assert cell('Trade(s)') == 'Carpentry / Painting' and cell('Works in') == 'Columbus / Dayton'
    assert cell('insurance and liability?') == 'yes'
    # and it imports back in, names and cities included
    rows, _ = c.parse_sheet(data)
    r = rows[0]
    assert (r['first_name'], r['last_name'], r['goes_by']) == ('Sam', 'Sample', 'Sammy')
    assert r['trades'] == ['Carpentry', 'Painting'] and r['work_areas'] == ['Columbus', 'Dayton']


def test_download_keeps_a_leading_equals_as_text():
    import openpyxl
    payload = '=HYPERLINK("http://evil.example","click")'
    data = c.export_xlsx([{'company': 'S Co', 'notes': payload, 'first_name': '=1+1'}])
    ws = openpyxl.load_workbook(io.BytesIO(data)).active
    headers = [cell.value for cell in ws[1]]
    notes = ws.cell(2, headers.index('Notes') + 1)
    name = ws.cell(2, headers.index('First name') + 1)
    assert notes.value == payload and notes.data_type == 's'
    assert name.value == '=1+1' and name.data_type == 's'


# ── Monday ──────────────────────────────────────────────────────────────────

MONDAY_ITEMS = [
    {'id': '1', 'name': 'Jireh Color Construction', 'url': 'https://m/1',
     'group': {'title': 'Sub contractors - Compliant'},
     'column_values': [{'id': 'text', 'text': 'Kevin Castro'},
                       {'id': 'dropdown_mkpn2fy0', 'text': 'Interior Paint, Exterior Paint'},
                       {'id': 'text11', 'text': 'Columbus'},
                       {'id': 'text_mkpnyckv', 'text': 'Kevin@Example.com'}]},
    {'id': '2', 'name': 'Ginas Painting', 'group': {'title': 'Potential Subs NOT COMPLIANT'},
     'column_values': []},
]


def test_monday_items_become_searchable_rows():
    rows = c.monday_rows_from_items(MONDAY_ITEMS)
    assert rows[0]['company'] == 'Ginas Painting'
    jireh = rows[1]
    assert jireh['trades'] == ['Painting'] and jireh['based_in'] == 'Columbus'
    assert jireh['email'] == 'kevin@example.com' and jireh['phone'] == ''
    assert rows[0]['monday_url'].endswith('/boards/672547511/pulses/2')
    # The fixture's url is not a Monday link and must not be handed to the browser.
    assert jireh['monday_url'].endswith('/pulses/1')
    assert 'https://m/' not in jireh['monday_url']


def test_monday_fetch_is_cached_and_a_failure_keeps_the_last_list():
    c._monday_cache.update(at=0.0, items=None, error=None, fetched_at=None)
    calls = []

    def ok():
        calls.append(1)
        return MONDAY_ITEMS

    rows, err, _ = c.fetch_monday_rows(ok, now=1000)
    assert len(rows) == 2 and err is None
    c.fetch_monday_rows(ok, now=1100)
    assert len(calls) == 1  # inside five minutes

    def boom():
        calls.append(1)
        raise RuntimeError('down')

    rows, err, _ = c.fetch_monday_rows(boom, now=2000)
    assert len(rows) == 2 and 'Monday could not be reached' in err
    c.fetch_monday_rows(boom, now=2010)
    assert len(calls) == 2  # a failure is remembered for 30s, not retried per page load
    rows, err, _ = c.fetch_monday_rows(ok, now=2040)
    assert err is None
    c._monday_cache.update(at=0.0, items=None, error=None, fetched_at=None)


def test_monday_is_read_only_here():
    src = open(os.path.join(ROOT, 'contractors.py'), encoding='utf-8').read()
    for word in ('change_column_value', 'create_item', 'mutation'):
        assert word not in src


def test_hub_rows_are_never_matched_to_monday_by_name():
    """Linking is a pick in the editor. Nothing compares a Hub name to a
    Monday name — see the 2026-09-30 rule in CLAUDE.md."""
    src = open(os.path.join(ROOT, 'contractors.py'), encoding='utf-8').read()
    body = src.split('def _payload', 1)[1].split('def _deny', 1)[0]
    assert "monday_item_id" in body and "company'].lower" not in body


# ── wiring ──────────────────────────────────────────────────────────────────

def test_feature_and_actions_have_digest_labels():
    import hub_usage
    assert c.FEATURE in hub_usage.FEATURE_LABELS
    src = open(os.path.join(ROOT, 'contractors.py'), encoding='utf-8').read()
    import re
    actions = set(re.findall(r"FEATURE, '([a-z_]+)'", src))
    assert "'restore_contractor' if restore else 'remove_contractor'" in src
    actions |= {'restore_contractor', 'remove_contractor'}
    assert actions >= {'add_contractor', 'edit_contractor', 'import', 'download_sheet', 'save_to_phone'}
    for a in actions:
        assert a in hub_usage.ACTION_LABELS, a


def test_new_actions_do_not_score_on_the_weekly_ranking():
    import re
    src = open(os.path.join(ROOT, 'weekly_recap.py'), encoding='utf-8').read()
    scored = re.search(r"SCORED_USAGE_ACTIONS = \(([^)]*)\)", src).group(1)
    for a in ('add_contractor', 'edit_contractor', 'save_to_phone', 'download_sheet',
              'remove_contractor', 'restore_contractor'):
        assert f"'{a}'" not in scored


def test_app_registers_the_routes_and_creates_the_table():
    src = open(os.path.join(ROOT, 'app.py'), encoding='utf-8').read()
    assert 'contractors.register_routes(app, get_db, USERS, require_login)' in src
    assert 'contractors.init_tables(cur)' in src
    dash = open(os.path.join(ROOT, 'templates', 'dashboard.html'), encoding='utf-8').read()
    assert 'href="/contractors"' in dash


def test_guests_are_not_let_in():
    assert not c.can_use({'demo': {'role': 'guest'}}, 'demo')
    assert not c.can_use({}, 'nobody')
    assert c.can_use({'nick_triplett': {'role': 'pm'}}, 'nick_triplett')


def test_page_builds_cards_without_innerhtml_from_data():
    html = open(os.path.join(ROOT, 'templates', 'contractors.html'), encoding='utf-8').read()
    # every innerHTML write in the page clears a box; data goes in via textContent
    import re
    assert all(m == "''" for m in re.findall(r"innerHTML = ([^;]+);", html))


# ── database + routes (real Postgres) ───────────────────────────────────────

DSN = os.environ.get('TEST_DATABASE_URL')
needs_db = pytest.mark.skipif(not DSN, reason='TEST_DATABASE_URL not set')


@pytest.fixture
def db():
    import psycopg2
    conn = psycopg2.connect(DSN)
    cur = conn.cursor()
    cur.execute('DROP TABLE IF EXISTS contractors')
    c.init_tables(cur)
    conn.commit()
    conn.close()

    def get_db():
        return psycopg2.connect(DSN)

    yield get_db


@needs_db
def test_import_twice_updates_rather_than_duplicates(db):
    rows, _ = c.parse_sheet(sheet_bytes())
    conn = db()
    assert c.import_rows(conn, rows, 'nick_triplett') == {'created': 3, 'updated': 0, 'unchanged': 0}
    conn.commit()
    # someone fills in an email in the Hub; the sheet still says N/A
    sam = [r for r in c.list_contractors(conn) if r['contact_name'] == 'Sam Sample'][0]
    pat = [r for r in c.list_contractors(conn) if r['contact_name'] == 'Pat Example'][0]
    c.update_contractor(conn, pat['id'], {'email': 'pat@example.com'}, 'harrison_hollon')
    conn.commit()
    # second import: Sam got insurance, and his number is typed differently
    later = [list(r) for r in SHEET_ROWS]
    later[1][2] = '614.555.0102'
    later[1][8] = 'yes'
    rows2, _ = c.parse_sheet(sheet_bytes(later))
    assert c.import_rows(conn, rows2, 'nick_triplett') == {'created': 0, 'updated': 1, 'unchanged': 2}
    conn.commit()
    got = {r['contact_name']: r for r in c.list_contractors(conn)}
    assert len(got) == 3
    assert got['Sam Sample']['insured'] == 'yes' and got['Sam Sample']['id'] == sam['id']
    assert got['Pat Example']['email'] == 'pat@example.com'  # N/A did not wipe it
    conn.close()


@needs_db
def test_removed_rows_stay_removed_on_reimport(db):
    rows, _ = c.parse_sheet(sheet_bytes())
    conn = db()
    c.import_rows(conn, rows, 'nick_triplett')
    first = c.list_contractors(conn)[0]
    assert c.archive_contractor(conn, first['id'], 'nick_triplett')
    conn.commit()
    c.import_rows(conn, rows, 'nick_triplett')
    conn.commit()
    assert len(c.list_contractors(conn)) == 2
    allr = c.list_contractors(conn, include_archived=True)
    gone = [r for r in allr if r['id'] == first['id']][0]
    assert gone['archived'] and gone['archived_by'] == 'nick_triplett'
    conn.close()


@needs_db
def test_reimport_updates_the_live_row_when_a_removed_row_shares_the_phone(db):
    rows, _ = c.parse_sheet(sheet_bytes())
    conn = db()
    c.import_rows(conn, rows, 'nick_triplett')
    conn.commit()
    removed = [r for r in c.list_contractors(conn) if r['phone_digits'] == '6145550101'][0]
    assert c.archive_contractor(conn, removed['id'], 'nick_triplett')
    conn.commit()
    live = c.create_contractor(conn, c.clean_record({
        'contact_name': 'Pat Example', 'company': 'Example Windows & wall decor',
        'phone': '614-555-0101', 'notes': 'typed in the Hub'}), 'harrison_hollon')
    conn.commit()
    later = [list(r) for r in SHEET_ROWS]
    later[0][3] = 'pat-live@example.com'
    rows2, _ = c.parse_sheet(sheet_bytes(later))
    c.import_rows(conn, rows2, 'nick_triplett')
    conn.commit()
    live2 = c.get_contractor(conn, live['id'])
    archived = c.get_contractor(conn, removed['id'])
    assert live2['email'] == 'pat-live@example.com'
    assert live2['notes'] == 'typed in the Hub'
    assert archived['archived'] and archived['email'] in ('', None)
    conn.close()


@needs_db
def test_two_live_rows_cannot_share_a_full_phone(db):
    import psycopg2
    conn = db()
    c.create_contractor(conn, c.clean_record({'company': 'A', 'phone': '614-555-0199'}), 'nick_triplett')
    conn.commit()
    with pytest.raises(psycopg2.IntegrityError):
        c.create_contractor(conn, c.clean_record({'company': 'B', 'phone': '6145550199'}), 'nick_triplett')
        conn.commit()
    conn.rollback()
    conn.close()


def _client(get_db, user='nick_triplett'):
    from flask import Flask, session
    from functools import wraps
    app = Flask(__name__, template_folder=os.path.join(ROOT, 'templates'),
                static_folder=os.path.join(ROOT, 'static'))
    app.secret_key = 'test'
    users = {'nick_triplett': {'role': 'pm', 'display': 'Nick Triplett'},
             'demo': {'role': 'guest', 'display': 'Demo'}}

    def require_login(f):
        @wraps(f)
        def d(*a, **k):
            if session.get('user_key') not in users:
                return 'login', 401
            return f(*a, **k)
        return d

    app.add_url_rule('/dashboard', 'dashboard', lambda: 'dash')
    c.register_routes(app, get_db, users, require_login)
    client = app.test_client()
    with client.session_transaction() as s:
        s['user_key'] = user
    return client


@needs_db
def test_routes_end_to_end(db, monkeypatch):
    monkeypatch.setattr(c, 'fetch_monday_rows', lambda **k: (c.monday_rows_from_items(MONDAY_ITEMS), None, None))
    cl = _client(db)
    r = cl.post('/api/contractors/import', data={'file': (io.BytesIO(sheet_bytes()), 'sheet.xlsx')},
                content_type='multipart/form-data')
    assert r.get_json()['counts']['created'] == 3

    page = cl.get('/contractors')
    assert page.status_code == 200 and b'Save to iPhone' in page.data

    data = cl.get('/api/contractors').get_json()
    assert len(data['rows']) == 3 and len(data['monday']) == 2
    gail = [x for x in data['rows'] if x['contact_name'] == 'Gail Test'][0]

    # link Gail to the Monday item someone already made for her
    r = cl.post(f"/api/contractors/{gail['id']}", json={'monday_item_id': '2', 'trades': 'Wallpaper/Painting'})
    row = r.get_json()['row']
    assert row['monday_group'] == 'Potential Subs NOT COMPLIANT' and row['trades'] == ['Wallpaper', 'Painting']
    data = cl.get('/api/contractors').get_json()
    assert [m['company'] for m in data['monday']] == ['Jireh Color Construction']  # not listed twice

    v = cl.get(f"/contractors/{gail['id']}/contact.vcf")
    assert v.headers['Content-Type'].startswith('text/vcard')
    assert v.headers['Content-Disposition'].startswith('inline;')
    assert b'TEL;TYPE=CELL,VOICE:614-555-0103' in v.data
    mv = cl.get('/contractors/monday/1/contact.vcf')
    assert b'ORG:Jireh Color Construction' in mv.data

    # add from phone: read the card (saves nothing), then save with a trade
    r = cl.post('/api/contractors/read-contact', data={'file': (io.BytesIO(IPHONE_CARD.encode()), 'Gail.vcf')},
                content_type='multipart/form-data')
    assert r.get_json()['contacts'][0]['phone'] == '614-555-0103'
    assert len(cl.get('/api/contractors').get_json()['rows']) == 3
    r = cl.post('/api/contractors', json={'contact_name': 'New Person', 'phone': '6145550177',
                                          'trades': ['Drywall'], 'source': 'phone'})
    assert r.get_json()['row']['source'] == 'phone'

    r = cl.post('/api/contractors/bulk', json={'contacts': [{'company': 'Acme Drywall', 'phone': '6145550199'},
                                                            {'contact_name': 'New Person', 'phone': '614-555-0177'}],
                                               'trades': 'Drywall'})
    assert r.get_json()['counts'] == {'created': 1, 'updated': 0, 'unchanged': 1}

    x = cl.get('/contractors/export.xlsx')
    assert x.status_code == 200 and x.data[:2] == b'PK'

    assert cl.post('/api/contractors', json={'notes': 'no name'}).status_code == 400
    assert cl.post('/api/contractors', data='x').status_code == 400  # JSON only
    assert cl.post(f"/api/contractors/{gail['id']}", json={'contact_name': '', 'company': ''}).status_code == 400


@needs_db
def test_guest_login_is_refused(db):
    cl = _client(db, user='demo')
    assert cl.get('/contractors').status_code == 302
    assert cl.get('/api/contractors').status_code == 403
    assert cl.post('/api/contractors', json={'company': 'x'}).status_code == 403


# ── 2026-12-04: names, goes by, cities, missing info, Monday fill-in ────────
# Thomas: populate the contacts more thoroughly — first and last name, what
# they go by, phone, email, trades and the cities they work — and take out
# the ones with hardly any info. Everything goes onto an iPhone and into the
# spreadsheet the same way.

def test_one_name_box_is_split_into_first_and_last():
    rec = c.clean_record({'contact_name': 'Erica Esquivel Calderon', 'company': 'Pro Painters'})
    assert (rec['first_name'], rec['last_name']) == ('Erica', 'Esquivel Calderon')
    rec = c.clean_record({'first_name': 'Noe', 'last_name': 'Chilel', 'contact_name': 'ignored'})
    assert rec['contact_name'] == 'Noe Chilel'
    assert c.clean_record({'notes': 'x'}, partial=True) == {'notes': 'x'}


def test_a_goes_by_alone_is_enough_to_save():
    rec = c.clean_record({'goes_by': 'Pru'})
    assert c.has_identity(rec) and rec['contact_name'] == ''


def test_cities_they_work_are_split_and_tidied():
    assert c.normalize_places('columbus / Dayton, springfield and OH') == ['Columbus', 'Dayton', 'Springfield', 'OH']
    assert c.normalize_places(['Dayton', 'dayton']) == ['Dayton']
    assert c.normalize_places('N/A') == []


def test_missing_info_needs_a_name_and_a_way_to_reach_them():
    assert c.missing_info({'company': 'Blancos'}) == ['name', 'phone or email']
    assert c.missing_info({'goes_by': 'Pru', 'company': 'Platas'}) == ['phone or email']
    assert c.missing_info({'first_name': 'Gina', 'email': 'g@example.com'}) == []


def test_sheet_with_first_last_goes_by_and_works_in_columns():
    rows, _ = c.parse_sheet(b'First Name,Last Name,Goes by,Company,Cell,Works in,Sub Common Name\n'
                            b'Prudencio,Plata,Pru,Platas Renovations,937-555-0100,Dayton / Springfield,x\n')
    r = rows[0]
    assert (r['first_name'], r['last_name'], r['goes_by']) == ('Prudencio', 'Plata', 'Pru')
    assert r['work_areas'] == ['Dayton', 'Springfield'] and r['phone'] == '937-555-0100'


def test_mondays_sub_common_name_header_is_what_they_go_by():
    rows, _ = c.parse_sheet(b'Name,Sub Common Name,Area\nPlatas Renovations,Pru,Dayton\n')
    assert rows[0]['goes_by'] == 'Pru' and rows[0]['work_areas'] == ['Dayton']


def test_iphone_card_has_first_last_nickname_and_cities():
    card = c.build_vcard({'first_name': 'Prudencio', 'last_name': 'Plata', 'goes_by': 'Pru',
                          'company': 'Platas Renovations', 'phone': '937-555-0100',
                          'trades': ['Remodeling'], 'work_areas': ['Dayton', 'Springfield']})
    assert 'N:Plata;Prudencio;;;' in card and 'FN:Prudencio Plata' in card
    assert 'NICKNAME:Pru' in card
    assert 'Works in: Dayton\\, Springfield' in card
    # a two-word last name stays the last name on the phone
    card = c.build_vcard({'first_name': 'Erica', 'last_name': 'Esquivel Calderon', 'phone': '1'})
    assert 'N:Esquivel Calderon;Erica;;;' in card


def test_a_contact_known_only_by_what_they_go_by():
    card = c.build_vcard({'goes_by': 'Walter', 'company': 'Seler Painting', 'phone': '6145550000'})
    assert 'FN:Walter' in card and 'N:;Walter;;;' in card and 'NICKNAME' not in card


def test_nickname_comes_back_from_a_phone_card():
    got = c.parse_vcards('BEGIN:VCARD\nVERSION:3.0\nN:Plata;Prudencio;;;\nFN:Prudencio Plata\n'
                         'NICKNAME:Pru\nTEL:9375550100\nEND:VCARD\n')
    assert (got[0]['first_name'], got[0]['last_name'], got[0]['goes_by']) == ('Prudencio', 'Plata', 'Pru')


def test_monday_names_sort_person_from_business_and_alias():
    n = c._monday_names
    assert n('Seler Painting & More', 'Walter') == ('', '', 'Walter', 'Seler Painting & More')
    assert n('Jireh Color Construction', 'Kevin Castro') == ('Kevin', 'Castro', '', 'Jireh Color Construction')
    assert n('Jimmi Aguilar', 'J Aguilar Construction') == ('Jimmi', 'Aguilar', '', 'J Aguilar Construction')
    assert n('Jack Costello', '') == ('Jack', 'Costello', '', '')
    assert n('Blancos', '') == ('', '', '', 'Blancos')
    assert n('Mike Lopez', 'Mike Lopez - Tile Guy') == ('Mike', 'Lopez', '', '')


def test_the_deleted_phone_column_is_found_by_title_when_it_comes_back():
    assert c.find_phone_column([{'id': 'text', 'title': 'Sub Common Name', 'type': 'text'}]) is None
    cols = [{'id': 'text', 'title': 'Sub Common Name', 'type': 'text'},
            {'id': 'text4', 'title': 'Phone Number', 'type': 'text'}]
    assert c.find_phone_column(cols) == 'text4'
    items = [dict(MONDAY_ITEMS[0], column_values=MONDAY_ITEMS[0]['column_values'] +
                  [{'id': 'text4', 'text': '(614) 555-0142'}])]
    row = c.monday_rows_from_items(items, 'text4')[0]
    assert row['phone'] == '614-555-0142' and row['first_name'] == 'Kevin'
    assert c.missing_info(row) == []


def test_fetch_asks_monday_for_the_phone_column_only_when_the_board_has_one():
    import monday_client
    asked = {}

    def fake_describe(board_id):
        return {'columns': [{'id': 'text4', 'title': 'Phone Number', 'type': 'text'}]}

    def fake_fetch(board_id, groups, cols):
        asked['cols'] = cols
        return []

    c._monday_cache.update(at=0.0, items=None, error=None, fetched_at=None)
    orig = (monday_client.describe_board, monday_client.fetch_grouped_items)
    monday_client.describe_board, monday_client.fetch_grouped_items = fake_describe, fake_fetch
    try:
        c.fetch_monday_rows(force=True)
        assert 'text4' in asked['cols']
        monday_client.describe_board = lambda b: {'columns': []}
        c.fetch_monday_rows(force=True)
        assert 'text4' not in asked['cols']
    finally:
        monday_client.describe_board, monday_client.fetch_grouped_items = orig
        c._monday_cache.update(at=0.0, items=None, error=None, fetched_at=None)


def test_a_linked_hub_row_wins_and_monday_fills_its_gaps():
    hub = {'first_name': 'Kevin', 'last_name': '', 'phone': '614-555-0001', 'email': '',
           'trades': ['Drywall'], 'work_areas': []}
    mon = c.monday_rows_from_items(MONDAY_ITEMS)[1]
    mon['phone'] = '614-555-9999'
    got = c.merge_monday(hub, mon)
    assert got['phone'] == '614-555-0001'          # Hub value kept
    assert got['last_name'] == 'Castro' and got['email'] == 'kevin@example.com'  # gaps filled
    assert got['trades'] == ['Drywall', 'Painting'] and got['work_areas'] == ['Columbus']


@needs_db
def test_older_rows_get_first_and_last_names_once(db):
    import psycopg2
    conn = psycopg2.connect(DSN)
    cur = conn.cursor()
    cur.execute('DROP TABLE contractors')
    # the 2026-12-03 shape: no first / last / goes by / work areas
    cur.execute("CREATE TABLE contractors (id SERIAL PRIMARY KEY, contact_name TEXT NOT NULL DEFAULT '', "
                "company TEXT NOT NULL DEFAULT '', phone TEXT NOT NULL DEFAULT '', "
                "phone_digits TEXT NOT NULL DEFAULT '', archived BOOLEAN NOT NULL DEFAULT FALSE)")
    cur.execute("INSERT INTO contractors (contact_name, company) VALUES "
                "('Erica Esquivel Calderon', 'Pro'), ('Walter', 'Seler'), ('', 'Blancos')")
    c.init_tables(cur)
    cur.execute('SELECT contact_name, first_name, last_name FROM contractors ORDER BY id')
    assert cur.fetchall() == [('Erica Esquivel Calderon', 'Erica', 'Esquivel Calderon'),
                              ('Walter', 'Walter', ''), ('', '', '')]
    cur.execute("UPDATE contractors SET first_name = 'Walt' WHERE id = 2")
    c.init_tables(cur)  # a second boot does not redo a name someone typed
    cur.execute('SELECT first_name FROM contractors WHERE id = 2')
    assert cur.fetchone() == ('Walt',)
    conn.rollback()
    conn.close()


@needs_db
def test_fill_in_a_monday_sub_and_save_everyone_to_the_phone(db, monkeypatch):
    mrows = c.monday_rows_from_items(MONDAY_ITEMS)
    monkeypatch.setattr(c, 'fetch_monday_rows', lambda **k: (mrows, None, None))
    cl = _client(db)
    data = cl.get('/api/contractors').get_json()
    by_id = {m['monday_item_id']: m for m in data['monday']}
    assert by_id['2']['missing'] == ['name', 'phone or email']  # Ginas Painting: hidden on the page
    assert by_id['1']['missing'] == []                           # Kevin Castro has an email

    # "Fill in" on Ginas Painting: a Hub row tied to the Monday item
    r = cl.post('/api/contractors', json={'first_name': 'Gina', 'last_name': 'Pratt', 'goes_by': 'Gina',
                                          'company': 'Ginas Painting', 'phone': '614-555-0103',
                                          'work_areas': 'Columbus, Dublin', 'monday_item_id': '2',
                                          'source': 'monday'})
    row = r.get_json()['row']
    assert row['source'] == 'monday' and row['contact_name'] == 'Gina Pratt'
    data = cl.get('/api/contractors').get_json()
    assert [m['monday_item_id'] for m in data['monday']] == ['1']   # not shown twice
    gina = data['rows'][0]
    assert gina['missing'] == [] and gina['monday_group'] == 'Potential Subs NOT COMPLIANT'
    assert gina['work_areas'] == ['Columbus', 'Dublin']

    # "Fill in" with a number someone on the list already has says so
    r = cl.post('/api/contractors', json={'first_name': 'Kevin', 'company': 'Jireh',
                                          'phone': '(614) 555-0103', 'monday_item_id': '1',
                                          'source': 'monday'})
    assert r.status_code == 409 and 'already has that phone number' in r.get_json()['error']

    # editing one name box keeps the other
    r = cl.post(f"/api/contractors/{gina['id']}", json={'last_name': 'Pratt-Smith'})
    assert r.get_json()['row']['contact_name'] == 'Gina Pratt-Smith'

    # one file with both contacts; a contact with no phone or email is left out
    cl.post('/api/contractors', json={'company': 'Blancos'})
    blancos = [x for x in cl.get('/api/contractors').get_json()['rows'] if x['company'] == 'Blancos'][0]
    v = cl.get(f"/contractors/contacts.vcf?ids={gina['id']},{blancos['id']}&monday=1,2")
    assert v.status_code == 200 and v.headers['Content-Disposition'].startswith('inline;')
    body = v.data.decode()
    assert body.count('BEGIN:VCARD') == 2
    assert 'FN:Gina Pratt-Smith' in body and 'FN:Kevin Castro' in body and 'Blancos' not in body
    assert cl.get('/contractors/contacts.vcf?ids=&monday=').status_code == 404

    # the spreadsheet carries Monday subs too, with what each is missing
    import openpyxl
    ws = openpyxl.load_workbook(io.BytesIO(cl.get('/contractors/export.xlsx').data)).active
    headers = [x.value for x in ws[1]]
    names = [ws.cell(i, headers.index('Company name') + 1).value for i in range(2, ws.max_row + 1)]
    assert 'Jireh Color Construction' in names and 'Ginas Painting' in names
    missing = {ws.cell(i, headers.index('Company name') + 1).value: ws.cell(i, headers.index('Missing') + 1).value
               for i in range(2, ws.max_row + 1)}
    assert missing['Blancos'] == 'name / phone or email'
