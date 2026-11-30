"""Live company roster — one source of truth for who appears on new work.

Hub ``USERS`` is the only list that may grant a login or a dropdown slot.
History tables keep whatever ``generated_by`` they already have, including
departed people. Do not rewrite those rows.

See ``docs/ROSTER.md``.
"""

from __future__ import annotations

ALLOWED_ROLES = frozenset({'admin', 'consultant', 'pm', 'office_manager', 'guest'})
REQUIRED_FIELDS = ('display', 'role', 'tier', 'title', 'email')
# Dropped from USERS. Keep generating this SQL for hub_users cleanup.
# History logs are left alone.
RETIRED_USER_KEYS = ('admin', 'derek_kidney', 'tony_cumella', 'rachel_farler')
# Off the nightly digest and the Monday ranking. History rows stay.
# Derek stays on those reports so old work is still readable. Tony does
# not: Thomas, 2026-11-09. 'tony' is the proposal-form spelling of his key.
# Rachel Farler left 2026-11-30; Thomas: leave her out too. 'rachel' is her
# proposal-form key.
REPORT_OMIT_KEYS = frozenset({'tony_cumella', 'tony', 'rachel_farler', 'rachel', 'demo'})

_SQL_SAFE = set('abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_')


def validate_users(users):
    """Human-readable errors. Empty list means the roster may boot."""
    errors = []
    users = users or {}
    for key in RETIRED_USER_KEYS:
        if key in users:
            errors.append(
                f'{key} is retired — remove them from USERS. History rows stay.'
            )
    for key, person in users.items():
        if not key or set(key) - _SQL_SAFE:
            errors.append(f'user_key {key!r} is not a plain identifier')
            continue
        if not isinstance(person, dict):
            errors.append(f'USERS[{key}] must be a dict')
            continue
        for field in REQUIRED_FIELDS:
            if not (person.get(field) or '').strip():
                errors.append(f'USERS[{key}] is missing required field {field!r}')
        role = (person.get('role') or '').strip()
        if role and role not in ALLOWED_ROLES:
            errors.append(
                f'USERS[{key}] role {role!r} is not one of {sorted(ALLOWED_ROLES)}'
            )
    return errors


def is_guest(users, user_key):
    """A login that can sign in and must not see company data."""
    person = (users or {}).get(user_key) or {}
    return (person.get('role') or '') == 'guest'


def assert_users(users):
    errors = validate_users(users)
    if errors:
        raise RuntimeError('USERS roster invalid:\n- ' + '\n- '.join(errors))


def people_payload(users):
    """JSON list for /api/roster — live people only, sorted by display name."""
    rows = []
    for key, person in (users or {}).items():
        if (person.get('role') or '') == 'guest':
            continue
        rows.append({
            'user_key': key,
            'display': person.get('display') or key,
            'role': person.get('role') or '',
            'title': person.get('title') or '',
            'email': person.get('email') or '',
            'phone': person.get('phone') or '',
        })
    rows.sort(key=lambda r: (r['display'].lower(), r['user_key']))
    return rows


def retired_sql_in_list():
    for key in RETIRED_USER_KEYS:
        if set(key) - _SQL_SAFE:
            raise ValueError(f'retired key {key!r} is not SQL-safe')
    return '(' + ', '.join(f"'{k}'" for k in RETIRED_USER_KEYS) + ')'
