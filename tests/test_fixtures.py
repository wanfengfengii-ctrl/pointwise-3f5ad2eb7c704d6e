import os
import unittest
from contextlib import contextmanager

from desk.storage import write_transaction
from tests.http_fixture import GuideCase


PAIR = {"roster_id": "fixture-pair", "entries": [
    {"entry_id": "alice", "name": "访客甲"}, {"entry_id": "bob", "name": "访客乙"},
]}
CROSS = {"U": {"x": "A", "y": "D"}, "A": {"next": "B"}, "B": {"finish": "E"},
         "D": {"next": "C"}, "C": {"finish": "E"}, "E": {}}
FIXTURES = {"A": "X", "B": "Y", "C": "X", "D": "Y"}
FORK = {"U": {"x": "P", "y": "Q"}, "P": {"finish": "E"},
        "Q": {"finish": "E"}, "E": {}}


@contextmanager
def policy(value):
    previous = os.environ.get("FIXTURE_POLICY")
    os.environ["FIXTURE_POLICY"] = value
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("FIXTURE_POLICY", None)
        else:
            os.environ["FIXTURE_POLICY"] = previous


class FixtureCase(GuideCase):
    def setUp(self):
        super().setUp()
        with write_transaction(self.site.database) as db:
            from attendance.roster import register_roster
            register_roster(db, PAIR)

    def open_fixture_round(self, scene, route, fixtures, roster_id="fixture-pair",
                           entry="U", terminals=("E",)):
        self.ok("draft", {
            "draft_id": scene,
            "prompts": [{"content_id": "touch-" + page, "text": "触读页 " + page}
                        for page in route],
            "pages": [{"page_id": page, "content_id": "touch-" + page} for page in route],
            "actions": [{"source_page_id": page, "code": code, "target_page_id": target}
                        for page, actions in route.items()
                        for code, target in actions.items()],
        })
        release_id = self.ok("publish_release", {
            "draft_id": scene, "entry_page_id": entry,
            "terminal_page_ids": list(terminals),
        })["release_id"]
        body = {"round_id": scene, "release_id": release_id, "roster_id": roster_id}
        if fixtures is not None:
            body["page_fixtures"] = fixtures
        self.ok("open_round", body)
        alice = self.ok("arrive", {"round_id": scene, "entry_id": "alice"})["visit_id"]
        bob = self.ok("arrive", {"round_id": scene, "entry_id": "bob"})["visit_id"]
        return release_id, alice, bob

    def ticket(self, visit_id, scene):
        return self.ok("fetch_page", {"round_id": scene, "visit_id": visit_id})

    def submit(self, scene, visit_id, ticket_id, code, request):
        return self.ok("submit_action", {
            "round_id": scene, "visit_id": visit_id, "ticket_id": ticket_id,
            "action_code": code, "request_id": request,
        })


class OpenRoundTests(FixtureCase):
    def test_roster_must_have_exactly_two_entries(self):
        scene = "bad-roster"
        self.ok("draft", {
            "draft_id": scene,
            "prompts": [{"content_id": "touch-U", "text": "u"}],
            "pages": [{"page_id": "U", "content_id": "touch-U"}],
            "actions": [],
        })
        release_id = self.ok("publish_release", {
            "draft_id": scene, "entry_page_id": "U", "terminal_page_ids": ["U"],
        })["release_id"]
        body = {"round_id": scene, "release_id": release_id, "roster_id": "weekend",
                "page_fixtures": {"U": "X"}}
        self.error("open_round", body, 409, "fixture_roster_size")

    def test_entry_and_terminal_cannot_be_labeled(self):
        scene = "reserved-pages"
        self.ok("draft", {
            "draft_id": scene,
            "prompts": [{"content_id": "touch-" + page, "text": page} for page in CROSS],
            "pages": [{"page_id": page, "content_id": "touch-" + page} for page in CROSS],
            "actions": [{"source_page_id": page, "code": code, "target_page_id": target}
                        for page, actions in CROSS.items()
                        for code, target in actions.items()],
        })
        release_id = self.ok("publish_release", {
            "draft_id": scene, "entry_page_id": "U", "terminal_page_ids": ["E"],
        })["release_id"]
        base = {"round_id": scene, "release_id": release_id, "roster_id": "fixture-pair"}
        self.error("open_round", dict(base, page_fixtures={"U": "X"}), 409,
                   "fixture_endpoint_not_allowed")
        self.error("open_round", dict(base, round_id=scene + "-e",
                                      page_fixtures={"E": "Y"}), 409,
                   "fixture_endpoint_not_allowed")

    def test_invalid_fixture_shapes(self):
        release_id, _, _ = self.open_fixture_round("shape", CROSS, None)
        base = {"release_id": release_id, "roster_id": "fixture-pair"}
        self.error("open_round", dict(base, round_id="r1", page_fixtures={}), 400,
                   "fixtures_required")
        self.error("open_round", dict(base, round_id="r2", page_fixtures=[]), 400,
                   "invalid_object")
        self.error("open_round", dict(base, round_id="r3",
                                      page_fixtures={"A": "Z"}), 400, "invalid_fixture")
        self.error("open_round", dict(base, round_id="r4",
                                      page_fixtures={"Z": "X"}), 404, "page_not_found")
        self.error("open_round", dict(base, round_id="r5", unknown=1), 400,
                   "invalid_fields")


class OfferValidationTests(FixtureCase):
    def setUp(self):
        super().setUp()
        _, self.alice, self.bob = self.open_fixture_round("validation", CROSS, FIXTURES)
        self.a = self.ticket(self.alice, "validation")["ticket"]
        self.b = self.ticket(self.bob, "validation")["ticket"]

    def _offer(self, codes, visit_id=None, ticket=None, status=200):
        body = {"round_id": "validation", "visit_id": visit_id or self.alice,
                "ticket_id": (ticket or self.a)["ticket_id"], "action_codes": codes}
        if status == 200:
            return self.ok("fixture_offer", body)
        return self.error("fixture_offer", body, status[0], status[1])

    def test_shape_errors(self):
        base = {"round_id": "validation", "visit_id": self.alice,
                "ticket_id": self.a["ticket_id"]}
        self.error("fixture_offer", dict(base, action_codes=[]), 400, "empty_action_codes")
        self.error("fixture_offer", dict(base, action_codes=["x", "x"]), 400,
                   "duplicate_action_code")
        self.error("fixture_offer", dict(base, action_codes="x"), 400, "invalid_array")
        self.error("fixture_offer", dict(base, action_codes=[""]), 400, "invalid_name")
        self.error("fixture_offer", dict(base, action_codes=["x"], extra=1), 400,
                   "invalid_fields")

    def test_unknown_references(self):
        self.error("fixture_offer", {
            "round_id": "missing", "visit_id": self.alice,
            "ticket_id": self.a["ticket_id"], "action_codes": ["x"],
        }, 404, "round_not_found")
        self.error("fixture_offer", {
            "round_id": "validation", "visit_id": 999,
            "ticket_id": self.a["ticket_id"], "action_codes": ["x"],
        }, 404, "visit_not_found")
        self.error("fixture_offer", {
            "round_id": "validation", "visit_id": self.alice,
            "ticket_id": 99999, "action_codes": ["x"],
        }, 404, "ticket_not_found")
        self._offer(["nope"], status=(404, "action_not_found"))

    def test_owner_consumed_and_ordinary_round_conflicts(self):
        self.error("fixture_offer", {
            "round_id": "validation", "visit_id": self.bob,
            "ticket_id": self.a["ticket_id"], "action_codes": ["x"],
        }, 409, "ticket_owner_conflict")
        self.ok("fixture_offer", {
            "round_id": "validation", "visit_id": self.alice,
            "ticket_id": self.a["ticket_id"], "action_codes": ["x"],
        })
        self.submit("validation", self.alice, self.a["ticket_id"], "x", "a1")
        self._offer(["x"], status=(409, "ticket_consumed"))
        release_id = self.ok("publish_release", {
            "draft_id": "validation", "entry_page_id": "U", "terminal_page_ids": ["E"],
        })["release_id"]
        self.ok("open_round", {
            "round_id": "ordinary", "release_id": release_id, "roster_id": "fixture-pair",
        })
        ordinary_visit = self.ok("arrive", {
            "round_id": "ordinary", "entry_id": "alice"})["visit_id"]
        ordinary = self.ticket(ordinary_visit, "ordinary")["ticket"]
        self.assertNotIn("offer", self.ticket(ordinary_visit, "ordinary"))
        self.error("fixture_offer", {
            "round_id": "ordinary", "visit_id": ordinary_visit,
            "ticket_id": ordinary["ticket_id"], "action_codes": ["x"],
        }, 409, "fixture_round_required")
        # An unsigned action on an ordinary round still follows the plain rule.
        receipt = self.ok("submit_action", {
            "round_id": "ordinary", "visit_id": ordinary_visit,
            "ticket_id": ordinary["ticket_id"], "action_code": "x", "request_id": "plain",
        })
        self.assertEqual(receipt["to_page_id"], "A")


class SafetyTests(FixtureCase):
    def test_cross_block_until_workstation_clears(self):
        scene = "cross"
        _, alice, bob = self.open_fixture_round(scene, CROSS, FIXTURES)
        a = self.ticket(alice, scene)["ticket"]
        b = self.ticket(bob, scene)["ticket"]
        with policy("first_safe"):
            granted = self.ok("fixture_offer", {
                "round_id": scene, "visit_id": alice, "ticket_id": a["ticket_id"],
                "action_codes": ["x"],
            })
            self.assertEqual(granted, {"ticket_id": a["ticket_id"], "policy": "first_safe",
                                       "allowed_actions": ["x"]})
            self.error("fixture_offer", {
                "round_id": scene, "visit_id": bob, "ticket_id": b["ticket_id"],
                "action_codes": ["y"],
            }, 202, "no_safe_action")
        self.submit(scene, alice, a["ticket_id"], "x", "a1")
        # Alice now holds X at A; Bob's D is Y so the move remains blocked until
        # Alice reaches E (B is Y and C is X, both needed by Bob's route).
        a2 = self.ticket(alice, scene)["ticket"]
        self.ok("fixture_offer", {"round_id": scene, "visit_id": alice,
                                  "ticket_id": a2["ticket_id"], "action_codes": ["next"]})
        self.submit(scene, alice, a2["ticket_id"], "next", "a2")
        a3 = self.ticket(alice, scene)["ticket"]
        self.ok("fixture_offer", {"round_id": scene, "visit_id": alice,
                                  "ticket_id": a3["ticket_id"], "action_codes": ["finish"]})
        self.submit(scene, alice, a3["ticket_id"], "finish", "a3")
        granted = self.ok("fixture_offer", {
            "round_id": scene, "visit_id": bob, "ticket_id": b["ticket_id"],
            "action_codes": ["y"],
        })
        self.assertEqual(granted["allowed_actions"], ["y"])
        self.submit(scene, bob, b["ticket_id"], "y", "b1")
        for code, request, target in (("next", "b2", "C"), ("finish", "b3", "E")):
            slip = self.ticket(bob, scene)["ticket"]
            self.ok("fixture_offer", {"round_id": scene, "visit_id": bob,
                                      "ticket_id": slip["ticket_id"], "action_codes": [code]})
            receipt = self.submit(scene, bob, slip["ticket_id"], code, request)
            self.assertEqual(receipt["to_page_id"], target)

    def test_first_safe_picks_only_first_grant(self):
        scene = "fork-first"
        _, alice, bob = self.open_fixture_round(scene, FORK, {"P": "X", "Q": "Y"})
        a = self.ticket(alice, scene)["ticket"]
        with policy("first_safe"):
            result = self.ok("fixture_offer", {
                "round_id": scene, "visit_id": alice, "ticket_id": a["ticket_id"],
                "action_codes": ["x", "y"],
            })
            self.assertEqual(result["policy"], "first_safe")
            self.assertEqual(result["allowed_actions"], ["x"])
            # The unsigned second preference must not be exchangeable.
            self.error("submit_action", {
                "round_id": scene, "visit_id": alice, "ticket_id": a["ticket_id"],
                "action_code": "y", "request_id": "wrong",
            }, 409, "action_not_granted")

    def test_all_safe_grants_every_safe_choice(self):
        scene = "fork-all"
        _, alice, bob = self.open_fixture_round(scene, FORK, {"P": "X", "Q": "Y"})
        a = self.ticket(alice, scene)["ticket"]
        b = self.ticket(bob, scene)["ticket"]
        with policy("all_safe"):
            result = self.ok("fixture_offer", {
                "round_id": scene, "visit_id": alice, "ticket_id": a["ticket_id"],
                "action_codes": ["x", "y"],
            })
            self.assertEqual(result["policy"], "all_safe")
            self.assertEqual(result["allowed_actions"], ["x", "y"])
            # Holding Q as a possible choice keeps Bob out of Q.
            self.error("fixture_offer", {
                "round_id": scene, "visit_id": bob, "ticket_id": b["ticket_id"],
                "action_codes": ["y"],
            }, 202, "no_safe_action")
            self.submit(scene, alice, a["ticket_id"], "x", "a1")
            granted = self.ok("fixture_offer", {
                "round_id": scene, "visit_id": bob, "ticket_id": b["ticket_id"],
                "action_codes": ["y"],
            })
            self.assertEqual(granted["allowed_actions"], ["y"])

    def test_non_fixture_page_releases_workstation(self):
        scene = "escape"
        route = {**CROSS, "D": {"next": "C", "leave": "N"}, "N": {"next": "C"}}
        _, alice, bob = self.open_fixture_round(scene, route, FIXTURES)
        a1 = self.ticket(alice, scene)["ticket"]
        b1 = self.ticket(bob, scene)["ticket"]
        self.ok("fixture_offer", {"round_id": scene, "visit_id": alice,
                                  "ticket_id": a1["ticket_id"], "action_codes": ["x"]})
        self.submit(scene, alice, a1["ticket_id"], "x", "a1")
        self.ok("fixture_offer", {"round_id": scene, "visit_id": bob,
                                  "ticket_id": b1["ticket_id"], "action_codes": ["y"]})
        self.submit(scene, bob, b1["ticket_id"], "y", "b1")
        a2 = self.ticket(alice, scene)["ticket"]
        b2 = self.ticket(bob, scene)["ticket"]
        self.ok("fixture_offer", {"round_id": scene, "visit_id": bob,
                                  "ticket_id": b2["ticket_id"], "action_codes": ["leave"]})
        self.error("fixture_offer", {
            "round_id": scene, "visit_id": alice, "ticket_id": a2["ticket_id"],
            "action_codes": ["next"],
        }, 202, "no_safe_action")
        # Once Bob actually leaves Y for the unlabeled N page, Alice may enter B.
        self.submit(scene, bob, b2["ticket_id"], "leave", "b2")
        granted = self.ok("fixture_offer", {
            "round_id": scene, "visit_id": alice, "ticket_id": a2["ticket_id"],
            "action_codes": ["next"],
        })
        self.assertEqual(granted["allowed_actions"], ["next"])
        page = self.ticket(bob, scene)
        self.assertEqual(page["page"]["page_id"], "N")

    def test_refused_application_can_reapply_and_signed_offer_persists(self):
        scene = "refused"
        _, alice, bob = self.open_fixture_round(scene, CROSS, FIXTURES)
        a = self.ticket(alice, scene)["ticket"]
        b = self.ticket(bob, scene)["ticket"]
        # Alice reserves X first; Bob's crossing request must wait for a real vacancy.
        self.ok("fixture_offer", {"round_id": scene, "visit_id": alice,
                                  "ticket_id": a["ticket_id"], "action_codes": ["x"]})
        blocked = {"round_id": scene, "visit_id": bob, "ticket_id": b["ticket_id"],
                   "action_codes": ["y"]}
        self.error("fixture_offer", blocked, 202, "no_safe_action")
        # Repeated unanswered applications keep returning 202 and sign nothing.
        self.error("fixture_offer", blocked, 202, "no_safe_action")
        self.assertIsNone(self.ticket(bob, scene)["offer"])
        body = {"round_id": scene, "visit_id": alice, "ticket_id": a["ticket_id"],
                "action_codes": ["x"]}
        first = self.ok("fixture_offer", body)
        self.site.restart()
        self.assertEqual(self.ok("fixture_offer", body), first)
        page = self.ticket(alice, scene)
        self.assertEqual(page["offer"], first)
        self.error("fixture_offer", dict(body, action_codes=["y"]), 409, "offer_conflict")
        # After the first ticket is exchanged, a new ticket can use either policy.
        self.submit(scene, alice, a["ticket_id"], "x", "a1")
        fresh = self.ticket(alice, scene)["ticket"]
        with policy("all_safe"):
            result = self.ok("fixture_offer", {
                "round_id": scene, "visit_id": alice, "ticket_id": fresh["ticket_id"],
                "action_codes": ["next"],
            })
        self.assertEqual(result["allowed_actions"], ["next"])

    def test_unsigned_offer_does_not_block_other_visitors(self):
        scene = "unsigned"
        _, alice, bob = self.open_fixture_round(scene, FORK, {"P": "X", "Q": "Y"})
        a = self.ticket(alice, scene)["ticket"]
        b = self.ticket(bob, scene)["ticket"]
        self.error("fixture_offer", {
            "round_id": scene, "visit_id": alice, "ticket_id": a["ticket_id"],
            "action_codes": ["nope"],
        }, 404, "action_not_found")
        # No signed ticket means both free choices remain available to Bob.
        result = self.ok("fixture_offer", {
            "round_id": scene, "visit_id": bob, "ticket_id": b["ticket_id"],
            "action_codes": ["y"],
        })
        self.assertEqual(result["allowed_actions"], ["y"])


class RecordTests(FixtureCase):
    def test_sealed_record_keeps_actual_exchange_order(self):
        scene = "sealed"
        _, alice, bob = self.open_fixture_round(scene, CROSS, FIXTURES)
        receipts = []
        a = self.ticket(alice, scene)["ticket"]
        self.ok("fixture_offer", {"round_id": scene, "visit_id": alice,
                                  "ticket_id": a["ticket_id"], "action_codes": ["x"]})
        receipts.append(self.submit(scene, alice, a["ticket_id"], "x", "a1"))
        for visit, code, request, target in (
            (alice, "next", "a2", "B"), (alice, "finish", "a3", "E"),
        ):
            slip = self.ticket(visit, scene)["ticket"]
            self.ok("fixture_offer", {"round_id": scene, "visit_id": visit,
                                      "ticket_id": slip["ticket_id"], "action_codes": [code]})
            receipts.append(self.submit(scene, visit, slip["ticket_id"], code, request))
        b = self.ticket(bob, scene)["ticket"]
        self.ok("fixture_offer", {"round_id": scene, "visit_id": bob,
                                  "ticket_id": b["ticket_id"], "action_codes": ["y"]})
        receipts.append(self.submit(scene, bob, b["ticket_id"], "y", "b1"))
        for code, request, target in (("next", "b2", "C"), ("finish", "b3", "E")):
            slip = self.ticket(bob, scene)["ticket"]
            self.ok("fixture_offer", {"round_id": scene, "visit_id": bob,
                                      "ticket_id": slip["ticket_id"], "action_codes": [code]})
            receipts.append(self.submit(scene, bob, slip["ticket_id"], code, request))
        for visit in (alice, bob):
            self.ok("depart", {"round_id": scene, "visit_id": visit})
        record = self.ok("seal_record", {"round_id": scene, "request_id": scene + "-seal"})
        self.assertEqual([page["submission_seq"] for page in record["pages"]],
                         [receipt["submission_seq"] for receipt in receipts])
        self.assertEqual([[page["from_page_id"], page["action_code"], page["to_page_id"]]
                          for page in record["pages"]],
                         [["U", "x", "A"], ["A", "next", "B"], ["B", "finish", "E"],
                          ["U", "y", "D"], ["D", "next", "C"], ["C", "finish", "E"]])
        self.assertEqual(self.ok("read_record", {"record_id": record["record_id"]}), record)

    def test_pending_ticket_blocks_seal(self):
        scene = "blocked-seal"
        _, alice, bob = self.open_fixture_round(scene, CROSS, FIXTURES)
        a = self.ticket(alice, scene)["ticket"]
        self.ok("fixture_offer", {"round_id": scene, "visit_id": alice,
                                  "ticket_id": a["ticket_id"], "action_codes": ["x"]})
        blockers = self.error("seal_record", {"round_id": scene, "request_id": "seal"},
                              409, "close_blocked")["blockers"]
        self.assertEqual({row["entry_id"] for row in blockers}, {"alice", "bob"})
        self.assertIn("pending_ticket", blockers[0]["reasons"])


if __name__ == "__main__":
    unittest.main()
