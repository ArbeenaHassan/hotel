import json
import os
import threading
import unittest
import urllib.request

import hotel_bot
import test_ui


class HotelBotRulesTests(unittest.TestCase):
    def setUp(self):
        self._orig_key = hotel_bot.AI_KEY
        hotel_bot.AI_KEY = None

    def tearDown(self):
        hotel_bot.AI_KEY = self._orig_key

    def test_read_comment_ground_floor_and_avoid(self):
        c1 = hotel_bot.read_comment("My father uses a walking frame and cannot manage stairs")
        self.assertEqual(c1["must"], ["101", "102", "103", "104", "105"])

        c2 = hotel_bot.read_comment("Please avoid ground floor")
        self.assertTrue(all(r[0] != "1" for r in c2["must"]))

        c3 = hotel_bot.read_comment("We need a crib and quiet 4th floor")
        self.assertTrue(all(r[-1] in "345" for r in c3["must"]))
        self.assertEqual(c3["prefer"], ["403", "404", "405"])

    def test_read_message_edge_cases(self):
        m1 = hotel_bot.read_message("The socket is sparking and I want my money back")
        self.assertIn("safety", m1["topics"])
        self.assertIn("refund", m1["topics"])
        self.assertTrue(m1["escalate"])
        self.assertTrue(m1["repair"])

        # Flight + Wi-Fi question should NOT trigger room_problem or repair
        m2 = hotel_bot.read_message("My flight is delayed, what is the Wi-Fi password?")
        self.assertIn("late_arrival", m2["topics"])
        self.assertNotIn("room_problem", m2["topics"])
        self.assertFalse(m2["repair"])

        # Sparkling water should NOT trigger safety
        m3 = hotel_bot.read_message("Do you have sparkling water in room 204?")
        self.assertNotIn("safety", m3["topics"])
        self.assertFalse(m3["danger"])
        self.assertEqual(m3["room"], "204")

        # Dirty room triggers room_problem reply without sending repairman
        m4 = hotel_bot.read_message("Room 301 is dirty")
        self.assertIn("room_problem", m4["topics"])
        self.assertFalse(m4["repair"])
        self.assertIn("issue with your room", hotel_bot.reply_text(m4).lower())

    def test_read_notice_floors_and_cleaners(self):
        n1 = hotel_bot.read_notice("A pipe burst. Do not use floor 2 today. One cleaner has gone home.", [])
        self.assertEqual(sorted(n1["blocked_rooms"]), ["201", "202", "203", "204", "205"])
        self.assertTrue(n1["move_guests"])
        self.assertEqual(n1["max_cleaners"], 1)

        n2 = hotel_bot.read_notice("Second floor closed for maintenance. Both cleaners are sick.", [])
        self.assertEqual(sorted(n2["blocked_rooms"]), ["201", "202", "203", "204", "205"])
        self.assertEqual(n2["max_cleaners"], 0)

    def test_minutes_am_pm_and_bigger_bed_comment(self):
        self.assertEqual(hotel_bot.minutes("3:10pm"), 15 * 60 + 10)
        self.assertEqual(hotel_bot.minutes("6:40pm"), 18 * 60 + 40)
        self.assertEqual(hotel_bot.minutes("12:30am"), 30)
        self.assertEqual(hotel_bot.minutes("12:30pm"), 12 * 60 + 30)
        c = hotel_bot.read_comment("My sister is joining me now, so we need a bigger bed than I booked.")
        self.assertTrue(all(r[-1] in "345" for r in c["must"]))


class HotelOperatorAndSimulatorTests(unittest.TestCase):
    def setUp(self):
        self._orig_key = hotel_bot.AI_KEY
        hotel_bot.AI_KEY = None
        self.sim = test_ui.HotelSimulator()

    def tearDown(self):
        hotel_bot.AI_KEY = self._orig_key

    def test_step_assigns_cleans_and_replies(self):
        # Initial demo has B101 (double, 08:30, step-free) and B102 (single, 08:45, quiet high floor)
        # Room 203 is dirty -> should dispatch cleaner
        self.sim.step_bot()
        self.assertEqual(self.sim.bookings["B101"]["room"], "103")
        self.assertIn(self.sim.bookings["B102"]["room"][0], ("3", "4"))
        self.assertTrue(self.sim.rooms["203"]["cleaner_inside"])

        # Send urgent message and notice
        self.sim.send_guest_message("B100", "The socket is sparking and I want my money back")
        self.sim.send_notice("Pipe burst on floor 1, move guests immediately")
        self.sim.step_bot()
        self.assertEqual(len(self.sim.replies_sent), 1)
        self.assertTrue(self.sim.replies_sent[0]["escalate"])
        self.assertIn("101", self.sim.bot.plan["blocked_rooms"])
        # B100 (Alice in 102) should have been moved off floor 1
        self.assertNotEqual(self.sim.bookings["B100"]["room"], "102")

    def test_events_null_next_does_not_reset_cursor(self):
        self.sim.bot.cursor = 5
        # Simulate server returning next=None with empty events
        self.sim.bot.api = type("A", (), {
            "now": 500,
            "call": lambda _self, m, p, b=None: {"events": [], "next": None}
        })()
        self.sim.bot.load_events()
        self.assertEqual(self.sim.bot.cursor, 5)

    def test_report_wrapper_and_out_of_order_cancel_and_inspection_clean(self):
        # 1) Report wrapped in non-'bookings' key should still load room_type & comment
        bot = hotel_bot.Hotel()
        bot.api = type("A", (), {
            "now": 840,
            "day_over": False,
            "call": lambda _self, m, p, b=None: {
                "report": [{"booking_id": "B900", "guest": "Priya", "room_type": "double",
                            "status": "expected", "comment": "Need bigger bed", "arrival_time": "14:00"}]
            } if p == "/bookings" else {"events": [], "next": 0}
        })()
        bot.load_report()
        self.assertEqual(bot.bookings["B900"]["room_type"], "double")

        # 2) Out-of-order booking.cancelled followed by replayed booking.created stays cancelled
        bot.on_event("booking.cancelled", {"booking_id": "B5701"}, 811)
        bot.on_event("booking.created", {"booking_id": "B5701", "status": "expected", "room_type": "family"}, 811)
        self.assertEqual(bot.bookings["B5701"]["status"], "cancelled")

        # 3) Notice requiring blocked rooms 205 and 401 to be empty and clean cleans them even if blocked
        self.sim.rooms["205"]["clean"] = False
        self.sim.rooms["401"]["clean"] = False
        self.sim.send_notice("A safety inspector is coming. Rooms 205 and 401 must be empty and clean at 17:02 and stay that way for one hour.")
        self.sim.step_bot()
        self.assertTrue(self.sim.rooms["205"]["cleaner_inside"])
        self.assertTrue(self.sim.rooms["401"]["cleaner_inside"])
        # 4) Lift stops at floor 2 for families with children: childless guests keep floors 3-4, families stay <= floor 2
        sim2 = test_ui.HotelSimulator()
        sim2.send_notice("The lift now stops at floor 2 and goes no higher. Nobody with a child should have to use the stairs. Move anyone this affects by 17:02.")
        sim2.add_booking("Adult Solo", "single", "08:30", False, "")
        b_fam = sim2.add_booking("Parent Kid", "double", "08:30", False, "")
        b_fam["children"] = 1
        sim2.step_bot()
        self.assertEqual(sim2.bot.settings()["max_floor_with_children"], 2)
        self.assertEqual(sim2.bot.settings()["blocked_rooms"], set())
        self.assertIn(sim2.bookings["B103"]["room"][0], ("2", "3", "4"))
        self.assertIn(sim2.bookings["B104"]["room"][0], ("1", "2"))

        # Blocked during 17:02..18:02, unblocked at 18:03
        self.sim.bot.api.now = 17 * 60 + 30
        self.assertIn("205", self.sim.bot.settings()["blocked_rooms"])
        self.sim.bot.api.now = 18 * 60 + 3
        self.assertNotIn("205", self.sim.bot.settings()["blocked_rooms"])


class TestUiHttpTests(unittest.TestCase):
    def test_ui_server_endpoints(self):
        import http.server
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), test_ui.Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as r:
                html = r.read().decode("utf-8")
                self.assertEqual(r.status, 200)
                self.assertIn("Hotel Bot Test Console", html)

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=5) as r:
                state = json.loads(r.read().decode("utf-8"))
                self.assertEqual(len(state["rooms"]), 20)

            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/test_nlp",
                data=json.dumps({"kind": "message", "text": "The AC in 201 is broken"}).encode(),
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=5) as r:
                res = json.loads(r.read().decode("utf-8"))
                self.assertEqual(res["mode"], "rules")
                self.assertTrue(res["result"]["parsed"]["repair"])
                self.assertEqual(res["result"]["parsed"]["room"], "201")
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
