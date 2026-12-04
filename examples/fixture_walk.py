import argparse
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from attendance.roster import register_roster
from desk.http import GuideRequestHandler, GuideServer, initialize_site
from desk.storage import write_transaction
from tests.http_fixture import EXAMPLES, HttpSite


PAIR = {"roster_id": "fixture-pair", "entries": [
    {"entry_id": "alice", "name": "访客甲"}, {"entry_id": "bob", "name": "访客乙"},
]}
CROSS = {"U": {"x": "A", "y": "D"}, "A": {"next": "B"}, "B": {"finish": "E"},
         "D": {"next": "C"}, "C": {"finish": "E"}, "E": {}}
FIXTURES = {"A": "X", "B": "Y", "C": "X", "D": "Y"}
FORK = {"U": {"x": "P", "y": "Q"}, "P": {"finish": "E"},
        "Q": {"finish": "E"}, "E": {}}
ESCAPE = {**CROSS, "D": {"next": "C", "leave": "N"}, "N": {"next": "C"}}


def expect(site, operation, body, status=200):
    actual, response = site.call(operation, body)
    assert actual == status, (operation, body, status, actual, response)
    return response["result"] if status == 200 else response


def open_scene(site, scene, route, fixtures=None):
    expect(site, "draft", {
        "draft_id": scene,
        "prompts": [{"content_id": "touch-" + page, "text": "触读页 " + page} for page in route],
        "pages": [{"page_id": page, "content_id": "touch-" + page} for page in route],
        "actions": [{"source_page_id": page, "code": code, "target_page_id": target}
                    for page, actions in route.items() for code, target in actions.items()],
    })
    release = expect(site, "publish_release", {
        "draft_id": scene, "entry_page_id": "U", "terminal_page_ids": ["E"],
    })["release_id"]
    body = {"round_id": scene, "release_id": release, "roster_id": PAIR["roster_id"]}
    if fixtures is not None:
        body["page_fixtures"] = fixtures
    expect(site, "open_round", body)
    return tuple({"round_id": scene, "visit_id": expect(site, "arrive", {
        "round_id": scene, "entry_id": entry,
    })["visit_id"]} for entry in ("alice", "bob"))


def take_page(site, visit, page_id):
    page = expect(site, "fetch_page", visit)
    assert page["page"]["page_id"] == page_id, page
    return page


def ticket(site, visit, page_id):
    return {**visit, "ticket_id": take_page(site, visit, page_id)["ticket"]["ticket_id"]}


def offer(site, slip, codes, status=200):
    result = expect(site, "fixture_offer", {**slip, "action_codes": codes}, status)
    if status == 200:
        assert result["ticket_id"] == slip["ticket_id"], result
        assert result["policy"] in ("first_safe", "all_safe"), result
    return result


def grant(site, slip, code):
    result = offer(site, slip, [code])
    assert result["allowed_actions"] == [code], result
    return result


def write_body(slip, code, request):
    return {**slip, "action_code": code, "request_id": slip["round_id"] + "-" + request}


def move(site, slip, code, request, target):
    receipt = expect(site, "submit_action", write_body(slip, code, request))
    assert receipt["to_page_id"] == target, receipt
    return receipt


def step(site, visit, source, code, target, request, *, enabled=True):
    slip = ticket(site, visit, source)
    if enabled:
        grant(site, slip, code)
    return move(site, slip, code, request, target)


def seal(site, scene, visits, receipts):
    for visit in visits:
        expect(site, "depart", visit)
    record = expect(site, "seal_record", {"round_id": scene, "request_id": scene + "-seal"})
    assert len(record["pages"]) == len(receipts), record
    for page, receipt in zip(record["pages"], receipts):
        for key in ("ticket_id", "visit_id", "release_id", "submission_seq",
                    "from_page_id", "action_code", "to_page_id"):
            assert page[key] == receipt[key], (key, page, receipt)
        for key, field in (("from", "from_page_id"), ("to", "to_page_id")):
            page_id = receipt[field]
            assert page[key]["source"] == {
                "draft_id": scene, "page_id": page_id, "content_id": "touch-" + page_id,
            }, page
    assert expect(site, "read_record", {"record_id": record["record_id"]}) == record
    return [[page["from_page_id"], page["action_code"], page["to_page_id"]] for page in record["pages"]]


def walk_v1(site):
    scene = "ordinary-cross"
    alice, bob = open_scene(site, scene, CROSS)
    steps = [(alice, "U", "x", "A", "a1"), (bob, "U", "y", "D", "b1"),
             (alice, "A", "next", "B", "a2"), (bob, "D", "next", "C", "b2"),
             (alice, "B", "finish", "E", "a3"), (bob, "C", "finish", "E", "b3")]
    receipts = [step(site, *item, enabled=False) for item in steps]
    return seal(site, scene, (alice, bob), receipts)


def walk_cross(site):
    scene = "cross-with-occupancy"
    alice, bob = open_scene(site, scene, CROSS, FIXTURES)
    a = ticket(site, alice, "U")
    b = ticket(site, bob, "U")
    first = write_body(a, "x", "a1")
    expect(site, "submit_action", first, 409)
    grant(site, a, "x")
    expect(site, "submit_action", write_body(a, "y", "wrong"), 409)
    original = site.drop_submit_reply(first)
    assert original["to_page_id"] == "A", original
    site.restart()
    assert expect(site, "submit_action", first) == original
    expect(site, "submit_action", {**first, "action_code": "y"}, 409)
    expect(site, "submit_action", write_body(a, "x", "repeated"), 409)
    offer(site, b, ["y"], 202)
    assert ticket(site, bob, "U") == b
    a2 = step(site, alice, "A", "next", "B", "a2")
    a3 = step(site, alice, "B", "finish", "E", "a3")
    grant(site, b, "y")
    b1 = move(site, b, "y", "b1", "D")
    b2 = step(site, bob, "D", "next", "C", "b2")
    b3 = step(site, bob, "C", "finish", "E", "b3")
    return seal(site, scene, (alice, bob), [original, a2, a3, b1, b2, b3])


def walk_unspent(site):
    alice, bob = open_scene(site, "unspent-offer", CROSS, FIXTURES)
    a = ticket(site, alice, "U")
    b = ticket(site, bob, "U")
    original = grant(site, b, "y")
    site.restart()
    assert take_page(site, bob, "U")["offer"] == original
    assert grant(site, b, "y") == original
    offer(site, b, ["x"], 409)
    offer(site, a, ["x"], 202)
    move(site, b, "y", "b1", "D")
    step(site, bob, "D", "next", "C", "b2")
    step(site, bob, "C", "finish", "E", "b3")
    grant(site, a, "x")


def walk_fork(site, choice):
    alice, bob = open_scene(site, "free-choice-" + choice, FORK, {"P": "X", "Q": "Y"})
    a = ticket(site, alice, "U")
    b = ticket(site, bob, "U")
    result = offer(site, a, ["x", "y"])
    if result["policy"] == "first_safe":
        assert result["allowed_actions"] == ["x"], result
        grant(site, b, "y")
        move(site, b, "y", "b1", "Q")
        move(site, a, "x", "a1", "P")
    else:
        assert sorted(result["allowed_actions"]) == ["x", "y"], result
        offer(site, b, ["y"], 202)
        target = "P" if choice == "x" else "Q"
        move(site, a, choice, "a1", target)
        if choice == "y":
            offer(site, b, ["y"], 202)
            step(site, alice, "Q", "finish", "E", "a2")
        grant(site, b, "y")
        move(site, b, "y", "b1", "Q")
    return result["policy"]


def walk_escape(site):
    alice, bob = open_scene(site, "step-aside", ESCAPE, FIXTURES)
    step(site, alice, "U", "x", "A", "a1")
    step(site, bob, "U", "y", "D", "b1")
    a = ticket(site, alice, "A")
    b = ticket(site, bob, "D")
    grant(site, b, "leave")
    offer(site, a, ["next"], 202)
    move(site, b, "leave", "b2", "N")
    grant(site, a, "next")
    move(site, a, "next", "a2", "B")
    step(site, alice, "B", "finish", "E", "a3")
    step(site, bob, "N", "next", "C", "b3")
    step(site, bob, "C", "finish", "E", "b4")


def add_pair(database):
    with write_transaction(database) as db:
        register_roster(db, PAIR)


class ReadyHandler(GuideRequestHandler):
    def _get(self):
        if self.path == "/ready":
            return {"ready": True}
        return super()._get()


def main():
    parser = argparse.ArgumentParser(description="Tactile guide requests")
    parser.add_argument("mode", choices=("serve", "v1", "v2"))
    parser.add_argument("--host", choices=("127.0.0.1",), default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--db", type=Path, default=Path("workday.sqlite3"))
    parser.add_argument("--policy", choices=("first_safe", "all_safe"), default="first_safe",
                        help="馆方统一公布的签单口径")
    args = parser.parse_args()
    os.environ.setdefault("FIXTURE_POLICY", args.policy)
    if args.mode == "serve":
        initialize_site(args.db, EXAMPLES / "fixed_route.json")
        add_pair(args.db)
        with GuideServer((args.host, args.port), args.db, ReadyHandler) as server:
            server.serve_forever()
        return
    with TemporaryDirectory() as directory:
        site = HttpSite(directory)
        try:
            add_pair(site.database)
            if args.mode == "v1":
                result = {"ordinary_record": walk_v1(site)}
            else:
                record = walk_cross(site)
                walk_unspent(site)
                policy = walk_fork(site, "x")
                if policy == "all_safe":
                    assert walk_fork(site, "y") == policy
                walk_escape(site)
                result = {"policy": policy, "fixture_record": record}
            print(json.dumps(result, ensure_ascii=False))
        finally:
            site.close()


if __name__ == "__main__":
    main()
