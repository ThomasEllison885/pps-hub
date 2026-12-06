"""Read supplier receipt PDFs into purchase lines. No database, no network.

Thomas, 2026-12-04. The Hub's material pricing work (``materials.py``) reads
the receipts@purepropsolutions.com mailbox. Two kinds of PDF land there:

* **Sherwin-Williams "Daily Invoices"** — one PDF per day per account, holding
  one or more charge invoices. Each invoice has its own ``PO#``, store, date
  and a table of SALES NUMBER / SIZE / PRODUCT / DESCRIPTION / QTY / PRICE /
  VALUE, with ``DISCOUNT (% 15.00)`` and ``Color:`` lines under an item.
* **Home Depot e-receipts** — "Hi Thomas, your Home Depot receipt for # …".
  One order per PDF: Order #, Store #, ``PO / Job Name``, numbered item rows
  with Model # / SKU # / Unit Price / Qty / Subtotal.

Both are text PDFs, so this reads the text layer (``pdftotext -layout``,
poppler is in the Aptfile; pypdf's layout mode is the fallback). There is no
OCR here and there should not be: a photo of a receipt is not what these
suppliers send.

What was decided, so the next change does not relitigate it:

- **A line's unit price paid is ``line total / qty``** when both are there,
  not the printed unit price. Home Depot prints the list price struck through
  and the discounted price under it, and pdftotext does not keep the strike,
  so the printed price can be either. The line total is never ambiguous.
  Sherwin prints a ``DISCOUNT`` line under the item; the line total here is
  VALUE plus that (negative) discount, so a 15% sundries discount lands in
  the price we compare.
- **Monthly statements are skipped.** They repeat invoices we already have.
- **The item key is supplier + its own item number.** Sherwin: the SALES
  NUMBER (``6512-36747``), which is per product and size and the same at
  every store. Home Depot: the SKU, plus the model when the SKU is the shared
  special-order SKU (every Merchants Metals fence part on a quote carries
  SKU 1001266520; the model number is what tells them apart).
- **Nothing here decides which job a purchase belongs to.** It only reports
  the PO as printed (``po_raw``) and a normalized form (``po_norm``).
"""
from __future__ import annotations

import re
import shutil
import subprocess
from decimal import Decimal, InvalidOperation

SUPPLIER_SW = 'Sherwin-Williams'
SUPPLIER_HD = 'Home Depot'

KIND_INVOICE = 'invoice'
KIND_RECEIPT = 'receipt'
KIND_STATEMENT = 'statement'
KIND_UNKNOWN = 'unknown'

# Home Depot uses one SKU for a whole special-order vendor's catalogue.
HD_SHARED_SKUS = frozenset({'1001266520', '1001547020', '1014482672'})

_MONEY_RE = re.compile(r'-?\$?\s*[\d,]+\.\d{2}')
_PO_NORM_RE = re.compile(r'[^A-Z0-9]')


# ── Text extraction ─────────────────────────────────────────────────────────


def pdf_text(data):
    """The PDF's text with columns kept apart, or '' if it has none."""
    if not data:
        return ''
    exe = shutil.which('pdftotext')
    if exe:
        try:
            out = subprocess.run(
                [exe, '-layout', '-q', '-', '-'],
                input=data, capture_output=True, timeout=60, check=False,
            )
            text = out.stdout.decode('utf-8', errors='replace')
            if text.strip():
                return text
        except Exception as exc:
            print(f'receipts_parse: pdftotext failed: {type(exc).__name__}')
    try:
        import io
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(data))
        pages = []
        for page in reader.pages:
            try:
                pages.append(page.extract_text(extraction_mode='layout') or '')
            except TypeError:
                pages.append(page.extract_text() or '')
        return '\n\f'.join(pages)
    except Exception as exc:
        print(f'receipts_parse: pypdf failed: {type(exc).__name__}')
        return ''


# ── Small helpers ───────────────────────────────────────────────────────────


def money(value):
    """'$1,175.88' -> Decimal('1175.88'); None when it is not money."""
    if value is None:
        return None
    s = str(value).replace('$', '').replace(',', '').replace(' ', '').strip()
    if not s:
        return None
    try:
        return Decimal(s).quantize(Decimal('0.01'))
    except (InvalidOperation, ValueError):
        return None


def quantity(value):
    try:
        q = Decimal(str(value).replace(',', '').strip())
    except (InvalidOperation, ValueError):
        return None
    return q


def unit_paid(line_total, qty, printed=None):
    """Line total over quantity, to the cent. Falls back to the printed price."""
    if line_total is not None and qty not in (None, 0):
        try:
            return (Decimal(line_total) / Decimal(qty)).quantize(Decimal('0.0001'))
        except (InvalidOperation, ZeroDivisionError):
            pass
    return printed


def normalize_po(raw):
    """'AP26448 DAYTON' -> 'AP26448DAYTON'; 'PO 503028' -> '503028'.

    Upper case, letters and digits only. A leading ``PO`` / ``PO#`` that
    someone typed into a PO field is dropped, since it carries nothing.
    """
    s = (raw or '').upper().strip()
    s = re.sub(r'^(P\.?O\.?\s*#?\s*:?\s*)', '', s)
    return _PO_NORM_RE.sub('', s)


def _date_us(text):
    """'12/03/2026' or '7/17/2026' -> '2026-12-03'."""
    m = re.search(r'(\d{1,2})/(\d{1,2})/(\d{4})', text or '')
    if not m:
        return None
    mo, d, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if not (1 <= mo <= 12 and 1 <= d <= 31):
        return None
    return f'{y:04d}-{mo:02d}-{d:02d}'


def detect_supplier(text, sender=''):
    t = text or ''
    s = (sender or '').lower()
    if 'THE SHERWIN-WILLIAMS CO.' in t or 'sherwin-williams.com' in t.lower() and 'INVOICE' in t:
        return SUPPLIER_SW
    if 'sherwin' in s:
        return SUPPLIER_SW
    if re.search(r'Customer Receipt|Pro Xtra|The Home Depot', t) and re.search(r'Order #', t):
        return SUPPLIER_HD
    if 'homedepot' in s:
        return SUPPLIER_HD
    return None


def parse(text, sender=''):
    """Every document in one PDF's text: a list of dicts (see the parsers)."""
    supplier = detect_supplier(text, sender)
    if supplier == SUPPLIER_SW:
        return parse_sherwin(text)
    if supplier == SUPPLIER_HD:
        return parse_home_depot(text)
    return []


# ── Sherwin-Williams Daily Invoices ─────────────────────────────────────────

# A product row ends in QTY  PRICE  VALUE. Everything before that is the
# sales number, size, product and description in columns of 2+ spaces.
_SW_ROW_RE = re.compile(
    r'^(?P<lead>.*?\S)\s{2,}(?P<qty>-?\d+)\s+(?P<price>-?[\d,]+\.\d{2})\s+(?P<value>-?[\d,]+\.\d{2})\s*$'
)
# "DISCOUNT (% 15.00)   -7.50" and "DISCOUNT ($)   -574.60" (a pricing
# accommodation). On a credit invoice the discount prints positive.
_SW_DISCOUNT_RE = re.compile(
    r'DISCOUNT\s*\((?:%\s*(?P<pct>[\d.]+)|(?P<usd>\$))\)\s+(?P<amt>-?[\d,]+\.\d{2})')
# How a line was priced. SW prints a percent discount for a sale or promo
# ("DISCOUNT (% 15.00)") and a dollar discount for job or PRC (price record
# card) pricing ("DISCOUNT ($)" then "Pricing Accommodation").
PRICE_LIST = 'list'
PRICE_SALE = 'sale'
PRICE_SPECIAL = 'special'
_SW_SIZE_RE = re.compile(r'^(EACH|\d+(?:\.\d+)?\s*(?:GAL|GL|QT|QUART|PINT|OZ|LB|IN|INCH|FT))$', re.I)
_SW_SALES_RE = re.compile(r'^\d{2,5}-\d{3,6}$')


def _sw_invoices(text):
    """Split a Daily Invoices PDF into one text block per invoice.

    Each page repeats the invoice header, so a two-page invoice comes out as
    two blocks with the same number. Those are joined back into one, header
    once, item rows from both pages.
    """
    parts = re.split(r'(?=THE SHERWIN-WILLIAMS CO\.)', text)
    blocks = []
    by_number = {}
    for p in parts:
        m = re.search(r'No\.\s+(\d{8,})', p)
        if not m:
            continue
        num = m.group(1)
        if num in by_number:
            i = by_number[num]
            extra = p.split('VALUE', 1)[1] if 'VALUE' in p else ''
            head, sep, tail = blocks[i].partition('SUBTOTAL BEFORE TAX')
            if sep:
                # Item rows of the next page go before the totals.
                rows = extra.split('SUBTOTAL BEFORE TAX', 1)
                blocks[i] = head + rows[0] + sep + (rows[1] if len(rows) > 1 else tail)
            else:
                blocks[i] = blocks[i] + '\n' + extra
            continue
        by_number[num] = len(blocks)
        blocks.append(p)
    return blocks


def _sw_row(lead):
    """Columns of the lead part of a product row."""
    cols = [c for c in re.split(r'\s{2,}', lead.strip()) if c]
    sales_no = size = product = ''
    if cols and _SW_SALES_RE.match(cols[0]):
        sales_no = cols.pop(0)
    if cols and _SW_SIZE_RE.match(cols[0]):
        size = cols.pop(0).upper()
    # Sundries rows put a size word ("9 INCH") then a long product code.
    if len(cols) >= 2 and re.fullmatch(r'[A-Z0-9-]{4,}', cols[0]) and not cols[0].isalpha():
        product = cols.pop(0)
    desc = ' '.join(cols).strip()
    # "9 INCH 144602094 9 MARATHON 3/ 6504-90402": a sales number at the end.
    m = re.search(r'\s(\d{3,5}-\d{3,6})$', desc)
    if m and not sales_no:
        sales_no = m.group(1)
        desc = desc[: m.start()].strip()
    return sales_no, size, product, desc


def parse_sherwin(text):
    if 'STATEMENT' in (text or '')[:3000].upper() and 'INVOICE' not in (text or '')[:3000]:
        return [{'supplier': SUPPLIER_SW, 'kind': KIND_STATEMENT, 'lines': []}]
    docs = []
    for block in _sw_invoices(text or ''):
        doc = {
            'supplier': SUPPLIER_SW,
            'kind': KIND_INVOICE,
            'doc_number': '',
            'doc_date': None,
            'store_number': '',
            'store_location': '',
            'account': '',
            'po_raw': '',
            'po_norm': '',
            'subtotal': None,
            'tax': None,
            'total': None,
            'lines': [],
            'notes': [],
            'price_book': '',
        }
        m = re.search(r'No\.\s+(\d{8,})', block)
        doc['doc_number'] = m.group(1) if m else ''
        m = re.search(r'DATE:\s*(\d{1,2}/\d{1,2}/\d{4})', block)
        doc['doc_date'] = _date_us(m.group(1)) if m else None
        m = re.search(r'Store\s+(\d+)', block)
        doc['store_number'] = m.group(1) if m else ''
        m = re.search(r'THE SHERWIN-WILLIAMS CO\.\s*\n\s*(.+?)\s*\n\s*(.+?)\s*\n', block)
        if m:
            city = re.sub(r'\s+\d{5}(\s+\d{4})?$', '', m.group(2).strip())
            doc['store_location'] = f'{m.group(1).strip()}, {city}'
        m = re.search(r'ACCOUNT:\s*([\d-]+)', block)
        doc['account'] = m.group(1) if m else ''
        # "JOB 1 PPS - CINCINNATI-DAYTON": the SW job on the account. Prices
        # are set per account and job, so this is the price book a line is
        # compared within.
        m = re.search(r'^\s*JOB\s+(\d+)\s+(\S.*?)\s*$', block.split('SALES NUMBER', 1)[0], re.M)
        doc['sw_job'] = f'{m.group(1)} {m.group(2)}' if m else ''
        doc['price_book'] = f"SW {doc['account']} job {m.group(1)}" if m else f"SW {doc['account']}"
        m = re.search(r'PO#\s*(.+)', block)
        if m:
            doc['po_raw'] = re.sub(r'\s{2,}.*$', '', m.group(1).strip())
            doc['po_norm'] = normalize_po(doc['po_raw'])
        m = re.search(r'SUBTOTAL BEFORE TAX\s+(-?[\d,]+\.\d{2})', block)
        doc['subtotal'] = money(m.group(1)) if m else None
        m = re.search(r'SALES TAX[^\n]*?\s(-?[\d,]+\.\d{2})\s*$', block, re.M)
        doc['tax'] = money(m.group(1)) if m else None
        m = re.search(r'CHARGE(?:\s+CREDIT)?\s+\$?\s*(-?[\d,]+\.\d{2})', block)
        doc['total'] = money(m.group(1)) if m else None
        # A credit memo ("CHARGE CREDIT", negative quantities) reverses an
        # earlier invoice. Its lines stay negative so totals net out.
        if re.search(r'CHARGE\s+CREDIT|^\s*CREDIT\s*$', block, re.M):
            doc['kind'] = 'credit'
            m = re.search(r'REASON:\s*(.+)', block)
            if m:
                doc['notes'].append(f'Credit: {m.group(1).strip()}')

        body = block.split('VALUE', 1)[1] if 'VALUE' in block else ''
        body = body.split('SUBTOTAL BEFORE TAX', 1)[0]
        last = None
        for line in body.split('\n'):
            if not line.strip() or line.strip() == '.':
                continue
            dm = _SW_DISCOUNT_RE.search(line)
            if dm and last is not None:
                d = money(dm.group('amt'))
                last['discount'] = (last['discount'] or Decimal('0')) + d if d is not None else last['discount']
                if dm.group('usd'):
                    last['price_type'] = PRICE_SPECIAL
                elif last['price_type'] != PRICE_SPECIAL:
                    last['price_type'] = PRICE_SALE
                    last['discount_pct'] = money(dm.group('pct'))
                continue
            cm = re.search(r'Color:\s*(.+)', line)
            if cm and last is not None:
                last['color'] = cm.group(1).strip()
                continue
            if re.search(r'MFG NBR:|Location:|Sher-Color|CCE\*|^\s+[A-Z]\d\s', line):
                continue
            rm = _SW_ROW_RE.match(line)
            if not rm:
                continue
            sales_no, size, product, desc = _sw_row(rm.group('lead'))
            qty = quantity(rm.group('qty'))
            last = {
                'sku': sales_no,
                'model': product,
                'description': desc,
                'size': size,
                'color': '',
                'qty': qty,
                'unit_list': money(rm.group('price')),
                'value': money(rm.group('value')),
                'discount': None,
                'price_type': PRICE_LIST,
                'discount_pct': None,
            }
            doc['lines'].append(last)
        for ln in doc['lines']:
            total = ln['value']
            if total is not None and ln['discount'] is not None:
                total = total + ln['discount']
            ln['line_total'] = total
            # A credit prints a positive quantity and negative prices. Turn
            # that into a negative quantity at a positive price, so "what we
            # paid per unit" means the same thing on every line.
            if total is not None and total < 0 and ln['qty'] is not None and ln['qty'] > 0:
                ln['qty'] = -ln['qty']
            if ln['unit_list'] is not None and ln['unit_list'] < 0:
                ln['unit_list'] = -ln['unit_list']
            ln['unit_paid'] = unit_paid(total, ln['qty'], ln['unit_list'])
            ln['item_key'] = sherwin_item_key(ln)
            del ln['value']
        _check_total(doc)
        docs.append(doc)
    return docs


def sherwin_item_key(line):
    if line.get('sku'):
        return f"SW:{line['sku']}"
    if line.get('model'):
        return f"SW:{line['model']}"
    return 'SW:' + re.sub(r'[^A-Z0-9]+', '-', (line.get('description') or '').upper()).strip('-')


# ── Home Depot e-receipts ───────────────────────────────────────────────────

# 01   EX 2X9GAX60 KK BK   57710045   1001266520   $219.99 / each   1   $219.99
_HD_ROW_RE = re.compile(
    r'^\s*(?P<n>\d{2})\s+(?P<desc>.+?)\s{2,}(?P<model>\S+)\s{2,}(?P<sku>\d{5,})\s+'
    r'(?P<price>\$[\d,]+\.\d{2})\s*/\s*(?P<unit>\w+)\s+(?P<qty>\d+(?:\.\d+)?)\s+(?P<sub>-?\$[\d,]+\.\d{2})\s*$'
)
# Rows where the struck list price sits on the row and the paid price on the
# next line, or the price columns are missing (pdftotext drops a cell).
_HD_ROW_LOOSE_RE = re.compile(
    r'^\s*(?P<n>\d{2})\s+(?P<desc>.+?)\s{2,}(?P<model>\S+)\s{2,}(?P<sku>\d{5,})\b(?P<rest>.*)$'
)


def parse_home_depot(text):
    t = text or ''
    kind = KIND_RECEIPT if re.search(r'Customer Receipt|Order Receipt|Receipt #', t) else KIND_UNKNOWN
    if re.search(r'Customer Quote', t) and not re.search(r'Customer Receipt', t):
        kind = 'quote'
    doc = {
        'supplier': SUPPLIER_HD,
        'kind': kind,
        'doc_number': '',
        'doc_date': None,
        'store_number': '',
        'store_location': '',
        'account': '',
        'po_raw': '',
        'po_norm': '',
        'subtotal': None,
        'tax': None,
        'total': None,
        'lines': [],
        'notes': [],
    }
    m = re.search(r'Order\s*#\s*([A-Z0-9-]+)', t)
    doc['doc_number'] = m.group(1) if m else ''
    m = re.search(r'Receipt\s*#\s*([\d ]{6,})', t)
    if m:
        doc['notes'].append(f'Receipt # {m.group(1).strip()}')
    doc['doc_date'] = _date_us(t[:1500])
    m = re.search(r'Store\s*#\s*(\d+)', t)
    doc['store_number'] = m.group(1) if m else ''
    m = re.search(r'Location\s+(.+?)\s*$', t, re.M)
    doc['store_location'] = m.group(1).strip() if m else ''
    m = re.search(r'PO\s*/\s*Job Name\s+(.+?)\s*$', t, re.M)
    if m:
        po = m.group(1).strip()
        # A long job name wraps onto the next line in the right column.
        nxt = t[m.end():].split('\n', 2)
        if len(nxt) > 1:
            cont = nxt[1].strip()
            if cont and len(cont) < 40 and re.fullmatch(r'[A-Za-z0-9 #/&.,\'-]+', cont) \
                    and not re.search(r'Delivery|Will Call|Carryout|Runner|Customer|Pickup', cont):
                po = f'{po} {cont}'
        doc['po_raw'] = po
        doc['po_norm'] = normalize_po(po)
    m = re.search(r'Subtotal\s+(-?\$[\d,]+\.\d{2})', t)
    doc['subtotal'] = money(m.group(1)) if m else None
    m = re.search(r'Discounts\s+(-?\$[\d,]+\.\d{2})', t)
    doc['discounts'] = money(m.group(1)) if m else None
    m = re.search(r'Sales Tax\s+(-?\$[\d,]+\.\d{2})', t)
    doc['tax'] = money(m.group(1)) if m else None
    m = re.search(r'(?:Order|Quote) Total\s+(-?\$[\d,]+\.\d{2})', t)
    doc['total'] = money(m.group(1)) if m else None

    lines = t.split('\n')
    current = None
    for raw in lines:
        if re.search(r'Subtotal\s+-?\$|RETURN POLICY|Pro Xtra', raw):
            current = None
            if 'Subtotal' in raw:
                break
            continue
        rm = _HD_ROW_RE.match(raw)
        if rm:
            qty = quantity(rm.group('qty'))
            sub = money(rm.group('sub'))
            printed = money(rm.group('price'))
            current = _hd_line(rm.group('desc'), rm.group('model'), rm.group('sku'),
                               qty, sub, printed, rm.group('unit'))
            doc['lines'].append(current)
            continue
        lm = _HD_ROW_LOOSE_RE.match(raw)
        if lm:
            rest = lm.group('rest')
            amounts = _MONEY_RE.findall(rest)
            qm = re.search(r'/\s*\w+\s+(\d+(?:\.\d+)?)\s+-?\$', rest)
            qty = quantity(qm.group(1)) if qm else None
            sub = money(amounts[-1]) if amounts else None
            printed = money(amounts[0]) if len(amounts) >= 2 else None
            current = _hd_line(lm.group('desc'), lm.group('model'), lm.group('sku'),
                               qty, sub, printed, 'each')
            doc['lines'].append(current)
            continue
        if current is None:
            continue
        s = raw.strip()
        if not s:
            continue
        # The paid price under a struck list price: "$219.99 / each".
        pm = re.fullmatch(r'(\$[\d,]+\.\d{2})\s*/\s*\w+', s)
        if pm:
            paid = money(pm.group(1))
            if current['unit_list'] is None or (paid is not None and paid < current['unit_list']):
                current['unit_list'] = current['unit_list'] or paid
            continue
        if re.match(r'DISCOUNT|SPECIAL BUY|NOT VALID', s, re.I):
            # "$21.78 OFF EACH" is the discount on this item. SPECIAL BUY is a
            # one-time deal. A plain discount may be the Pro account price,
            # which only counts as the next price once it shows up again.
            dm = re.search(r'\$([\d,]+\.\d{2})\s+OFF\s+EACH', s, re.I)
            if dm and current is not None:
                current['discount_each'] = money(dm.group(1))
                if current.get('price_type') != PRICE_SPECIAL:
                    current['price_type'] = PRICE_SALE
            if current is not None and re.search(r'SPECIAL\s+BUY', s, re.I):
                current['price_type'] = PRICE_SPECIAL
            continue
        # Description that wrapped: plain words in the description column.
        if not _MONEY_RE.search(s) and len(s) < 90 and raw.startswith(' ' * 3):
            if not re.match(r'(Merchants Metals|Special Order|Regular Products|Model #)', s):
                current['description'] = f"{current['description']} {s}".strip()
    for ln in doc['lines']:
        each = ln.pop('discount_each', None)
        qty = ln.get('qty')
        lst = ln.get('unit_list')
        if each is not None and qty:
            gross = (each * abs(qty)).quantize(Decimal('0.01'))
            ln['discount'] = -gross
            if lst:
                ln['discount_pct'] = (each / lst * Decimal('100')).quantize(Decimal('0.01'))
            # The row subtotal is sometimes the shelf total, with the paid
            # price printed underneath. When it still equals list times qty,
            # the discount has not been taken out of the line yet.
            if ln.get('line_total') is not None and lst is not None:
                list_ext = (lst * abs(qty)).quantize(Decimal('0.01'))
                if ln['line_total'] == list_ext:
                    ln['line_total'] = (ln['line_total'] - gross).quantize(Decimal('0.01'))
        ln.setdefault('price_type', PRICE_LIST)
        ln.setdefault('discount', None)
        ln.setdefault('discount_pct', None)
        ln['unit_paid'] = unit_paid(ln['line_total'], ln['qty'], ln['unit_list'])
        ln['item_key'] = home_depot_item_key(ln)
    # The ticket "Discounts" line is the same money as the per-item discounts.
    # When the ticket line is missing, use the item discounts so the total
    # check does not call a special a mismatch.
    if doc.get('discounts') is None:
        line_disc = sum((ln.get('discount') or Decimal('0')) for ln in doc['lines'])
        if line_disc:
            doc['discounts'] = line_disc
    _check_total(doc)
    return [doc]


def _hd_line(desc, model, sku, qty, sub, printed, unit):
    model = '' if (model or '').upper() in ('N/A', 'NA', '-') else model
    return {
        'sku': sku,
        'model': model,
        'description': re.sub(r'\s+', ' ', desc or '').strip(),
        'size': '' if (unit or 'each') == 'each' else unit,
        'color': '',
        'qty': qty,
        'unit_list': printed,
        'line_total': sub,
        'discount': None,
    }


def home_depot_item_key(line):
    sku = line.get('sku') or ''
    model = line.get('model') or ''
    if sku in HD_SHARED_SKUS and model:
        return f'HD:{sku}:{model}'
    if sku:
        return f'HD:{sku}'
    return 'HD:' + re.sub(r'[^A-Z0-9]+', '-', (line.get('description') or '').upper()).strip('-')


# ── A sanity check every document gets ─────────────────────────────────────


def _check_total(doc):
    """Note it when the lines don't add up to the printed subtotal.

    Not an error: a page the PDF cut, or a fee row this parser does not read,
    both show here. The Materials page shows the note beside the document.
    """
    lines_sum = sum((ln['line_total'] or Decimal('0')) for ln in doc['lines'])
    doc['lines_total'] = lines_sum
    sub = doc.get('subtotal')
    if sub is None or not doc['lines']:
        if not doc['lines'] and doc['kind'] in (KIND_INVOICE, KIND_RECEIPT, 'credit'):
            doc['notes'].append('No item lines were read from this document.')
        return
    # Home Depot prints the subtotal before its discounts.
    target = sub
    if doc['supplier'] == SUPPLIER_HD:
        disc = doc.get('discounts')
        if disc:
            target = sub + disc
    if abs(lines_sum - target) > Decimal('0.05') and abs(lines_sum - sub) > Decimal('0.05'):
        doc['notes'].append(
            f'Item lines add up to ${lines_sum:,.2f}; the document says ${sub:,.2f}.'
        )
