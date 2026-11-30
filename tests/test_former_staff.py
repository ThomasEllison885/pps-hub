"""Former staff keep their history (2026-11-30).

Run: python -m pytest tests/test_former_staff.py -v

Thomas, removing Rachel Farler: "Keep her history and past proposals."
Taking her off CONSULTANTS used to hide her whole book from PMs, because
that one list meant both "is a consultant now" and "whose proposals can you
read". FORMER_STAFF splits the two: readable history, no login, no choice.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as hub  # noqa: E402


def test_she_is_history_not_a_login_or_a_choice():
    assert 'rachel_farler' in hub.FORMER_STAFF
    assert 'rachel_farler' not in hub.USERS
    assert 'rachel_farler' not in hub.CONSULTANTS
    assert 'rachel_farler' not in hub.get_user_proposal_access('andy_baur'), (
        'the live list feeds the proposal tool session; she must not be on it')


def test_her_past_proposals_stay_readable_to_the_team():
    for key in ('andy_baur', 'trey_hollmeyer', 'adam_cupito', 'thomas_ellison'):
        assert 'rachel_farler' in hub.get_proposal_history_access(key), key
        assert hub.user_can_access_consultant_proposals(key, 'rachel_farler'), key


def test_current_books_are_unchanged():
    access = hub.get_proposal_history_access('andy_baur')
    assert access[:len(hub.CONSULTANTS)] == list(hub.CONSULTANTS)


def test_nobody_off_the_roster_gets_history_access():
    assert hub.get_proposal_history_access('rachel_farler') == []
    assert hub.get_proposal_history_access('demo') == []
    assert hub.get_proposal_history_access('tony_cumella') == []
    assert not hub.user_can_access_consultant_proposals('rachel_farler', 'rachel_farler')


def test_former_staff_never_overlap_the_roster():
    assert not set(hub.FORMER_STAFF) & set(hub.USERS)
