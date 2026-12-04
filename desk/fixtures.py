"""Dual-fixture (X/Y workstation) rounds and safe offer signing.

A fixture round labels some frozen pages with one of two physical
workstations. Every workstation holds at most one visitor at a time and a
signed but unexchanged ticket keeps its visitor on the current page. An offer
is safe only when every outstanding signed ticket can be exchanged in any
order and with every granted choice, and from each resulting arrangement
both visitors still have a legal step-by-step route to a terminal page.
"""
import json
import os
from collections import deque
from dataclasses import dataclass

from attendance.activity import load_activity
from attendance.roster import load_roster
from attendance.status import list_activity_visits, load_visit
from desk.issue import find_pending_ticket, load_ticket
from desk.rounds import load_round, read_journey_position
from guide_contract import GuideError, require_id, require_name
from release.readback import load_release, lookup_frozen_page

POLICIES = ('first_safe', 'all_safe')
DEFAULT_POLICY = 'first_safe'
STATIONS = ('X', 'Y')


def current_policy():
    value = os.environ.get('FIXTURE_POLICY', DEFAULT_POLICY)
    return value if value in POLICIES else DEFAULT_POLICY


def init_fixture_tables(db):
    db.execute('''
        CREATE TABLE IF NOT EXISTS round_page_fixtures (
            round_id TEXT NOT NULL REFERENCES guide_rounds(round_id),
            page_id TEXT NOT NULL,
            fixture_code TEXT NOT NULL CHECK (fixture_code IN ('X', 'Y')),
            PRIMARY KEY (round_id, page_id)
        )
    ''')
    db.execute('''
        CREATE TABLE IF NOT EXISTS fixture_offers (
            ticket_id INTEGER PRIMARY KEY REFERENCES operation_tickets(ticket_id),
            round_id TEXT NOT NULL,
            visit_id INTEGER NOT NULL,
            policy TEXT NOT NULL CHECK (policy IN ('first_safe', 'all_safe')),
            action_codes TEXT NOT NULL,
            allowed_actions TEXT NOT NULL,
            offer_seq INTEGER NOT NULL
        )
    ''')
    db.execute('''
        CREATE UNIQUE INDEX IF NOT EXISTS fixture_offer_seq
        ON fixture_offers (round_id, offer_seq)
    ''')


def is_fixture_round(db, round_id):
    row = db.execute('SELECT 1 FROM round_page_fixtures WHERE round_id = ? LIMIT 1',
                     (round_id,)).fetchone()
    return row is not None


def load_page_fixtures(db, round_id):
    rows = db.execute('''
        SELECT page_id, fixture_code FROM round_page_fixtures WHERE round_id = ?
    ''', (round_id,))
    return {row['page_id']: row['fixture_code'] for row in rows}


def save_page_fixtures(db, round_id, page_fixtures):
    db.executemany('''
        INSERT INTO round_page_fixtures (round_id, page_id, fixture_code) VALUES (?, ?, ?)
    ''', ((round_id, page_id, fixture) for page_id, fixture in page_fixtures.items()))


def validate_page_fixtures(db, round_id, release, roster_id, page_fixtures):
    if not isinstance(page_fixtures, dict):
        raise GuideError(400, 'invalid_object', field='page_fixtures')
    if not page_fixtures:
        raise GuideError(400, 'fixtures_required', field='page_fixtures')
    terminals = {page.page_id for page in release.pages if page.finished}
    roster = load_roster(db, roster_id)
    if len(roster.entries) != 2:
        raise GuideError(409, 'fixture_roster_size', roster_id=roster_id,
                         entries=len(roster.entries))
    labeled = {}
    for page_id, fixture in page_fixtures.items():
        require_name(page_id, 'page_fixtures[]')
        if fixture not in STATIONS:
            raise GuideError(400, 'invalid_fixture', page_id=page_id, fixture_code=fixture)
        if page_id == release.entry_page_id or page_id in terminals:
            raise GuideError(409, 'fixture_endpoint_not_allowed', page_id=page_id)
        if not any(page.page_id == page_id for page in release.pages):
            raise GuideError(404, 'page_not_found', page_id=page_id)
        labeled[page_id] = fixture
    save_page_fixtures(db, round_id, labeled)


def load_offer(db, ticket_id):
    row = db.execute('SELECT * FROM fixture_offers WHERE ticket_id = ?',
                     (ticket_id,)).fetchone()
    if row is None:
        return None
    return {'ticket_id': row['ticket_id'], 'policy': row['policy'],
            'action_codes': json.loads(row['action_codes']),
            'allowed_actions': json.loads(row['allowed_actions'])}


def save_offer(db, ticket, policy, action_codes, allowed_actions):
    row = db.execute('''
        SELECT COALESCE(MAX(offer_seq), 0) + 1 AS next_seq
        FROM fixture_offers WHERE round_id = ?
    ''', (ticket.round_id,)).fetchone()
    db.execute('''
        INSERT INTO fixture_offers (ticket_id, round_id, visit_id, policy, action_codes,
                                    allowed_actions, offer_seq)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    ''', (ticket.ticket_id, ticket.round_id, ticket.visit_id, policy,
          json.dumps(list(action_codes), ensure_ascii=False),
          json.dumps(list(allowed_actions), ensure_ascii=False), row['next_seq']))
    return {'ticket_id': ticket.ticket_id, 'policy': policy,
            'allowed_actions': list(allowed_actions)}


def _validate_action_codes(action_codes):
    if not isinstance(action_codes, list):
        raise GuideError(400, 'invalid_array', field='action_codes')
    if not action_codes:
        raise GuideError(400, 'empty_action_codes', field='action_codes')
    seen = set()
    for code in action_codes:
        require_name(code, 'action_codes[]')
        if code in seen:
            raise GuideError(400, 'duplicate_action_code', action_code=code)
        seen.add(code)
    return tuple(action_codes)


@dataclass(frozen=True)
class Actor:
    visit_id: int | None
    page_id: str
    offer: tuple[str, ...] | None


@dataclass(frozen=True)
class FixtureContext:
    action_map: dict
    terminals: frozenset
    fixtures: dict
    actors: tuple[Actor, ...]
    candidate_index: int


def _move_blocked(fixtures, positions, mover, target):
    station = fixtures.get(target)
    if station is None:
        return False
    for index, page_id in enumerate(positions):
        if index != mover and fixtures.get(page_id) == station:
            return True
    return False


def _forced_outcomes(action_map, fixtures, positions, offers):
    """All arrangements reachable by exchanging every outstanding ticket.

    Returns ``None`` as soon as some interleaving or granted choice asks a
    visitor to enter a workstation that is still occupied.
    """
    pending = tuple(index for index, offer in enumerate(offers) if offer)
    if not pending:
        return {positions}
    outcomes = set()
    for index in pending:
        targets = dict(action_map[positions[index]])
        for code in offers[index]:
            target = targets[code]
            if _move_blocked(fixtures, positions, index, target):
                return None
            next_positions = list(positions)
            next_positions[index] = target
            next_offers = list(offers)
            next_offers[index] = None
            branch = _forced_outcomes(action_map, fixtures, tuple(next_positions),
                                      tuple(next_offers))
            if branch is None:
                return None
            outcomes.update(branch)
    return outcomes


def _can_complete(action_map, fixtures, terminals, start):
    if all(page_id in terminals for page_id in start):
        return True
    seen = {start}
    queue = deque((start,))
    while queue:
        positions = queue.popleft()
        for index, page_id in enumerate(positions):
            if page_id in terminals:
                continue
            for code, target in action_map[page_id]:
                if _move_blocked(fixtures, positions, index, target):
                    continue
                next_positions = list(positions)
                next_positions[index] = target
                next_positions = tuple(next_positions)
                if next_positions in seen:
                    continue
                if all(page in terminals for page in next_positions):
                    return True
                seen.add(next_positions)
                queue.append(next_positions)
    return False


def _candidate_safe(context, candidate_codes):
    offers = list(actor.offer for actor in context.actors)
    offers[context.candidate_index] = tuple(candidate_codes)
    positions = tuple(actor.page_id for actor in context.actors)
    outcomes = _forced_outcomes(context.action_map, context.fixtures, positions,
                                tuple(offers))
    if outcomes is None:
        return False
    return all(_can_complete(context.action_map, context.fixtures, context.terminals,
                             outcome) for outcome in outcomes)


def build_context(db, round_id, release, ticket):
    fixtures = load_page_fixtures(db, round_id)
    guide_round = load_round(db, round_id)
    activity = load_activity(db, round_id)
    roster = load_roster(db, activity.roster_id)
    visits = {visit.entry_id: visit for visit in list_activity_visits(db, round_id)}
    actors = []
    candidate_index = None
    for index, entry in enumerate(roster.entries):
        visit = visits.get(entry.entry_id)
        if visit is None:
            actors.append(Actor(None, release.entry_page_id, None))
            continue
        position = read_journey_position(db, guide_round, visit.visit_id)
        offer = None
        if visit.visit_id == ticket.visit_id and position.page_id == ticket.page_id:
            candidate_index = index
        else:
            pending = find_pending_ticket(db, round_id, visit.visit_id)
            if pending is not None:
                signed = load_offer(db, pending.ticket_id)
                if signed is not None:
                    offer = tuple(signed['allowed_actions'])
        actors.append(Actor(visit.visit_id, position.page_id, offer))
    if candidate_index is None:
        raise GuideError(409, 'ticket_position_conflict', ticket_id=ticket.ticket_id)
    action_map = {page.page_id: tuple(page.actions) for page in release.pages}
    terminals = frozenset(page.page_id for page in release.pages if page.finished)
    return FixtureContext(action_map, terminals, fixtures, tuple(actors), candidate_index)


def fixture_offer(db, round_id, visit_id, ticket_id, action_codes):
    require_name(round_id, 'round_id')
    require_id(visit_id, 'visit_id')
    require_id(ticket_id, 'ticket_id')
    requested = _validate_action_codes(action_codes)

    load_round(db, round_id)
    if not is_fixture_round(db, round_id):
        raise GuideError(409, 'fixture_round_required', round_id=round_id)
    activity = load_activity(db, round_id)
    if activity.closed:
        raise GuideError(409, 'activity_closed', round_id=round_id)
    visit = load_visit(db, round_id, visit_id)
    if visit.departed:
        raise GuideError(409, 'visit_departed', visit_id=visit_id)
    ticket = load_ticket(db, ticket_id)
    if (ticket.round_id, ticket.visit_id) != (round_id, visit_id):
        raise GuideError(409, 'ticket_owner_conflict', ticket_id=ticket_id)
    if ticket.consumed:
        raise GuideError(409, 'ticket_consumed', ticket_id=ticket_id)

    previous = load_offer(db, ticket_id)
    if previous is not None:
        if tuple(previous['action_codes']) != requested:
            raise GuideError(409, 'offer_conflict', ticket_id=ticket_id)
        return {'ticket_id': ticket_id, 'policy': previous['policy'],
                'allowed_actions': previous['allowed_actions']}

    release = load_release(db, ticket.release_id)
    source = lookup_frozen_page(release, ticket.page_id)
    available = dict(source.actions)
    for code in requested:
        if code not in available:
            raise GuideError(404, 'action_not_found', page_id=ticket.page_id,
                             action_code=code)

    context = build_context(db, round_id, release, ticket)
    policy = current_policy()
    safe = tuple(code for code in requested if _candidate_safe(context, (code,)))
    if policy == 'first_safe':
        allowed = (safe[0],) if safe else ()
    else:
        allowed = safe
    if not allowed:
        raise GuideError(202, 'no_safe_action', ticket_id=ticket_id)
    return save_offer(db, ticket, policy, requested, allowed)
