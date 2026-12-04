"""Contractors — a searchable list of trade partners and the people we are
trying to sign up, with a Save to iPhone button on every one.

Thomas, 2026-12-03, from Nick Triplett and Harrison Hollon's texts: they are
building a Columbus list of subs in a shared spreadsheet ("Columbus Contractors
Team Nick and Harrison") so they can look someone up quickly and **search by
trade**. Once a sub is signed up and used, they move to Monday's Sub Info
board; until then this is where prospects live. Thomas added: press a button
on a contact to put it on your iPhone, and the reverse, add a contact from
your phone into the Hub, because that is what will get people using it.

── What this is, and what it is not ────────────────────────────────────────

* **The Hub owns the prospect list** (`contractors` table). Monday's Sub Info
  board has no phone column, so it cannot hold what the spreadsheet holds.
* **Monday Sub Info is shown beside it, read-only** (compliant, potential and
  out-of-compliance groups; "No Longer Active" is left out). One search covers
  both, so "who do we have for drywall" is one question. Nothing here writes
  to Monday.
* **A Hub row is tied to a Monday item only when someone picks the item.**
  Looks like it should match by name. It must not: the Monday board has two
  "Jack Costello" items and "Ginas Painting" vs "Gina's Painting LLC", and
  Thomas's standing rule for Monday data is never match on name, email or
  phone (CLAUDE.md, 2026-09-30). A linked item is hidden from the Monday list
  so the same sub is not shown twice.
* **The spreadsheet can be re-imported.** Import updates a row with the same
  phone number (digits only) and adds the rest; a blank or "unqualified" cell
  never overwrites what someone typed in the Hub. Nothing is deleted by an
  import. Rows with no phone match on exact name + company, the Hub's own list
  and no one else's, which is why the Monday rule above does not apply here.
* **Removing a contractor archives it.** `archived_by` / `archived_at` say who.

── Phones ──────────────────────────────────────────────────────────────────

Save to iPhone is a vCard (`.vcf`) served inline as `text/vcard`. iOS Safari
opens that as a contact preview with "Create New Contact"; Android and
desktops download it and open it in their contacts app.

Add from my phone has two paths, because iOS does not let a web page read
Contacts by default. Where the browser offers the Contact Picker
(`navigator.contacts`, Android Chrome; iOS only behind a Safari feature flag),
the page uses it. Everywhere else it takes a `.vcf` file — on an iPhone:
Contacts → the person → Share Contact → Save to Files, then pick it in the
Hub. `parse_vcards` reads that file; the person still picks the trades before
saving, because a contact card has no trade on it.
"""
from __future__ import annotations

import io
import re
import time
from datetime import datetime, timezone

FEATURE = 'contractors'


def sub_info_board_id():
    """Same board compliance uses, so one env value cannot drift from the other."""
    import monday_client
    return monday_client.SUB_INFO_BOARD_ID


# Groups shown beside the Hub list. "No Longer Active" is left out on purpose
# — same reasoning as monday_client.ACTIVE_GROUPS for compliance.
MONDAY_GROUPS = (
    'Sub contractors - Compliant',
    'Potential Subs NOT COMPLIANT',
    'Out of Compliance',
)
MONDAY_COLUMNS = ('text', 'dropdown_mkpn2fy0', 'text11', 'text_mkpnyckv')
MONDAY_CACHE_SEC = 300
MONDAY_FAILED_CACHE_SEC = 30

MAX_IMPORT_BYTES = 2 * 1024 * 1024
MAX_IMPORT_ROWS = 2000
MAX_IMPORT_COLS = 40
MAX_BULK_VCARDS = 500
DUPLICATE_PHONE = ('Someone on the list already has that phone number. Search for it and '
                   'add to that contact instead.')
MAX_VCARD_BYTES = 2 * 1024 * 1024  # a contact photo makes a card ~100–500 KB

# ── choices ──────────────────────────────────────────────────────────────────
# Each yes/no-ish column from the spreadsheet keeps the sheet's own words.
# Blank means "nobody has found out yet"; the sheet writes that "unqualified"
# or "N/A", and both import as blank.
CHOICES = {
    'travel': ('yes', 'no', 'unsure'),
    'contacted': ('yes', 'no'),
    'insured': ('yes', 'no', 'pending', 'unsure'),
    'fit': ('yes', 'no', 'unsure'),
    'in_system': ('yes', 'no', 'pending'),
    'handyman': ('yes', 'no', 'unlikely', 'unsure'),
}
BLANK_WORDS = {'', 'unqualified', 'n/a', 'na', 'none', '-', '—', 'tbd', '?'}

TEXT_FIELDS = ('contact_name', 'first_name', 'last_name', 'goes_by', 'company',
               'phone', 'email', 'based_in', 'min_pay', 'notes')
FIELD_LIMITS = {'contact_name': 120, 'first_name': 60, 'last_name': 60,
                'goes_by': 60, 'company': 160, 'phone': 40, 'email': 160,
                'based_in': 80, 'min_pay': 80, 'notes': 4000}

# What a contact needs before it is worth putting on someone's phone
# (Thomas, 2026-12-04): a person's name and a way to reach them. Entries
# without both are hidden behind "Show N missing info", not deleted.
def missing_info(rec):
    """['name', 'phone or email'] — what this contact still lacks."""
    out = []
    if not (rec.get('first_name') or rec.get('last_name') or rec.get('goes_by')):
        out.append('name')
    if not (rec.get('phone') or rec.get('email')):
        out.append('phone or email')
    return out

# ── trades ───────────────────────────────────────────────────────────────────
# Spellings people actually use → one name, so the trade filter finds them.
# Monday's Sub Info dropdown splits paint into Interior/Exterior; here both
# are Painting, which is how Nick and Harrison search. Anything not listed is
# kept as typed (title case), so a new trade needs no code change.
TRADE_ALIASES = {
    'paint': 'Painting', 'painting': 'Painting', 'painter': 'Painting',
    'painters': 'Painting', 'interior paint': 'Painting',
    'interior painting': 'Painting', 'exterior paint': 'Painting',
    'exterior painting': 'Painting',
    'wallpaper': 'Wallpaper', 'wallcovering': 'Wallpaper',
    'wall covering': 'Wallpaper', 'wallcoverings': 'Wallpaper',
    'wall decor': 'Wallpaper',
    'window': 'Windows', 'windows': 'Windows',
    'carpentry': 'Carpentry', 'carpenter': 'Carpentry', 'trim': 'Carpentry',
    'faux': 'Faux Finish', 'faux finish': 'Faux Finish',
    'faux finishes': 'Faux Finish',
    'limewash': 'Limewash', 'lime wash': 'Limewash',
    'drywall': 'Drywall', 'masonry': 'Masonry', 'brick': 'Masonry',
    'siding': 'Siding', 'roof': 'Roofing', 'roofing': 'Roofing',
    'concrete': 'Concrete', 'gutter': 'Gutters', 'gutters': 'Gutters',
    'plumbing': 'Plumbing', 'plumber': 'Plumbing',
    'electric': 'Electrical', 'electrical': 'Electrical',
    'electrician': 'Electrical',
    'hvac': 'HVAC', 'heating and cooling': 'HVAC',
    'flooring': 'Flooring', 'floors': 'Flooring', 'carpet': 'Flooring',
    'landscaping': 'Landscaping', 'landscape': 'Landscaping',
    'tree': 'Tree Service', 'tree service': 'Tree Service',
    'handyman': 'Handyman', 'general contractor': 'General Contractor',
    'gc': 'General Contractor', 'remodeling': 'Remodeling',
    'welding': 'Welding', 'paving': 'Paving', 'asphalt': 'Paving',
    'fencing': 'Fencing', 'fence': 'Fencing', 'decks': 'Decks',
    'deck': 'Decks',
}

_TRADE_SPLIT = re.compile(r'\s*(?:/|,|;|\+|&|\band\b|\n)\s*', re.I)


def normalize_trades(value):
    """'Carpentry/ Painting/ Wallpaper' → ['Carpentry', 'Painting', 'Wallpaper'].

    Accepts a string or a list. Order kept, duplicates dropped. "Heating and
    cooling" is looked up whole before splitting on "and".
    """
    if value is None:
        return []
    parts = value if isinstance(value, (list, tuple)) else [value]
    out = []
    for part in parts:
        # A carriage return is a new vCard line. Trades are stored and later
        # written into a contact card, so one cannot survive inside a name.
        text = str(part or '').replace('\r\n', '\n').replace('\r', '\n')
        text = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', '', text).strip()
        if not text or text.lower() in BLANK_WORDS:
            continue
        whole = TRADE_ALIASES.get(text.lower())
        pieces = [text] if whole else _TRADE_SPLIT.split(text)
        for piece in pieces:
            p = piece.strip().strip('.').strip()
            if not p or p.lower() in BLANK_WORDS:
                continue
            name = TRADE_ALIASES.get(p.lower())
            if not name:
                name = p[:40] if p.isupper() else p[:40].title()
            if name not in out:
                out.append(name)
    return out[:12]


def normalize_places(value):
    """'Columbus / Dayton, Springfield' → ['Columbus', 'Dayton', 'Springfield'].

    The cities someone works in. Title case unless typed in capitals
    ("OH"); order kept; duplicates dropped regardless of case.
    """
    if value is None:
        return []
    parts = value if isinstance(value, (list, tuple)) else [value]
    out, seen = [], set()
    for part in parts:
        text = clean_text('based_in', part)
        if not text:
            continue
        for piece in re.split(r'\s*(?:/|,|;|&|\band\b|\n)\s*', text, flags=re.I):
            p = piece.strip().strip('.').strip()
            if not p or p.lower() in BLANK_WORDS:
                continue
            name = p if p.isupper() else ' '.join(w[:1].upper() + w[1:] for w in p.split())
            if name.lower() not in seen:
                seen.add(name.lower())
                out.append(name[:40])
    return out[:12]


# Words that mark a business name rather than a person's.
_BUSINESS_WORDS = re.compile(
    r'\b(llc|inc|co|corp|company|construction|contracting|contractors?|painting|'
    r'painters|roofing|remodel(?:ing)?|renovations?|services?|solutions|electric(?:al)?|'
    r'plumbing|concrete|masonry|gutters?|drywall|flooring|hvac|heating|cooling|'
    r'landscap\w*|builders|properties|property|exteriors?|interiors?|welding|'
    r'paving|carpet|vinyl|decor|design|group|enterprises?|tree|cleaning|business)\b', re.I)


def split_name(full):
    """'Erica Esquivel Calderon' → ('Erica', 'Esquivel Calderon').

    First word is the first name, the rest the last name. Used only when no
    one typed the two separately; the form has both boxes.
    """
    words = str(full or '').split()
    if not words:
        return '', ''
    if len(words) == 1:
        return words[0], ''
    return words[0], ' '.join(words[1:])


def looks_like_person(text):
    """Two to four plain words, no business words, no digits or symbols."""
    t = str(text or '').strip()
    if not t or _BUSINESS_WORDS.search(t) or re.search(r'[\d&/@()\-]', t):
        return False
    return 2 <= len(t.split()) <= 4


def normalize_choice(field, value):
    """Lowercase one of the allowed words, or '' when unknown or blank.

    'Yes' → 'yes'; 'unqualified' → ''; anything not on the list → '' rather
    than a value the page has no option for.
    """
    v = str(value or '').strip().lower()
    if v in BLANK_WORDS:
        return ''
    if v in ('y', 'true', '1', 'x'):
        v = 'yes'
    elif v in ('n', 'false', '0'):
        v = 'no'
    elif v in ('maybe', 'not sure', 'unknown'):
        v = 'unsure'
    return v if v in CHOICES.get(field, ()) else ''


def clean_text(field, value):
    v = str(value if value is not None else '')
    # \r is not whitespace to a vCard reader: it starts a new property.
    v = v.replace('\r\n', '\n').replace('\r', '\n').replace('\t', ' ')
    v = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', '', v).strip()
    if v.lower() in BLANK_WORDS:
        return ''
    return v[:FIELD_LIMITS.get(field, 200)]


def phone_digits(phone):
    """Ten-digit key for matching re-imports. '+1 (614) 753-6024' → '6147536024'."""
    d = re.sub(r'\D', '', str(phone or ''))
    if len(d) == 11 and d.startswith('1'):
        d = d[1:]
    return d


def format_phone(phone):
    d = phone_digits(phone)
    if len(d) == 10:
        return f'{d[0:3]}-{d[3:6]}-{d[6:]}'
    return str(phone or '').strip()


def clean_record(data, partial=False):
    """Validated, normalized fields from a form or a parsed row.

    With ``partial`` only keys present in ``data`` come back (an edit that
    sends three fields changes three fields).
    """
    out = {}
    for f in TEXT_FIELDS:
        if partial and f not in data:
            continue
        out[f] = clean_text(f, data.get(f))
    # Names: the form sends first and last; a spreadsheet, a phone card or
    # Monday may only have one "name". contact_name is always "First Last",
    # so search, sorting and older callers keep working. A partial edit that
    # touches one name is completed from the stored row by the route first.
    names_given = 'first_name' in data or 'last_name' in data
    if not partial or names_given or 'contact_name' in data:
        if names_given:
            first, last = out.get('first_name', ''), out.get('last_name', '')
        else:
            first, last = split_name(out.get('contact_name', ''))
        out['first_name'], out['last_name'] = first, last
        out['contact_name'] = ' '.join(x for x in (first, last) if x)
    if 'phone' in out and out['phone']:
        out['phone'] = format_phone(out['phone'])
    if 'email' in out:
        out['email'] = out['email'].lower() if '@' in out['email'] else ''
    for f in CHOICES:
        if partial and f not in data:
            continue
        out[f] = normalize_choice(f, data.get(f))
    if not partial or 'trades' in data:
        out['trades'] = normalize_trades(data.get('trades'))
    if not partial or 'work_areas' in data:
        out['work_areas'] = normalize_places(data.get('work_areas'))
    if not partial or 'monday_item_id' in data:
        mid = re.sub(r'\D', '', str(data.get('monday_item_id') or ''))
        out['monday_item_id'] = int(mid) if mid else None
    return out


def has_identity(rec):
    return bool(rec.get('contact_name') or rec.get('first_name') or rec.get('last_name')
                or rec.get('goes_by') or rec.get('company'))


# ── spreadsheet import ───────────────────────────────────────────────────────
# Header words → field. Matched on the lowercased header containing the key,
# first hit wins, so the more specific keys come first.
HEADER_KEYS = (
    ('company', 'company'),
    ('business', 'company'),
    ('first name', 'first_name'),
    ('last name', 'last_name'),
    ('surname', 'last_name'),
    ('goes by', 'goes_by'),
    ('nickname', 'goes_by'),
    ('alias', 'goes_by'),
    ('common name', 'goes_by'),
    ('contractor name', 'contact_name'),
    ('contact name', 'contact_name'),
    ('phone', 'phone'),
    ('cell', 'phone'),
    ('email', 'email'),
    ('e-mail', 'email'),
    ('trade', 'trades'),
    ('works in', 'work_areas'),
    ('work in', 'work_areas'),
    ('service area', 'work_areas'),
    ('cities', 'work_areas'),
    ('areas', 'work_areas'),
    ('based', 'based_in'),
    ('city', 'based_in'),
    ('location', 'based_in'),
    ('area', 'work_areas'),
    ('travel', 'travel'),
    ('contacted', 'contacted'),
    ('insurance', 'insured'),
    ('liability', 'insured'),
    ('want to work', 'fit'),
    ('work with them', 'fit'),
    ('in the system', 'in_system'),
    ('in system', 'in_system'),
    ('handyman', 'handyman'),
    ('minimum', 'min_pay'),
    ('min pay', 'min_pay'),
    ('note', 'notes'),
    ('name', 'contact_name'),
)


def map_headers(header_row):
    """{column index: field} for a header row. Unknown headers are ignored."""
    mapping = {}
    taken = set()
    for i, raw in enumerate(header_row):
        h = str(raw or '').strip().lower()
        if not h:
            continue
        for key, field in HEADER_KEYS:
            if key in h and field not in taken:
                mapping[i] = field
                taken.add(field)
                break
    return mapping


def parse_sheet(data):
    """Rows from an .xlsx (every visible tab) or .csv.

    Returns (rows, warnings). A tab whose first non-empty row does not have a
    name or company column is skipped with a warning, not guessed at.
    """
    rows, warnings = [], []
    head = bytes(data[:4])
    wb = None
    try:
        if head.startswith(b'PK'):
            import openpyxl
            wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
            tabs = []
            for ws in wb.worksheets:
                if getattr(ws, 'sheet_state', 'visible') != 'visible':
                    continue
                # openpyxl fills every gap up to the sheet's stated size, and
                # those empty rows never count toward MAX_IMPORT_ROWS. A few-KB
                # file whose dimension says XFD1048576 will stall the worker.
                if ((ws.max_row or 0) > MAX_IMPORT_ROWS
                        or (ws.max_column or 0) > MAX_IMPORT_COLS):
                    label = str(ws.title or 'Sheet')[:80]
                    raise ValueError(
                        f'Tab "{label}" is too big. Keep it under {MAX_IMPORT_ROWS} rows '
                        f'and {MAX_IMPORT_COLS} columns, then import again.')
                tabs.append((ws.title, ws.iter_rows(
                    max_row=MAX_IMPORT_ROWS, max_col=MAX_IMPORT_COLS, values_only=True)))
        elif head.startswith(b'\xd0\xcf'):
            raise ValueError('That is an old .xls file. Open it in Excel and Save As .xlsx, then import again.')
        else:
            import csv
            text = data.decode('utf-8-sig', errors='replace')
            tabs = [('CSV', csv.reader(io.StringIO(text)))]

        for title, it in tabs:
            mapping = None
            for raw in it:
                cells = list(raw or ())
                if not any(str(c or '').strip() for c in cells):
                    continue
                if mapping is None:
                    mapping = map_headers(cells)
                    if not ({'contact_name', 'company'} & set(mapping.values())):
                        warnings.append(f'Skipped tab "{title}": no Name or Company column in its first row.')
                        break
                    continue
                rec = {}
                for i, field in mapping.items():
                    if i < len(cells):
                        rec[field] = cells[i]
                clean = clean_record(rec)
                if not has_identity(clean):
                    continue
                clean['_tab'] = title
                rows.append(clean)
                if len(rows) > MAX_IMPORT_ROWS:
                    raise ValueError(f'More than {MAX_IMPORT_ROWS} rows. Split the file and import it in parts.')
    finally:
        if wb is not None:
            wb.close()
    return rows, warnings


# ── vCard out ────────────────────────────────────────────────────────────────

def _vescape(s):
    """vCard text. ``\\n`` stays inside the line; a raw CR would start a new property."""
    s = str(s or '')
    s = s.replace('\\', '\\\\')
    s = s.replace('\r\n', '\\n').replace('\r', '\\n').replace('\n', '\\n')
    s = s.replace(',', '\\,').replace(';', '\\;')
    s = s.replace('\t', ' ')
    return re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', '', s)


def _fold(line):
    """RFC 6350 folding: 75 octets, continuation lines start with a space."""
    raw = line.encode('utf-8')
    if len(raw) <= 75:
        return line
    out, cur = [], b''
    for ch in line:
        b = ch.encode('utf-8')
        if len(cur) + len(b) > (75 if not out else 74):
            out.append(cur.decode('utf-8'))
            cur = b''
        cur += b
    out.append(cur.decode('utf-8'))
    return '\r\n '.join(out)


def build_vcard(rec):
    """A vCard 3.0 for one contractor. iOS reads 3.0 most reliably.

    First and last go in N so the phone sorts by last name; "goes by" is the
    NICKNAME, which iOS shows under the name and finds in search. A row with
    no person uses the company as the contact (X-ABShowAs:COMPANY). Trades
    go in TITLE, and trades plus the cities they work go in the note, so the
    phone's own search finds "wallpaper" or "Dayton".
    """
    first = (rec.get('first_name') or '').strip()
    last = (rec.get('last_name') or '').strip()
    if not (first or last):
        first, last = split_name(rec.get('contact_name'))
    nick = (rec.get('goes_by') or '').strip()
    company = (rec.get('company') or '').strip()
    lines = ['BEGIN:VCARD', 'VERSION:3.0']
    if first or last:
        lines.append(f'N:{_vescape(last)};{_vescape(first)};;;')
        lines.append(f'FN:{_vescape(" ".join(x for x in (first, last) if x))}')
    elif nick:
        lines.append(f'N:;{_vescape(nick)};;;')
        lines.append(f'FN:{_vescape(nick)}')
    else:
        lines.append('N:;;;;')
        lines.append(f'FN:{_vescape(company)}')
        lines.append('X-ABShowAs:COMPANY')
    if nick and (first or last) and nick.lower() not in (first.lower(), f'{first} {last}'.lower()):
        lines.append(f'NICKNAME:{_vescape(nick)}')
    if company:
        lines.append(f'ORG:{_vescape(company)}')
    trades = rec.get('trades') or []
    if trades:
        lines.append(f'TITLE:{_vescape(", ".join(trades))}')
    if rec.get('phone'):
        lines.append(f'TEL;TYPE=CELL,VOICE:{_vescape(rec["phone"])}')
    if rec.get('email'):
        lines.append(f'EMAIL;TYPE=INTERNET,WORK:{_vescape(rec["email"])}')
    note_bits = []
    if trades:
        note_bits.append('Trades: ' + ', '.join(trades))
    areas = list(rec.get('work_areas') or [])
    if areas:
        note_bits.append('Works in: ' + ', '.join(areas))
    if rec.get('based_in'):
        note_bits.append('Based in ' + rec['based_in'])
    note_bits.append('PPS trade partner list')
    lines.append(f'NOTE:{_vescape(". ".join(note_bits))}')
    lines.append('CATEGORIES:PPS Contractors')
    lines.append('END:VCARD')
    return '\r\n'.join(_fold(l) for l in lines) + '\r\n'


def vcard_filename(rec):
    base = (rec.get('contact_name') or rec.get('goes_by') or rec.get('company') or 'contact').strip()
    base = re.sub(r'[^A-Za-z0-9 ._-]+', '', base).strip() or 'contact'
    return base[:60] + '.vcf'


# ── vCard in ─────────────────────────────────────────────────────────────────

def _unfold(text):
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    return re.sub(r'\n[ \t]', '', text)


def _vunescape(s):
    return (s.replace('\\n', '\n').replace('\\N', '\n').replace('\\,', ',')
            .replace('\\;', ';').replace('\\\\', '\\'))


def _decode_qp(value):
    import quopri
    try:
        return quopri.decodestring(value.encode('latin-1', 'replace')).decode('utf-8', 'replace')
    except Exception:
        return value


def parse_vcards(data):
    """Contacts from a .vcf the way iPhone, Android and Outlook write them.

    Returns a list of dicts: contact_name, company, phone, email, notes.
    Handles folded lines, ``item1.TEL`` grouping, 2.1 quoted-printable, and
    skips PHOTO data. The first phone and email win; a phone marked CELL or
    preferred beats the rest.
    """
    if isinstance(data, bytes):
        text = data.decode('utf-8-sig', errors='replace')
    else:
        text = str(data or '')
    text = _unfold(text)
    # vCard 2.1 quoted-printable soft breaks end in '=' and continue unindented.
    text = re.sub(r'=\n', '', text)
    cards, cur = [], None
    for line in text.split('\n'):
        if not line.strip():
            continue
        if ':' not in line:
            continue
        left, value = line.split(':', 1)
        bits = left.split(';')
        prop = bits[0].split('.')[-1].upper()
        params = [b.upper() for b in bits[1:]]
        if prop == 'BEGIN' and value.strip().upper() == 'VCARD':
            cur = {'fn': '', 'n': '', 'given': '', 'family': '', 'nick': '', 'org': '',
                   'phones': [], 'emails': [], 'note': '', 'title': ''}
            continue
        if cur is None:
            continue
        if prop == 'END':
            cards.append(cur)
            cur = None
            continue
        if any('QUOTED-PRINTABLE' in p for p in params):
            value = _decode_qp(value)
        value = value.strip()
        if prop == 'FN':
            cur['fn'] = _vunescape(value)
        elif prop == 'N':
            fam, giv = (value.split(';') + ['', ''])[:2]
            cur['given'], cur['family'] = _vunescape(giv).strip(), _vunescape(fam).strip()
            cur['n'] = ' '.join(x for x in (cur['given'], cur['family']) if x).strip()
        elif prop == 'NICKNAME':
            cur['nick'] = _vunescape(value).split(',')[0].strip()
        elif prop == 'ORG':
            cur['org'] = ' '.join(_vunescape(p) for p in value.split(';') if p).strip()
        elif prop == 'TITLE':
            cur['title'] = _vunescape(value)
        elif prop == 'TEL':
            rank = 0 if any(k in p for p in params for k in ('CELL', 'PREF', 'MOBILE')) else 1
            cur['phones'].append((rank, value.replace('tel:', '')))
        elif prop == 'EMAIL':
            rank = 0 if any('PREF' in p for p in params) else 1
            cur['emails'].append((rank, value.replace('mailto:', '')))
        elif prop == 'NOTE':
            cur['note'] = _vunescape(value)

    out = []
    for c in cards:
        phones = [p for _, p in sorted(c['phones'], key=lambda x: x[0])]
        emails = [e for _, e in sorted(c['emails'], key=lambda x: x[0])]
        company = c['org']
        first, last = c['given'], c['family']
        if not (first or last):
            first, last = split_name(c['fn'])
        if company and ' '.join(x for x in (first, last) if x) == company:
            first = last = ''
        rec = clean_record({
            'first_name': first,
            'last_name': last,
            'goes_by': c['nick'],
            'company': company,
            'phone': phones[0] if phones else '',
            'email': emails[0] if emails else '',
            'notes': c['note'],
        })
        if not (has_identity(rec) or rec['phone'] or rec['email']):
            continue
        if not has_identity(rec):
            rec['goes_by'] = rec['email'] or rec['phone']
        out.append({k: rec[k] for k in VCARD_IN_FIELDS})
    return out


VCARD_IN_FIELDS = ('contact_name', 'first_name', 'last_name', 'goes_by', 'company',
                   'phone', 'email', 'notes')


# ── spreadsheet out ──────────────────────────────────────────────────────────

EXPORT_COLUMNS = (
    ('First name', 'first_name'),
    ('Last name', 'last_name'),
    ('Goes by', 'goes_by'),
    ('Company name', 'company'),
    ('Phone Number', 'phone'),
    ('email address', 'email'),
    ('Trade(s)', 'trades'),
    ('Based in', 'based_in'),
    ('Works in', 'work_areas'),
    ('willing to travel?', 'travel'),
    ('contacted?', 'contacted'),
    ('insurance and liability?', 'insured'),
    ('do we want to work with them?', 'fit'),
    ('in the system?', 'in_system'),
    ('Good for handyman jobs?', 'handyman'),
    ('Minimum pay?', 'min_pay'),
    ('Notes', 'notes'),
    ('Monday', 'monday_group'),
    ('Missing', 'missing'),
    ('Added by', 'created_by_name'),
)


def export_xlsx(rows):
    """The list as an .xlsx in the same column order as Nick and Harrison's
    sheet, so it can go straight back into that file."""
    import openpyxl
    from openpyxl.styles import Font, PatternFill
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Contractors'
    ws.append([h for h, _ in EXPORT_COLUMNS])
    for c in ws[1]:
        c.font = Font(bold=True, color='FFFFFF')
        c.fill = PatternFill('solid', fgColor='003A70')
    for r in rows:
        line = []
        for _, f in EXPORT_COLUMNS:
            v = r.get(f)
            if isinstance(v, (list, tuple)):
                v = ' / '.join(v)
            line.append(v if v not in (None, '') else '')
        ws.append(line)
        # openpyxl stores a string of the form "=..." as a formula. Notes and
        # names are text the team will open in Excel.
        for cell in ws[ws.max_row]:
            if isinstance(cell.value, str) and len(cell.value) > 1 and cell.value.startswith('='):
                cell.data_type = 's'
    widths = (14, 18, 14, 30, 15, 28, 34, 14, 24, 10, 10, 12, 12, 12, 12, 12, 40, 30, 18, 16)
    for i, w in enumerate(widths):
        ws.column_dimensions[openpyxl.utils.get_column_letter(i + 1)].width = w
    ws.freeze_panes = 'A2'
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ── database ─────────────────────────────────────────────────────────────────

COLUMNS = ('id', 'contact_name', 'first_name', 'last_name', 'goes_by', 'company',
           'phone', 'phone_digits', 'email', 'trades', 'based_in', 'work_areas', 'travel', 'contacted', 'insured', 'fit',
           'in_system', 'handyman', 'min_pay', 'notes', 'monday_item_id',
           'source', 'created_by', 'updated_by', 'created_at', 'updated_at',
           'archived', 'archived_by', 'archived_at')
WRITABLE = ('contact_name', 'first_name', 'last_name', 'goes_by', 'company', 'phone',
            'email', 'trades', 'based_in', 'work_areas',
            'travel', 'contacted', 'insured', 'fit', 'in_system', 'handyman',
            'min_pay', 'notes', 'monday_item_id')


def init_tables(cur):
    import db_ddl
    cur = db_ddl.checkpointed(cur)
    cur.execute('''
        CREATE TABLE IF NOT EXISTS contractors (
            id SERIAL PRIMARY KEY,
            contact_name TEXT NOT NULL DEFAULT '',
            company TEXT NOT NULL DEFAULT '',
            phone TEXT NOT NULL DEFAULT '',
            phone_digits TEXT NOT NULL DEFAULT '',
            email TEXT NOT NULL DEFAULT '',
            trades TEXT[] NOT NULL DEFAULT '{}',
            based_in TEXT NOT NULL DEFAULT '',
            travel TEXT NOT NULL DEFAULT '',
            contacted TEXT NOT NULL DEFAULT '',
            insured TEXT NOT NULL DEFAULT '',
            fit TEXT NOT NULL DEFAULT '',
            in_system TEXT NOT NULL DEFAULT '',
            handyman TEXT NOT NULL DEFAULT '',
            min_pay TEXT NOT NULL DEFAULT '',
            notes TEXT NOT NULL DEFAULT '',
            monday_item_id BIGINT,
            source TEXT NOT NULL DEFAULT 'hub',
            created_by TEXT,
            updated_by TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            archived BOOLEAN NOT NULL DEFAULT FALSE,
            archived_by TEXT,
            archived_at TIMESTAMPTZ
        )
    ''')
    cur.execute('CREATE INDEX IF NOT EXISTS contractors_phone_digits_idx ON contractors (phone_digits)')
    # Two overlapping imports both insert when the check is only in memory.
    # A removed row may keep the number; a live row may not share it.
    cur.execute(
        'CREATE UNIQUE INDEX IF NOT EXISTS contractors_live_phone_uidx '
        'ON contractors (phone_digits) '
        'WHERE NOT archived AND length(phone_digits) >= 10'
    )
    # 2026-12-04: first / last / goes by and the cities someone works in.
    for col, ddl in (('first_name', "TEXT NOT NULL DEFAULT ''"),
                     ('last_name', "TEXT NOT NULL DEFAULT ''"),
                     ('goes_by', "TEXT NOT NULL DEFAULT ''"),
                     ('work_areas', "TEXT[] NOT NULL DEFAULT '{}'")):
        cur.execute(f'ALTER TABLE contractors ADD COLUMN IF NOT EXISTS {col} {ddl}')
    # Rows saved before the split get first = first word, last = the rest,
    # once. Only rows with a name and neither part, so a name someone typed
    # into the two boxes is never redone.
    cur.execute(
        "UPDATE contractors SET "
        "first_name = split_part(btrim(contact_name), ' ', 1), "
        "last_name = btrim(substr(btrim(contact_name), length(split_part(btrim(contact_name), ' ', 1)) + 1)) "
        "WHERE first_name = '' AND last_name = '' AND btrim(contact_name) <> ''"
    )


def _row(cur_row):
    if isinstance(cur_row, dict):
        d = dict(cur_row)
    else:
        d = dict(zip(COLUMNS, cur_row))
    d['trades'] = list(d.get('trades') or [])
    d['work_areas'] = list(d.get('work_areas') or [])
    for k in ('created_at', 'updated_at', 'archived_at'):
        if d.get(k) is not None and hasattr(d[k], 'isoformat'):
            d[k] = d[k].isoformat()
    if d.get('monday_item_id') is not None:
        d['monday_item_id'] = str(d['monday_item_id'])
    return d


def list_contractors(conn, include_archived=False):
    cur = conn.cursor()
    cur.execute(
        f'SELECT {", ".join(COLUMNS)} FROM contractors '
        + ('' if include_archived else 'WHERE NOT archived ')
        + 'ORDER BY lower(coalesce(nullif(company, \'\'), contact_name)), id'
    )
    return [_row(r) for r in cur.fetchall()]


def get_contractor(conn, cid):
    cur = conn.cursor()
    cur.execute(f'SELECT {", ".join(COLUMNS)} FROM contractors WHERE id = %s', (cid,))
    r = cur.fetchone()
    return _row(r) if r else None


def create_contractor(conn, rec, user_key, source='hub'):
    """Insert one row. Caller commits. Returns the new row."""
    rec = {k: rec.get(k) for k in WRITABLE if k in rec}
    rec.setdefault('trades', [])
    fields = list(rec)
    values = [rec[f] for f in fields]
    cur = conn.cursor()
    cur.execute(
        f'''INSERT INTO contractors ({", ".join(fields)}, phone_digits, source, created_by, updated_by)
            VALUES ({", ".join(["%s"] * len(fields))}, %s, %s, %s, %s)
            RETURNING {", ".join(COLUMNS)}''',
        values + [phone_digits(rec.get('phone')), source, user_key, user_key])
    return _row(cur.fetchone())


def update_contractor(conn, cid, changes, user_key):
    """Apply ``changes`` (already cleaned, partial). Caller commits.
    Returns the row, or None if there is no such id."""
    changes = {k: v for k, v in changes.items() if k in WRITABLE}
    if not changes:
        return get_contractor(conn, cid)
    sets = [f'{k} = %s' for k in changes]
    vals = list(changes.values())
    if 'phone' in changes:
        sets.append('phone_digits = %s')
        vals.append(phone_digits(changes['phone']))
    sets += ['updated_by = %s', 'updated_at = NOW()']
    vals += [user_key, cid]
    cur = conn.cursor()
    cur.execute(
        f'UPDATE contractors SET {", ".join(sets)} WHERE id = %s RETURNING {", ".join(COLUMNS)}',
        vals)
    r = cur.fetchone()
    return _row(r) if r else None


def archive_contractor(conn, cid, user_key, archived=True):
    cur = conn.cursor()
    if archived:
        cur.execute(
            'UPDATE contractors SET archived = TRUE, archived_by = %s, archived_at = NOW(), '
            'updated_at = NOW() WHERE id = %s AND NOT archived RETURNING id', (user_key, cid))
    else:
        cur.execute(
            'UPDATE contractors SET archived = FALSE, archived_by = NULL, archived_at = NULL, '
            'updated_by = %s, updated_at = NOW() WHERE id = %s AND archived RETURNING id',
            (user_key, cid))
    return cur.fetchone() is not None


def _identity_key(rec):
    return ((rec.get('contact_name') or '').strip().lower(),
            (rec.get('company') or '').strip().lower())


def _prefer_live(current, candidate):
    """The row on screen wins over a removed row with the same phone or name."""
    if current is None or (current.get('archived') and not candidate.get('archived')):
        return candidate
    return current


def import_rows(conn, rows, user_key, source='import'):
    """Upsert parsed rows. Caller commits. Returns counts and per-row notes.

    Match: same phone digits (10+ digits), else exact name + company. A live
    row wins when a removed row shares that key. A blank cell never overwrites
    a value; trades from the sheet are merged into the row's trades, not
    swapped for them. Archived rows are matched (so a re-import does not
    resurrect a duplicate) but stay archived.
    """
    existing = list_contractors(conn, include_archived=True)
    by_phone, by_ident = {}, {}
    for r in existing:
        if len(r.get('phone_digits') or '') >= 10:
            key = r['phone_digits']
            by_phone[key] = _prefer_live(by_phone.get(key), r)
        ident = _identity_key(r)
        by_ident[ident] = _prefer_live(by_ident.get(ident), r)
    counts = {'created': 0, 'updated': 0, 'unchanged': 0}
    seen_new = {}
    for rec in rows:
        d = phone_digits(rec.get('phone'))
        match = by_phone.get(d) if len(d) >= 10 else None
        if match is None:
            match = by_ident.get(_identity_key(rec))
        if match is None:
            key = d if len(d) >= 10 else _identity_key(rec)
            if key in seen_new:  # same person twice in one file
                counts['unchanged'] += 1
                continue
            row = create_contractor(conn, rec, user_key, source=source)
            seen_new[key] = row
            if len(d) >= 10:
                by_phone[d] = row
            by_ident[_identity_key(row)] = row
            counts['created'] += 1
            continue
        changes = {}
        for f in WRITABLE:
            if f == 'monday_item_id':
                continue
            new = rec.get(f)
            if f in ('trades', 'work_areas'):
                merged = list(match.get(f) or [])
                for t in new or []:
                    if t not in merged:
                        merged.append(t)
                if merged != list(match.get(f) or []):
                    changes[f] = merged
                continue
            if f == 'contact_name':
                continue  # follows first / last below
            if new in (None, '') or new == match.get(f):
                continue
            changes[f] = new
        if 'first_name' in changes or 'last_name' in changes:
            first = changes.get('first_name', match.get('first_name') or '')
            last = changes.get('last_name', match.get('last_name') or '')
            changes['contact_name'] = ' '.join(x for x in (first, last) if x)
        if changes:
            row = update_contractor(conn, match['id'], changes, user_key)
            if d and len(d) >= 10:
                by_phone[d] = row
            counts['updated'] += 1
        else:
            counts['unchanged'] += 1
    return counts


# ── Monday Sub Info (read-only) ──────────────────────────────────────────────

_monday_cache = {'at': 0.0, 'items': None, 'error': None, 'fetched_at': None}


def monday_pulse_url(item_id, supplied=None):
    """A Monday https link may be kept. Any other url is rebuilt from the id."""
    from urllib.parse import urlparse
    item_id = re.sub(r'\D', '', str(item_id or ''))
    fallback = (
        f'https://purepropsolutions.monday.com/boards/{sub_info_board_id()}'
        f'/pulses/{item_id}'
    )
    url = str(supplied or '').strip()
    host = (urlparse(url).hostname or '').lower()
    if url.startswith('https://') and (host == 'monday.com' or host.endswith('.monday.com')):
        return url
    return fallback


def _col(item, cid):
    for cv in item.get('column_values') or []:
        if cv.get('id') == cid:
            return (cv.get('text') or '').strip()
    return ''


def _monday_names(item_name, common):
    """(first, last, goes_by, company) from a Sub Info item.

    The board keeps the business in the item name and "Sub Common Name" in a
    text column, but people fill both in loosely: "Walter" (what he goes by),
    "Kevin Castro" (the person), "J Aguilar Construction" (the business),
    and some items are named for the person ("Jack Costello"). Business words
    decide which is which; anything unclear stays where Monday had it.
    """
    item_name = (item_name or '').strip()
    common = (common or '').strip()
    first = last = goes_by = ''
    company = item_name
    if looks_like_person(common):
        first, last = split_name(common)
    elif common and len(common.split()) == 1 and not _BUSINESS_WORDS.search(common) \
            and not re.search(r'[\d&/@]', common):
        goes_by = common
    if looks_like_person(item_name):
        if not (first or last):
            first, last = split_name(item_name)
        company = common if (common and _BUSINESS_WORDS.search(common)) else ''
    return first, last, goes_by, company


def monday_rows_from_items(items, phone_column=None):
    """Raw Monday items → rows the page can show beside Hub rows."""
    out = []
    for it in items or []:
        group = ((it.get('group') or {}).get('title') or '').strip()
        email = _col(it, 'text_mkpnyckv')
        first, last, goes_by, company = _monday_names(it.get('name'), _col(it, 'text'))
        areas = normalize_places(_col(it, 'text11'))
        phone = _col(it, phone_column) if phone_column else ''
        row = {
            'monday_item_id': str(it.get('id') or ''),
            'company': clean_text('company', company),
            'first_name': clean_text('first_name', first),
            'last_name': clean_text('last_name', last),
            'goes_by': clean_text('goes_by', goes_by),
            'trades': normalize_trades(_col(it, 'dropdown_mkpn2fy0').split(',')),
            'work_areas': areas,
            'based_in': areas[0] if areas else '',
            'email': email.lower() if '@' in email else '',
            'phone': format_phone(phone) if phone_digits(phone) else '',
            'monday_group': group,
            'monday_name': clean_text('company', it.get('name')),
            'monday_url': monday_pulse_url(it.get('id'), it.get('url')),
        }
        row['contact_name'] = ' '.join(x for x in (row['first_name'], row['last_name']) if x)
        out.append(row)
    out.sort(key=lambda r: (r['company'] or r['contact_name'] or r['goes_by']).lower())
    return out


def find_phone_column(columns):
    """The id of a column titled like "Phone" on the board, or None.

    Sub Info's "Phone Number" column (id text4) was deleted on 2026-11-18.
    Looked up by title on every refresh rather than hard-coded, so restoring
    it from Monday's trash, or adding a new phone column, needs no code change,
    and asking Monday for a column that does not exist never happens.
    """
    for c in columns or []:
        title = (c.get('title') or '').lower()
        if 'phone' in title and c.get('type') in ('text', 'phone', 'long_text', 'long-text'):
            return c.get('id')
    return None


def merge_monday(row, mrow):
    """A Hub row linked to a Monday item, with its blanks filled from Monday.

    The Hub row wins wherever it has a value; Monday only fills gaps. So a
    phone typed in the Hub is never replaced, and a phone that appears on
    Monday later shows up without anyone retyping it.
    """
    if not mrow:
        return row
    out = dict(row)
    for f in ('first_name', 'last_name', 'goes_by', 'phone', 'email', 'based_in'):
        if not out.get(f) and mrow.get(f):
            out[f] = mrow[f]
    for f in ('trades', 'work_areas'):
        merged = list(out.get(f) or [])
        for t in mrow.get(f) or []:
            if t not in merged:
                merged.append(t)
        out[f] = merged
    if not out.get('contact_name'):
        out['contact_name'] = ' '.join(x for x in (out.get('first_name'), out.get('last_name')) if x)
    return out


def fetch_monday_rows(fetch_fn=None, now=None, force=False):
    """(rows, error, fetched_at). Cached five minutes; a failure is remembered
    for thirty seconds so a page load during a Monday outage does not wait on
    a timeout every time (the roster_client lesson, CLAUDE.md 2026-09-28).
    A failed fetch keeps serving the last good list, marked with the error.
    """
    now = time.time() if now is None else now
    c = _monday_cache
    ttl = MONDAY_FAILED_CACHE_SEC if c['error'] else MONDAY_CACHE_SEC
    if not force and c['at'] and now - c['at'] < ttl:
        return c['items'] or [], c['error'], c['fetched_at']
    if fetch_fn is None:
        import monday_client

        def fetch_fn():
            board = monday_client.describe_board(sub_info_board_id())
            phone_col = find_phone_column(board.get('columns'))
            cols = MONDAY_COLUMNS + ((phone_col,) if phone_col else ())
            items = monday_client.fetch_grouped_items(sub_info_board_id(), MONDAY_GROUPS, cols)
            return items, phone_col
    try:
        got = fetch_fn()
        items, phone_col = got if isinstance(got, tuple) else (got, None)
        items = monday_rows_from_items(items, phone_col)
        c.update(at=now, items=items, error=None, fetched_at=datetime.now(timezone.utc).isoformat())
    except Exception as e:
        print(f'contractors: Monday Sub Info fetch failed: {e}')
        c.update(at=now, error='Monday could not be reached, so subs already in Monday are not shown right now.')
    return c['items'] or [], c['error'], c['fetched_at']


def monday_group_by_item(monday_rows):
    return {r['monday_item_id']: r['monday_group'] for r in monday_rows}


# ── routes ───────────────────────────────────────────────────────────────────

def can_use(users, user_key):
    """Everyone on the roster, like /clients. Guests never: they are refused
    by the guest wall before this runs, and refused here too."""
    u = users.get(user_key) or {}
    return bool(u) and u.get('role') != 'guest'


def register_routes(app, get_db_fn, users, require_login):
    from flask import (jsonify, make_response, redirect, render_template,
                       request, session, url_for)
    from hub_usage import record_open, record_usage

    def _who():
        return session.get('user_key')

    def _display(key):
        return (users.get(key) or {}).get('display') or (key or '')

    def _decorate(rows, monday_rows):
        by_id = {m['monday_item_id']: m for m in monday_rows}
        out = []
        for r in rows:
            mid = r.get('monday_item_id')
            r = merge_monday(r, by_id.get(mid)) if mid else r
            r['created_by_name'] = _display(r.get('created_by'))
            r['updated_by_name'] = _display(r.get('updated_by'))
            # A linked item that is not in the shown groups (No Longer Active,
            # or Monday is down) still reads as linked rather than unlinked.
            r['monday_group'] = ((by_id.get(mid) or {}).get('monday_group') or 'In Monday') if mid else ''
            r['missing'] = missing_info(r)
            out.append(r)
        return out

    def _payload(include_monday=True, force=False):
        conn = get_db_fn()
        if not conn:
            return None
        try:
            rows = list_contractors(conn)
        finally:
            conn.close()
        monday, err, fetched = ([], None, None)
        if include_monday:
            monday, err, fetched = fetch_monday_rows(force=force)
        linked = {r['monday_item_id'] for r in rows if r.get('monday_item_id')}
        unlinked = []
        for m in monday:
            if m['monday_item_id'] not in linked:
                unlinked.append(dict(m, missing=missing_info(m)))
        return {
            'rows': _decorate(rows, monday),
            'monday': unlinked,
            'monday_all': [{'id': m['monday_item_id'], 'name': m['company'],
                            'group': m['monday_group']} for m in monday],
            'monday_error': err,
        }

    def _deny():
        return jsonify({'error': 'Not available on this login.'}), 403

    def _json_body():
        if not request.is_json:
            return None
        return request.get_json(silent=True) or {}

    @app.route('/contractors')
    @require_login
    def contractors_page():
        key = _who()
        if not can_use(users, key):
            return redirect(url_for('dashboard'))
        data = _payload()
        if data is None:
            data = {'rows': [], 'monday': [], 'monday_all': [],
                    'monday_error': None, 'db_error': True}
        try:
            record_open(get_db_fn, key, FEATURE)
        except Exception as e:
            print(f'contractors usage: {e}')
        return render_template(
            'contractors.html',
            data=data,
            choices={k: list(v) for k, v in CHOICES.items()},
            monday_board_url=f'https://purepropsolutions.monday.com/boards/{sub_info_board_id()}',
            user_display=_display(key),
        )

    @app.route('/api/contractors')
    @require_login
    def contractors_list_api():
        if not can_use(users, _who()):
            return _deny()
        data = _payload(force=request.args.get('refresh') == '1')
        if data is None:
            return jsonify({'error': 'The Hub database is not answering. Try again in a minute.'}), 503
        return jsonify(data)

    @app.route('/api/contractors', methods=['POST'])
    @require_login
    def contractors_create_api():
        key = _who()
        if not can_use(users, key):
            return _deny()
        body = _json_body()
        if body is None:
            return jsonify({'error': 'Expected JSON.'}), 400
        rec = clean_record(body)
        if not has_identity(rec):
            return jsonify({'error': 'Add a name or a company.'}), 400
        source = body.get('source') if body.get('source') in ('phone', 'monday') else 'hub'
        conn = get_db_fn()
        if not conn:
            return jsonify({'error': 'The Hub database is not answering. Try again in a minute.'}), 503
        try:
            row = create_contractor(conn, rec, key, source=source)
            conn.commit()
        except Exception as e:
            conn.rollback()
            print(f'contractors create: {e}')
            if 'contractors_live_phone_uidx' in str(e):
                return jsonify({'error': DUPLICATE_PHONE}), 409
            return jsonify({'error': 'Could not save. Try again.'}), 500
        finally:
            conn.close()
        record_usage(get_db_fn, key, FEATURE, 'add_contractor',
                     row.get('company') or row.get('contact_name'),
                     {'phone': 'from phone', 'monday': 'filled in a Monday sub'}.get(source, ''))
        return jsonify({'ok': True, 'row': _decorate([row], [])[0]})

    @app.route('/api/contractors/<int:cid>', methods=['POST'])
    @require_login
    def contractors_update_api(cid):
        key = _who()
        if not can_use(users, key):
            return _deny()
        body = _json_body()
        if body is None:
            return jsonify({'error': 'Expected JSON.'}), 400
        name_keys = ('first_name', 'last_name', 'contact_name', 'goes_by', 'company')
        if any(k in body for k in name_keys):
            conn = get_db_fn()
            if not conn:
                return jsonify({'error': 'The Hub database is not answering. Try again in a minute.'}), 503
            try:
                stored = get_contractor(conn, cid)
            finally:
                conn.close()
            if stored is None:
                return jsonify({'error': 'That contractor is gone.'}), 404
            # One name box edited: keep the other one as stored.
            if 'first_name' in body or 'last_name' in body:
                body = dict(body)
                body.setdefault('first_name', stored.get('first_name'))
                body.setdefault('last_name', stored.get('last_name'))
        changes = clean_record(body, partial=True)
        if any(k in changes for k in name_keys):
            conn = get_db_fn()
            if not conn:
                return jsonify({'error': 'The Hub database is not answering. Try again in a minute.'}), 503
            try:
                cur_row = get_contractor(conn, cid)
            finally:
                conn.close()
            if cur_row is None:
                return jsonify({'error': 'That contractor is gone.'}), 404
            merged = dict(cur_row, **changes)
            if not has_identity(merged):
                return jsonify({'error': 'Keep a name or a company.'}), 400
        conn = get_db_fn()
        if not conn:
            return jsonify({'error': 'The Hub database is not answering. Try again in a minute.'}), 503
        try:
            row = update_contractor(conn, cid, changes, key)
            conn.commit()
        except Exception as e:
            conn.rollback()
            print(f'contractors update: {e}')
            if 'contractors_live_phone_uidx' in str(e):
                return jsonify({'error': DUPLICATE_PHONE}), 409
            return jsonify({'error': 'Could not save. Try again.'}), 500
        finally:
            conn.close()
        if row is None:
            return jsonify({'error': 'That contractor is gone.'}), 404
        record_usage(get_db_fn, key, FEATURE, 'edit_contractor',
                     row.get('company') or row.get('contact_name'))
        monday, _, _ = fetch_monday_rows()
        return jsonify({'ok': True, 'row': _decorate([row], monday)[0]})

    @app.route('/api/contractors/<int:cid>/archive', methods=['POST'])
    @require_login
    def contractors_archive_api(cid):
        key = _who()
        if not can_use(users, key):
            return _deny()
        body = _json_body()
        if body is None:
            return jsonify({'error': 'Expected JSON.'}), 400
        restore = bool(body.get('restore'))
        conn = get_db_fn()
        if not conn:
            return jsonify({'error': 'The Hub database is not answering. Try again in a minute.'}), 503
        try:
            row = get_contractor(conn, cid)
            if row is None:
                return jsonify({'error': 'That contractor is gone.'}), 404
            changed = archive_contractor(conn, cid, key, archived=not restore)
            conn.commit()
        except Exception as e:
            conn.rollback()
            print(f'contractors archive: {e}')
            return jsonify({'error': 'Could not save. Try again.'}), 500
        finally:
            conn.close()
        if changed:
            record_usage(get_db_fn, key, FEATURE, 'restore_contractor' if restore else 'remove_contractor',
                         row.get('company') or row.get('contact_name'))
        return jsonify({'ok': True})

    @app.route('/api/contractors/import', methods=['POST'])
    @require_login
    def contractors_import_api():
        key = _who()
        if not can_use(users, key):
            return _deny()
        f = request.files.get('file')
        if not f:
            return jsonify({'error': 'Pick a spreadsheet first.'}), 400
        data = f.read(MAX_IMPORT_BYTES + 1)
        if len(data) > MAX_IMPORT_BYTES:
            return jsonify({'error': 'That file is over 2 MB. Save only the contractor tabs and try again.'}), 400
        try:
            rows, warnings = parse_sheet(data)
        except ValueError as e:
            return jsonify({'error': str(e)}), 400
        except Exception as e:
            print(f'contractors import parse: {e}')
            return jsonify({'error': 'Could not read that file. Use .xlsx or .csv.'}), 400
        if not rows:
            return jsonify({'error': 'No contractors found in that file.', 'warnings': warnings}), 400
        conn = get_db_fn()
        if not conn:
            return jsonify({'error': 'The Hub database is not answering. Try again in a minute.'}), 503
        try:
            counts = import_rows(conn, rows, key)
            conn.commit()
        except Exception as e:
            conn.rollback()
            print(f'contractors import: {e}')
            return jsonify({'error': 'Import failed; nothing was saved.'}), 500
        finally:
            conn.close()
        record_usage(get_db_fn, key, FEATURE, 'import', f.filename or 'spreadsheet',
                     f"{counts['created']} new · {counts['updated']} updated")
        return jsonify({'ok': True, 'counts': counts, 'warnings': warnings})

    @app.route('/api/contractors/read-contact', methods=['POST'])
    @require_login
    def contractors_read_vcard_api():
        """Reads a .vcf and hands the fields back. Saves nothing."""
        if not can_use(users, _who()):
            return _deny()
        f = request.files.get('file')
        if not f:
            return jsonify({'error': 'Pick a contact card first.'}), 400
        data = f.read(MAX_VCARD_BYTES + 1)
        if len(data) > MAX_VCARD_BYTES:
            return jsonify({'error': 'That file is too big for a contact card.'}), 400
        contacts = parse_vcards(data)
        if not contacts:
            return jsonify({'error': 'No contact found in that file. On iPhone: Contacts → the person → Share Contact → Save to Files.'}), 400
        return jsonify({'ok': True, 'contacts': contacts[:200]})

    @app.route('/api/contractors/bulk', methods=['POST'])
    @require_login
    def contractors_bulk_api():
        """Several contacts from one phone card file, added as they are."""
        key = _who()
        if not can_use(users, key):
            return _deny()
        body = _json_body()
        if body is None or not isinstance(body.get('contacts'), list):
            return jsonify({'error': 'Expected a list of contacts.'}), 400
        trades = body.get('trades')
        rows = []
        for c in body['contacts'][:200]:
            if not isinstance(c, dict):
                continue
            rec = clean_record(dict(c, trades=trades))
            if has_identity(rec):
                rows.append(rec)
        if not rows:
            return jsonify({'error': 'None of those contacts has a name.'}), 400
        conn = get_db_fn()
        if not conn:
            return jsonify({'error': 'The Hub database is not answering. Try again in a minute.'}), 503
        try:
            counts = import_rows(conn, rows, key, source='phone')
            conn.commit()
        except Exception as e:
            conn.rollback()
            print(f'contractors bulk: {e}')
            return jsonify({'error': 'Could not save. Nothing was added.'}), 500
        finally:
            conn.close()
        record_usage(get_db_fn, key, FEATURE, 'add_contractor',
                     f'{len(rows)} contacts', 'from phone')
        return jsonify({'ok': True, 'counts': counts})

    def _vcard_response(rec):
        resp = make_response(build_vcard(rec))
        resp.headers['Content-Type'] = 'text/vcard; charset=utf-8'
        # inline, not attachment: iOS Safari shows the contact card with
        # "Create New Contact" for an inline vCard and only offers a file
        # download for an attachment.
        resp.headers['Content-Disposition'] = f'inline; filename="{vcard_filename(rec)}"'
        resp.headers['Cache-Control'] = 'private, no-store'
        return resp

    @app.route('/contractors/<int:cid>/contact.vcf')
    @require_login
    def contractors_vcard(cid):
        key = _who()
        if not can_use(users, key):
            return redirect(url_for('dashboard'))
        conn = get_db_fn()
        if not conn:
            return 'The Hub database is not answering. Try again in a minute.', 503
        try:
            row = get_contractor(conn, cid)
        finally:
            conn.close()
        if row is None:
            return 'Not found', 404
        if row.get('monday_item_id'):
            mrows, _, _ = fetch_monday_rows()
            row = merge_monday(row, next(
                (m for m in mrows if m['monday_item_id'] == row['monday_item_id']), None))
        record_usage(get_db_fn, key, FEATURE, 'save_to_phone',
                     row.get('company') or row.get('contact_name'))
        return _vcard_response(row)

    @app.route('/contractors/monday/<item_id>/contact.vcf')
    @require_login
    def contractors_monday_vcard(item_id):
        key = _who()
        if not can_use(users, key):
            return redirect(url_for('dashboard'))
        rows, _, _ = fetch_monday_rows()
        row = next((r for r in rows if r['monday_item_id'] == str(item_id)), None)
        if row is None:
            return 'Not found', 404
        record_usage(get_db_fn, key, FEATURE, 'save_to_phone', row['company'], 'Monday')
        return _vcard_response(row)

    @app.route('/contractors/contacts.vcf')
    @require_login
    def contractors_vcards_bulk():
        """Several contacts in one card file: "Save all to iPhone".

        ``?ids=1,2&monday=123,456`` — the rows on screen when the button was
        pressed. iOS opens the file with "Add All N Contacts". Only contacts
        with a phone or an email are written; a card with neither adds nothing
        to a phone but a name.
        """
        key = _who()
        if not can_use(users, key):
            return redirect(url_for('dashboard'))

        def _ids(arg):
            return [x for x in re.split(r'[,\s]+', request.args.get(arg, '')) if x.isdigit()][:MAX_BULK_VCARDS]

        want_hub = {int(x) for x in _ids('ids')}
        want_monday = set(_ids('monday'))
        data = _payload()
        if data is None:
            return 'The Hub database is not answering. Try again in a minute.', 503
        picked = [r for r in data['rows'] if r['id'] in want_hub]
        picked += [m for m in data['monday'] if m['monday_item_id'] in want_monday]
        picked = [r for r in picked if r.get('phone') or r.get('email')][:MAX_BULK_VCARDS]
        if not picked:
            return 'None of those have a phone or email to save.', 404
        record_usage(get_db_fn, key, FEATURE, 'save_to_phone',
                     '1 contact' if len(picked) == 1 else f'{len(picked)} contacts', 'all shown')
        resp = make_response(''.join(build_vcard(r) for r in picked))
        resp.headers['Content-Type'] = 'text/vcard; charset=utf-8'
        resp.headers['Content-Disposition'] = 'inline; filename="PPS Contractors.vcf"'
        resp.headers['Cache-Control'] = 'private, no-store'
        return resp

    @app.route('/contractors/export.xlsx')
    @require_login
    def contractors_export():
        key = _who()
        if not can_use(users, key):
            return redirect(url_for('dashboard'))
        data = _payload()
        if data is None:
            return 'The Hub database is not answering. Try again in a minute.', 503
        # Everyone on the page in one sheet (2026-12-04, Thomas: "export with
        # the same features"): the Hub list, then the Monday subs not linked
        # to a Hub row, each with what it is still missing.
        rows = list(data['rows']) + [dict(m, created_by_name='Monday') for m in data['monday']]
        body = export_xlsx(rows)
        n = len(rows)
        # The nightly digest is the record of who took the list. The count is
        # every row in the file (not the on-screen filter, not removed rows),
        # and the file includes phone numbers.
        record_usage(
            get_db_fn, key, FEATURE, 'download_sheet',
            '1 person' if n == 1 else f'{n} people',
            'Hub list and Monday subs, phone numbers included',
        )
        resp = make_response(body)
        resp.headers['Content-Type'] = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        import hub_time
        stamp = hub_time.fmt(hub_time.now(), '%Y-%m-%d') or 'list'  # Eastern date
        resp.headers['Content-Disposition'] = f'attachment; filename="PPS Contractors {stamp}.xlsx"'
        return resp
