# -*- coding: utf-8 -*-
"""End-to-end tests for agent.py against the fake VPS (spec 10.7 / 14.2).

Exactly the twelve required scenarios:

 1  registration and heartbeat
 2  invite rejection without retries
 3  game not started (missing / stale outbox -> do nothing)
 4  broken outbox.xml (unparseable -> do nothing)
 5  events, orders, results (invalid events, cleanup, no duplicate sends)
 6  farm_unknown retry after an extra heartbeat
 7  rate-limited orders (429) get no result
 8  command delivery and ack cycle
 9  market.xml (special-character escaping, no rewrite when unchanged)
10  restart with persisted state
11  unreachable VPS
12  revoked key -> unauthorized + 60 s pause

The tests drive AgentLoop.tick() in-process against FakeVps on 127.0.0.1
(ephemeral port); no real network is used.

Run from the agent/ directory:  python -m unittest discover -v
"""

import json
import os
import socket
import sys
import tempfile
import time
import unittest
import xml.etree.ElementTree as ET

# Make agent.py importable no matter how the tests are launched.
_AGENT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _AGENT_DIR not in sys.path:
    sys.path.insert(0, _AGENT_DIR)

import agent as agent_mod  # noqa: E402

try:
    from .fake_vps import FakeVps  # package import (unittest discover)
except ImportError:
    from fake_vps import FakeVps  # direct run from the tests directory


# --------------------------------------------------------------------------
# Outbox.xml builders (spec 9.3): the "mod" side of the tests.
# --------------------------------------------------------------------------

def _xml_escape(text):
    return (text.replace("&", "&amp;").replace("<", "&lt;")
                .replace(">", "&gt;").replace('"', "&quot;"))


def farm_xml(game_farm_id, name, exports=""):
    return ('    <farm id="%d" name="%s" exports="%s"/>'
            % (game_farm_id, _xml_escape(name), _xml_escape(exports)))


def export_event(op_id, farm_id, sku, qty, price_c):
    return ('    <event opId="%s" type="export" farmId="%d" sku="%s" qty="%d"'
            ' priceC="%d" lotId="0"/>' % (op_id, farm_id, sku, qty, price_c))


def pickup_event(op_id, farm_id, sku, qty):
    return ('    <event opId="%s" type="pickup" farmId="%d" sku="%s" qty="%d"'
            ' priceC="0" lotId="0"/>' % (op_id, farm_id, sku, qty))


def order_event(op_id, farm_id, lot_id, qty):
    return ('    <event opId="%s" type="order" farmId="%d" sku="" qty="%d"'
            ' priceC="0" lotId="%d"/>' % (op_id, farm_id, qty, lot_id))


def prices_event(op_id, pairs):
    children = "".join('\n      <price sku="%s" priceC="%d"/>' % (s, p)
                       for s, p in pairs)
    return ('    <event opId="%s" type="prices" farmId="0" sku="" qty="0"'
            ' priceC="0" lotId="0">%s\n    </event>' % (op_id, children))


def ack_xml(command_id, ok=True, reason=""):
    reason_attr = (' reason="%s"' % _xml_escape(reason)) if reason else ""
    return ('    <ack commandId="%d" ok="%s"%s/>'
            % (command_id, "true" if ok else "false", reason_attr))


def outbox_text(farms=(), events=(), acks=(), save_uid="save-1",
                tier="normal", op_counter=1):
    """Render a complete outbox.xml document."""
    lines = ['<outbox saveUid="%s" tier="%s" opCounter="%d"'
             ' gameVersion="1.15.0.0" modVersion="1.0.0">'
             % (save_uid, tier, op_counter)]
    lines.append("  <farms>")
    lines.extend(farms)
    lines.append("  </farms>")
    lines.append("  <events>")
    lines.extend(events)
    lines.append("  </events>")
    lines.append("  <acks>")
    lines.extend(acks)
    lines.append("  </acks>")
    lines.append("</outbox>")
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------
# Inbox.xml / state file readers.
# --------------------------------------------------------------------------

def parse_inbox(path):
    root = ET.parse(path).getroot()
    inbox = {
        "status": root.get("status", ""),
        "reason": root.get("reason", ""),
        "commands": {},
        "results": {},
        "confirmed": [],
    }
    commands_el = root.find("commands")
    if commands_el is not None:
        for el in commands_el:
            inbox["commands"][el.get("id", "")] = dict(el.attrib)
    results_el = root.find("results")
    if results_el is not None:
        for el in results_el:
            inbox["results"][el.get("opId", "")] = dict(el.attrib)
    ack_el = root.find("ackConfirmed")
    if ack_el is not None:
        inbox["confirmed"] = [el.get("commandId", "") for el in ack_el]
    return inbox


def read_state_file(path):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


class CountingVpsClient(agent_mod.VpsClient):
    """VpsClient wrapper that counts the attempts made (test 11)."""

    def __init__(self, base_url, **kwargs):
        super().__init__(base_url, **kwargs)
        self.attempts = 0

    def request(self, method, path, body=None):
        self.attempts += 1
        return super().request(method, path, body)


# --------------------------------------------------------------------------
# Shared harness: one fake VPS + one temp dir per test.
# --------------------------------------------------------------------------

class AgentTest(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="cm-agent-test-")
        self.addCleanup(tmp.cleanup)
        self.tmpdir = tmp.name
        self.mod_dir = os.path.join(self.tmpdir, "mod")
        os.makedirs(self.mod_dir)
        self.state_path = os.path.join(self.tmpdir, "agent_state.json")
        self.inbox_path = os.path.join(self.mod_dir, "inbox.xml")
        self.market_path = os.path.join(self.mod_dir, "market.xml")
        self.fake = FakeVps()
        self.fake.start()
        self.addCleanup(self.fake.stop)

    def make_config(self, **overrides):
        kwargs = dict(
            vps_url=self.fake.base_url,
            mod_dir=self.mod_dir,
            invite="",
            server_name="Test server",
            poll_seconds=1,
            heartbeat_seconds=5,
            market_seconds=5,
            game_timeout_seconds=3600,
            ca_file="",
            insecure=False,
            launch_command="",
        )
        kwargs.update(overrides)
        return agent_mod.Config(**kwargs)

    def make_loop(self, config):
        return agent_mod.AgentLoop(config, self.state_path)

    def write_outbox(self, text):
        path = os.path.join(self.mod_dir, "outbox.xml")
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        return path

    def register_and_approve(self, loop, t0):
        """Tick until registered, then approve the server. Returns id."""
        loop.tick(t0)
        server_id = read_state_file(self.state_path)["server_id"]
        self.fake.approve(server_id)
        return server_id


# --------------------------------------------------------------------------
# 1. Registration and heartbeat.
# --------------------------------------------------------------------------

class TestRegistrationAndHeartbeat(AgentTest):

    def test_registration_and_heartbeat(self):
        invite = self.fake.add_invite("INV-TEST-1")
        self.write_outbox(outbox_text(
            farms=[farm_xml(1, "Alpha Farm", "wheat,barley")]))
        loop = self.make_loop(self.make_config(invite=invite))
        t0 = time.time()

        # First tick: registration.
        loop.tick(t0)
        self.assertEqual(self.fake.register_attempts, 1)
        self.assertEqual(len(self.fake.servers), 1)
        server = next(iter(self.fake.servers.values()))
        self.assertEqual(server["status"], "pending")
        self.assertEqual(server["tier"], "normal")
        self.assertEqual(server["save_uid"], "save-1")
        state = read_state_file(self.state_path)
        self.assertTrue(state["server_id"])
        # The key is stored verbatim as issued: "server_id.secret".
        self.assertTrue(state["key"].startswith(state["server_id"] + "."))
        self.assertEqual(state["status"], "pending")
        self.assertEqual(parse_inbox(self.inbox_path)["status"], "pending")
        self.assertEqual(self.fake.heartbeat_calls, 0)

        # Second tick: heartbeat while still pending.
        loop.tick(t0 + 5)
        self.assertEqual(self.fake.heartbeat_calls, 1)
        self.assertEqual(parse_inbox(self.inbox_path)["status"], "pending")

        # Admin approves; the next heartbeat flips the status to active.
        self.fake.approve(state["server_id"])
        loop.tick(t0 + 10)
        self.assertEqual(self.fake.heartbeat_calls, 2)
        self.assertEqual(parse_inbox(self.inbox_path)["status"], "active")
        self.assertEqual(read_state_file(self.state_path)["status"], "active")

        # The farm reported in the heartbeat reached the VPS.
        self.assertEqual(len(self.fake.farms), 1)
        farm = next(iter(self.fake.farms.values()))
        self.assertEqual(farm["name"], "Alpha Farm")
        self.assertEqual(farm["exports"], ["wheat", "barley"])
        # Exactly one registration for the whole scenario.
        self.assertEqual(self.fake.register_attempts, 1)


# --------------------------------------------------------------------------
# 2. Invite rejection without retries.
# --------------------------------------------------------------------------

class TestInviteRejection(AgentTest):

    def test_invite_rejection_without_retries(self):
        t0 = time.time()
        self.write_outbox(outbox_text(farms=[farm_xml(1, "Alpha Farm")]))

        # a) No invite configured: wait 30 s, never hammer the VPS.
        loop = self.make_loop(self.make_config(invite=""))
        loop.tick(t0)
        loop.tick(t0 + 10)
        loop.tick(t0 + 31)
        self.assertEqual(self.fake.register_attempts, 0)

        # b) Invalid invite: every rejection (except 429) pauses 60 s.
        state_b = os.path.join(self.tmpdir, "state-b.json")
        loop_b = agent_mod.AgentLoop(
            self.make_config(invite="WRONG-INVITE"), state_b)
        loop_b.tick(t0)
        self.assertEqual(self.fake.register_attempts, 1)
        loop_b.tick(t0 + 30)  # still inside the pause
        self.assertEqual(self.fake.register_attempts, 1)
        loop_b.tick(t0 + 61)  # retry after the pause
        self.assertEqual(self.fake.register_attempts, 2)


# --------------------------------------------------------------------------
# 3. Game not started: missing or stale outbox -> do nothing.
# --------------------------------------------------------------------------

class TestGameNotStarted(AgentTest):

    def test_game_not_started(self):
        invite = self.fake.add_invite("INV-TEST-3")
        config = self.make_config(invite=invite)
        loop = self.make_loop(config)
        t0 = time.time()

        # No outbox at all: the agent must do absolutely nothing.
        loop.tick(t0)
        self.assertFalse(os.path.exists(self.inbox_path))
        self.assertFalse(os.path.exists(self.state_path))
        self.assertEqual(self.fake.register_attempts, 0)

        # Stale outbox (the game closed): still nothing, no heartbeat.
        outbox_path = self.write_outbox(outbox_text())
        stale = t0 - config.game_timeout_seconds - 10
        os.utime(outbox_path, (stale, stale))
        loop.tick(t0)
        self.assertFalse(os.path.exists(self.inbox_path))
        self.assertEqual(self.fake.register_attempts, 0)
        self.assertEqual(self.fake.heartbeat_calls, 0)

        # The mod starts again and rewrites the outbox: work resumes.
        self.write_outbox(outbox_text(farms=[farm_xml(1, "Alpha Farm")]))
        loop.tick(t0)
        self.assertEqual(self.fake.register_attempts, 1)
        self.assertTrue(os.path.exists(self.inbox_path))


# --------------------------------------------------------------------------
# 4. Broken outbox.xml: unparseable -> do nothing.
# --------------------------------------------------------------------------

class TestBrokenOutbox(AgentTest):

    def test_broken_outbox(self):
        invite = self.fake.add_invite("INV-TEST-4")
        config = self.make_config(invite=invite)
        loop = self.make_loop(config)
        t0 = time.time()

        # Garbage bytes: unparseable XML -> do nothing.
        outbox_path = os.path.join(self.mod_dir, "outbox.xml")
        with open(outbox_path, "wb") as fh:
            fh.write(b"<outbox><broken\x00 garbage")
        loop.tick(t0)
        self.assertFalse(os.path.exists(self.inbox_path))
        self.assertFalse(os.path.exists(self.state_path))
        self.assertEqual(self.fake.register_attempts, 0)

        # Valid XML but a wrong root element: still "do nothing".
        with open(outbox_path, "w", encoding="utf-8") as fh:
            fh.write("<notanoutbox/>")
        loop.tick(t0 + 1)
        self.assertFalse(os.path.exists(self.inbox_path))
        self.assertEqual(self.fake.register_attempts, 0)

        # A valid outbox again: the agent recovers immediately.
        self.write_outbox(outbox_text(farms=[farm_xml(1, "Alpha Farm")]))
        loop.tick(t0 + 2)
        self.assertEqual(self.fake.register_attempts, 1)


# --------------------------------------------------------------------------
# 5. Events, orders, results: happy paths, rejections, cleanup.
# --------------------------------------------------------------------------

class TestEventsOrdersResults(AgentTest):

    def test_events_orders_results_and_cleanup(self):
        invite = self.fake.add_invite("INV-TEST-5")
        self.fake.allow_same_server = True  # single-server test shortcut
        loop = self.make_loop(self.make_config(invite=invite))
        t0 = time.time()
        farms = [farm_xml(1, "Seller Farm", "wheat,barley"),
                 farm_xml(2, "Buyer Farm", "")]

        # Registration; the outbox already carries the first events.
        events = [
            export_event("op-1", 1, "wheat", 5000, 42),
            export_event("op-2", 1, "wheat", 5000, 99),  # out of corridor
            export_event("op-5", 1, "wheat", 0, 42),     # invalid locally
            prices_event("op-6", [("wheat", 47)]),
        ]
        self.write_outbox(outbox_text(farms=farms, events=events))
        loop.tick(t0)
        server_id = read_state_file(self.state_path)["server_id"]
        self.fake.approve(server_id)

        # Active tick: one batch POST /v1/events.
        loop.tick(t0 + 5)
        self.assertEqual(self.fake.events_posts, 1)
        results = read_state_file(self.state_path)["results"]
        self.assertTrue(results["op-1"]["ok"])
        self.assertEqual(results["op-1"]["lot_id"], 1)
        self.assertEqual(results["op-2"]["error"], "price_out_of_corridor")
        self.assertEqual(results["op-2"]["returned_to_pickup"], 5000)
        self.assertEqual(results["op-5"]["error"], "invalid_event")
        self.assertTrue(results["op-6"]["ok"])
        self.assertEqual(results["op-6"]["accepted"], 1)
        # The locally invalid event never reached the VPS.
        sent_ops = {op_id for (_srv, op_id) in self.fake.processed_ops}
        self.assertNotIn("op-5", sent_ops)
        # And it is answered to the mod immediately (spec 9.7).
        inbox = parse_inbox(self.inbox_path)
        self.assertEqual(inbox["results"]["op-5"]["ok"], "false")
        self.assertEqual(inbox["results"]["op-5"]["error"], "invalid_event")

        # The rejected grain went back to the pickup; pick some of it up.
        events.append(pickup_event("op-7", 1, "wheat", 1000))
        self.write_outbox(outbox_text(farms=farms, events=events))
        loop.tick(t0 + 10)
        results = read_state_file(self.state_path)["results"]
        self.assertTrue(results["op-7"]["ok"])
        self.assertEqual(results["op-7"]["left"], 4000)

        # Orders (lot 1 exists now): one succeeds, one is rejected.
        events.append(order_event("op-3", 2, 1, 500))
        events.append(order_event("op-4", 2, 1, 5000))  # more than left
        self.write_outbox(outbox_text(farms=farms, events=events))
        loop.tick(t0 + 15)
        self.assertEqual(self.fake.orders_posts, 2)
        results = read_state_file(self.state_path)["results"]
        self.assertTrue(results["op-3"]["ok"])
        self.assertEqual(results["op-3"]["order_id"], 1)
        self.assertEqual(results["op-4"]["error"],
                         "insufficient_lot_quantity")

        # Nothing is sent twice: results already exist for every op.
        before_events = self.fake.events_posts
        before_orders = self.fake.orders_posts
        loop.tick(t0 + 20)
        self.assertEqual(self.fake.events_posts, before_events)
        self.assertEqual(self.fake.orders_posts, before_orders)

        # Cleanup (spec 9.6): the mod stops listing op-2/op-4, their
        # results disappear while the others stay.
        events = [e for e in events
                  if 'opId="op-2"' not in e and 'opId="op-4"' not in e]
        self.write_outbox(outbox_text(farms=farms, events=events))
        loop.tick(t0 + 25)
        results = read_state_file(self.state_path)["results"]
        self.assertNotIn("op-2", results)
        self.assertNotIn("op-4", results)
        for op_id in ("op-1", "op-3", "op-5", "op-6", "op-7"):
            self.assertIn(op_id, results)
        inbox = parse_inbox(self.inbox_path)
        self.assertNotIn("op-2", inbox["results"])
        self.assertIn("op-1", inbox["results"])


# --------------------------------------------------------------------------
# 6. farm_unknown: extra heartbeat, then retry (spec 9.7).
# --------------------------------------------------------------------------

class TestFarmUnknownRetry(AgentTest):

    def test_farm_unknown_retry_after_heartbeat(self):
        invite = self.fake.add_invite("INV-TEST-6")
        loop = self.make_loop(self.make_config(invite=invite))
        t0 = time.time()
        farms_one = [farm_xml(1, "Alpha Farm", "wheat")]
        farms_two = [farm_xml(1, "Alpha Farm", "wheat"),
                     farm_xml(2, "Beta Farm", "")]
        events = [export_event("op-x", 2, "wheat", 5000, 42)]

        self.write_outbox(outbox_text(farms=farms_one, events=events))
        loop.tick(t0)
        self.fake.approve(read_state_file(self.state_path)["server_id"])

        # The event references a farm the VPS does not know yet (only
        # farm 1 was reported): transient, no result is created, and an
        # extra heartbeat is sent out of cycle.
        loop.tick(t0 + 5)
        state = read_state_file(self.state_path)
        self.assertNotIn("op-x", state["results"])
        self.assertGreaterEqual(self.fake.heartbeat_calls, 2)

        # The mod now reports the new farm too: the event succeeds.
        self.write_outbox(outbox_text(farms=farms_two, events=events))
        loop.tick(t0 + 10)
        results = read_state_file(self.state_path)["results"]
        self.assertTrue(results["op-x"]["ok"])
        self.assertEqual(results["op-x"]["lot_id"], 1)


# --------------------------------------------------------------------------
# 7. Rate-limited orders (429) get no result.
# --------------------------------------------------------------------------

class TestOrdersRateLimited(AgentTest):

    def test_orders_rate_limited_get_no_result(self):
        invite = self.fake.add_invite("INV-TEST-7")
        self.fake.allow_same_server = True
        loop = self.make_loop(self.make_config(invite=invite))
        t0 = time.time()
        farms = [farm_xml(1, "Seller Farm", "wheat"),
                 farm_xml(2, "Buyer Farm", "")]

        self.write_outbox(outbox_text(farms=farms, events=[
            export_event("op-1", 1, "wheat", 5000, 42)]))
        loop.tick(t0)
        self.fake.approve(read_state_file(self.state_path)["server_id"])
        loop.tick(t0 + 5)  # active; lot 1 exists

        # The VPS rate-limits orders.
        self.fake.force("/v1/orders", 429, "too_many_requests")
        events = [export_event("op-1", 1, "wheat", 5000, 42),
                  order_event("op-2", 2, 1, 500)]
        self.write_outbox(outbox_text(farms=farms, events=events))
        loop.tick(t0 + 10)
        self.assertEqual(self.fake.orders_posts, 1)
        results = read_state_file(self.state_path)["results"]
        self.assertNotIn("op-2", results)  # no result on 429

        # Inside the 30 s pause nothing is retried.
        loop.tick(t0 + 20)
        self.assertEqual(self.fake.orders_posts, 1)

        # After the pause the very same order goes through.
        self.fake.clear_force("/v1/orders")
        loop.tick(t0 + 41)
        results = read_state_file(self.state_path)["results"]
        self.assertTrue(results["op-2"]["ok"])
        self.assertEqual(results["op-2"]["order_id"], 1)
        self.assertEqual(self.fake.orders_posts, 2)


# --------------------------------------------------------------------------
# 7b. Order farm_unknown (buyer farm not synced yet) is transient: no result,
# retried later.
# --------------------------------------------------------------------------

class TestOrderFarmUnknown(AgentTest):

    def test_order_farm_unknown_is_transient(self):
        invite = self.fake.add_invite("INV-TEST-7B")
        self.fake.allow_same_server = True
        loop = self.make_loop(self.make_config(invite=invite))
        t0 = time.time()
        farms = [farm_xml(1, "Seller Farm", "wheat"),
                 farm_xml(2, "Buyer Farm", "")]
        self.write_outbox(outbox_text(farms=farms, events=[
            export_event("op-1", 1, "wheat", 5000, 42)]))
        loop.tick(t0)
        self.fake.approve(read_state_file(self.state_path)["server_id"])
        loop.tick(t0 + 5)  # active; lot 1 exists

        events = [export_event("op-1", 1, "wheat", 5000, 42),
                  order_event("op-2", 2, 1, 500)]
        self.write_outbox(outbox_text(farms=farms, events=events))
        self.fake.force("/v1/orders", 404, "farm_unknown")
        loop.tick(t0 + 10)
        self.assertEqual(self.fake.orders_posts, 1)
        self.assertNotIn("op-2",
                         read_state_file(self.state_path)["results"])

        self.fake.clear_force("/v1/orders")
        loop.tick(t0 + 15)
        results = read_state_file(self.state_path)["results"]
        self.assertIn("op-2", results)
        self.assertTrue(results["op-2"]["ok"])
        self.assertEqual(results["op-2"]["order_id"], 1)


# --------------------------------------------------------------------------
# 8. Command delivery and ack cycle.
# --------------------------------------------------------------------------

class TestCommandAckCycle(AgentTest):

    def test_command_and_ack_cycle(self):
        invite = self.fake.add_invite("INV-TEST-8")
        self.fake.allow_same_server = True
        loop = self.make_loop(self.make_config(invite=invite))
        t0 = time.time()
        farms = [farm_xml(1, "Seller Farm", "wheat"),
                 farm_xml(2, "Buyer Farm", "")]
        events = [export_event("op-1", 1, "wheat", 5000, 42)]

        self.write_outbox(outbox_text(farms=farms, events=events))
        loop.tick(t0)
        self.fake.approve(read_state_file(self.state_path)["server_id"])
        loop.tick(t0 + 5)  # active; lot 1

        # The buyer places an order -> a debit command is queued.
        events.append(order_event("op-2", 2, 1, 500))
        self.write_outbox(outbox_text(farms=farms, events=events))
        loop.tick(t0 + 10)
        results = read_state_file(self.state_path)["results"]
        self.assertEqual(results["op-2"]["order_id"], 1)

        # The next heartbeat delivers the command to the mod (inbox.xml).
        loop.tick(t0 + 15)
        inbox = parse_inbox(self.inbox_path)
        self.assertIn("1", inbox["commands"])
        command = inbox["commands"]["1"]
        self.assertEqual(command["type"], "debit")
        self.assertEqual(command["farmId"], "2")
        self.assertEqual(command["amountC"], "21000")
        self.assertEqual(command["orderId"], "1")
        self.assertEqual(command["memo"], "order 1")

        # The mod confirms the command; the ack is forwarded to the VPS.
        self.write_outbox(outbox_text(farms=farms, events=events,
                                      acks=[ack_xml(1, ok=True)]))
        loop.tick(t0 + 20)
        inbox = parse_inbox(self.inbox_path)
        self.assertEqual(inbox["commands"], {})
        self.assertIn("1", inbox["confirmed"])
        state = read_state_file(self.state_path)
        self.assertEqual(state["commands"], {})
        self.assertEqual(state["confirmed"], ["1"])

        # The mod removes the ack after confirmation -> the VPS no longer
        # sees it (ackConfirmed cleared).
        self.write_outbox(outbox_text(farms=farms, events=events, acks=[]))
        loop.tick(t0 + 25)
        inbox = parse_inbox(self.inbox_path)
        self.assertEqual(inbox["confirmed"], [])


# --------------------------------------------------------------------------
# 9. market.xml: escaping and no-rewrite-when-unchanged.
# --------------------------------------------------------------------------

class TestMarketFile(AgentTest):

    def test_market_file(self):
        invite = self.fake.add_invite("INV-TEST-9")
        loop = self.make_loop(self.make_config(invite=invite))
        t0 = time.time()
        weird_name = 'A & B <coop> "x"'
        farms = [farm_xml(1, weird_name, "wheat,barley")]
        events = [export_event("op-1", 1, "wheat", 5000, 42)]

        self.write_outbox(outbox_text(farms=farms, events=events))
        loop.tick(t0)
        self.fake.approve(read_state_file(self.state_path)["server_id"])
        loop.tick(t0 + 5)  # active -> market.xml written

        self.assertTrue(os.path.exists(self.market_path))
        with open(self.market_path, "r", encoding="utf-8") as fh:
            text1 = fh.read()
        # Special characters are escaped inside XML attributes.
        self.assertIn('farm="A &amp; B &lt;coop&gt; &quot;x&quot;"', text1)
        # writtenAt format YYYY-MM-DDTHH:MM:SS-N.
        self.assertRegex(text1,
                         r'writtenAt="\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}-\d+"')
        root = ET.fromstring(text1)
        self.assertEqual(root.get("tier"), "normal")
        self.assertEqual(root.get("feeBps"), "500")
        self.assertEqual(root.get("placementFeeBps"), "0")
        crops = {el.get("sku"): el for el in root.find("catalog")}
        self.assertEqual(crops["wheat"].get("minPriceC"), "28")
        self.assertEqual(crops["wheat"].get("maxPriceC"), "52")
        self.assertEqual(crops["wheat"].get("indexPriceC"), "")
        lots = root.find("lots")
        self.assertEqual(len(lots), 1)
        self.assertEqual(lots[0].get("farm"), 'A & B <coop> "x"')

        # Unchanged data must not rewrite the file (spec 9.5 / 10.5).
        stat1 = os.stat(self.market_path)
        loop.tick(t0 + 10)  # the market timer fires again
        stat2 = os.stat(self.market_path)
        self.assertEqual(stat1.st_mtime, stat2.st_mtime)
        with open(self.market_path, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), text1)
        self.assertGreaterEqual(self.fake.market_calls, 2)

        # New data -> the file is rewritten with a fresh writtenAt.
        events.append(export_event("op-2", 1, "barley", 2000, 38))
        self.write_outbox(outbox_text(farms=farms, events=events))
        loop.tick(t0 + 15)
        with open(self.market_path, "r", encoding="utf-8") as fh:
            text2 = fh.read()
        self.assertNotEqual(text1, text2)
        self.assertRegex(text2,
                         r'writtenAt="\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}-\d+"')
        root2 = ET.fromstring(text2)
        self.assertEqual(len(root2.find("lots")), 2)


# --------------------------------------------------------------------------
# 10. Restart with persisted state.
# --------------------------------------------------------------------------

class TestRestartPersistedState(AgentTest):

    def test_restart_persisted_state(self):
        invite = self.fake.add_invite("INV-TEST-10")
        self.fake.allow_same_server = True
        loop = self.make_loop(self.make_config(invite=invite))
        t0 = time.time()
        farms = [farm_xml(1, "Seller Farm", "wheat"),
                 farm_xml(2, "Buyer Farm", "")]
        events = [export_event("op-1", 1, "wheat", 5000, 42)]

        self.write_outbox(outbox_text(farms=farms, events=events))
        loop.tick(t0)
        server_id = read_state_file(self.state_path)["server_id"]
        self.fake.approve(server_id)
        loop.tick(t0 + 5)  # active; op-1 -> lot 1

        events.append(order_event("op-2", 2, 1, 500))
        self.write_outbox(outbox_text(farms=farms, events=events))
        loop.tick(t0 + 10)  # order -> command queued
        loop.tick(t0 + 15)  # command delivered to the mod

        before = dict(
            register_attempts=self.fake.register_attempts,
            events_posts=self.fake.events_posts,
            orders_posts=self.fake.orders_posts,
        )
        state_before = read_state_file(self.state_path)
        self.assertIn("op-1", state_before["results"])
        self.assertIn("1", state_before["commands"])

        # --- "restart": fresh agent instance, same state file and mod_dir.
        market_stat = os.stat(self.market_path)
        loop2 = agent_mod.AgentLoop(self.make_config(invite=invite),
                                    self.state_path)
        loop2.tick(t0 + 20)

        # Credentials were reused: no new registration, no duplicate sends.
        self.assertEqual(self.fake.register_attempts,
                         before["register_attempts"])
        self.assertEqual(self.fake.events_posts, before["events_posts"])
        self.assertEqual(self.fake.orders_posts, before["orders_posts"])
        state_after = read_state_file(self.state_path)
        self.assertEqual(state_after["server_id"], server_id)
        self.assertIn("op-1", state_after["results"])
        self.assertIn("1", state_after["commands"])
        # The inbox still carries the command for the mod.
        inbox = parse_inbox(self.inbox_path)
        self.assertIn("1", inbox["commands"])
        self.assertEqual(inbox["status"], "active")
        # Unchanged market data was not rewritten.
        self.assertEqual(os.stat(self.market_path).st_mtime,
                         market_stat.st_mtime)


# --------------------------------------------------------------------------
# Config loading: literal percent signs must survive ConfigParser and
# environment references in mod_dir must still be expanded.
# --------------------------------------------------------------------------

class TestConfig(unittest.TestCase):

    def test_mod_dir_expansion_with_percent(self):
        tmp = tempfile.TemporaryDirectory(prefix="cm-config-test-")
        self.addCleanup(tmp.cleanup)
        mod_dir = os.path.join(tmp.name, "100%mods")
        old = os.environ.get("CM_TEST_MOD_DIR")
        os.environ["CM_TEST_MOD_DIR"] = mod_dir

        def restore():
            if old is None:
                os.environ.pop("CM_TEST_MOD_DIR", None)
            else:
                os.environ["CM_TEST_MOD_DIR"] = old
        self.addCleanup(restore)

        # expandvars expands %VAR% on Windows and $VAR on POSIX, so the
        # config uses the platform-native reference and the expansion is
        # exercised on both platforms.
        ref = "%CM_TEST_MOD_DIR%" if os.name == "nt" else "$CM_TEST_MOD_DIR"
        path = os.path.join(tmp.name, "config.ini")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                "[agent]\n"
                "vps_url = https://crossmarket.example.com\n"
                "mod_dir = " + ref + "\n"
                "poll_seconds = 2\n"
            )
        config = agent_mod.Config.load(path)
        self.assertEqual(config.mod_dir, mod_dir)
        self.assertEqual(config.poll_seconds, 2)

    def test_stray_percent_in_values_is_literal(self):
        # A literal '%' (no matching pair) must survive parsing verbatim;
        # the old default ConfigParser with BasicInterpolation would crash.
        tmp = tempfile.TemporaryDirectory(prefix="cm-config-test-")
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "config.ini")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                "[agent]\n"
                "vps_url = https://crossmarket.example.com\n"
                "mod_dir = C:\\games\\100%mods\n"
                "server_name = My 100% farm\n"
                "poll_seconds = 2\n"
            )
        config = agent_mod.Config.load(path)
        self.assertEqual(config.mod_dir, "C:\\games\\100%mods")
        self.assertEqual(config.server_name, "My 100% farm")


# --------------------------------------------------------------------------
# 11. Unreachable VPS.
# --------------------------------------------------------------------------

class TestUnreachableVps(AgentTest):

    def test_unreachable_vps(self):
        # A port where nothing listens.
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        dead_port = sock.getsockname()[1]
        sock.close()

        invite = self.fake.add_invite("INV-TEST-11")
        config = self.make_config(
            vps_url="http://127.0.0.1:%d" % dead_port, invite=invite)
        client = CountingVpsClient(config.vps_url)
        loop = agent_mod.AgentLoop(config, self.state_path, vps=client)
        t0 = time.time()
        self.write_outbox(outbox_text(farms=[farm_xml(1, "Alpha Farm")]))

        # Registration fails at the network level: one attempt, then a
        # 60 s pause; no results are created; the inbox shows
        # "unregistered" and the loop survives.
        loop.tick(t0)
        loop.tick(t0 + 30)
        self.assertEqual(client.attempts, 1)
        self.assertFalse(os.path.exists(self.state_path))
        inbox = parse_inbox(self.inbox_path)
        self.assertEqual(inbox["status"], "unregistered")
        self.assertEqual(inbox["results"], {})

        # After the pause the agent tries again (still unreachable).
        loop.tick(t0 + 61)
        self.assertEqual(client.attempts, 2)
        self.assertEqual(parse_inbox(self.inbox_path)["status"],
                         "unregistered")


# --------------------------------------------------------------------------
# 12. Revoked key -> unauthorized + pause.
# --------------------------------------------------------------------------

class TestRevokedKey(AgentTest):

    def test_revoked_key_and_pause(self):
        invite = self.fake.add_invite("INV-TEST-12")
        loop = self.make_loop(self.make_config(invite=invite))
        t0 = time.time()
        self.write_outbox(outbox_text(
            farms=[farm_xml(1, "Alpha Farm", "wheat")]))

        loop.tick(t0)
        server_id = read_state_file(self.state_path)["server_id"]
        self.fake.approve(server_id)
        loop.tick(t0 + 5)  # active
        self.assertEqual(parse_inbox(self.inbox_path)["status"], "active")

        # The admin revokes the key: the next heartbeat gets 401.
        self.fake.revoke(server_id)
        loop.tick(t0 + 10)
        state = read_state_file(self.state_path)
        self.assertEqual(state["status"], "unauthorized")
        self.assertEqual(state["reason"], "invalid_key")
        inbox = parse_inbox(self.inbox_path)
        self.assertEqual(inbox["status"], "unauthorized")
        self.assertEqual(inbox["reason"], "invalid_key")
        calls_after_revoke = self.fake.heartbeat_calls

        # Inside the 60 s pause nothing happens.
        loop.tick(t0 + 40)
        self.assertEqual(self.fake.heartbeat_calls, calls_after_revoke)

        # After the pause the agent retries (and is still rejected).
        loop.tick(t0 + 71)
        self.assertEqual(self.fake.heartbeat_calls, calls_after_revoke + 1)
        self.assertEqual(read_state_file(self.state_path)["status"],
                         "unauthorized")


# ==========================================================================
# Hardening tests (review findings M1-M3, m1, m3 and the two optional
# additions).  They follow the same harness and style as the twelve
# scenarios above; every tick uses the same deterministic clock.
# ==========================================================================

class TestAckErrorLimit(AgentTest):
    """M1: result="error" acks are retried a bounded number of times, then
    dropped and confirmed locally; any non-error result resets the counter.
    """

    def _setup(self):
        invite = self.fake.add_invite("INV-M1")
        self.fake.allow_same_server = True
        loop = self.make_loop(self.make_config(invite=invite))
        t0 = time.time()
        farms = [farm_xml(1, "Seller Farm", "wheat"),
                 farm_xml(2, "Buyer Farm", "")]
        events = [export_event("op-1", 1, "wheat", 5000, 42)]
        self.write_outbox(outbox_text(farms=farms, events=events))
        loop.tick(t0)  # register
        self.fake.approve(read_state_file(self.state_path)["server_id"])
        loop.tick(t0 + 5)   # export -> lot 1
        events.append(order_event("op-2", 2, 1, 500))
        self.write_outbox(outbox_text(farms=farms, events=events))
        loop.tick(t0 + 10)  # order -> debit command 1 queued
        loop.tick(t0 + 15)  # command 1 delivered
        return loop, farms, events, t0

    def test_five_consecutive_errors_drop_and_confirm(self):
        loop, farms, events, t0 = self._setup()
        # The VPS keeps erroring on command 1's ack (bounded run of 5).
        self.fake.force_ack_error[1] = 5
        self.write_outbox(outbox_text(farms=farms, events=events,
                                      acks=[ack_xml(1)]))
        for step in range(5):
            loop.tick(t0 + 20 + 5 * step)

        # The 5th consecutive error drops the ack: the command leaves
        # state.commands and moves into confirmed -- and it is persisted.
        state = read_state_file(self.state_path)
        self.assertEqual(state["commands"], {})
        self.assertIn("1", state["confirmed"])
        self.assertEqual(self.fake.acks_posts, 5)
        self.assertEqual(self.fake.force_ack_error[1], 0)
        inbox = parse_inbox(self.inbox_path)
        self.assertIn("1", inbox["confirmed"])
        # The fake server itself never saw a successful ack: nothing was
        # committed and the command is still 'sent' on its side.
        self.assertEqual(self.fake.commands[1]["status"], "sent")
        self.assertIsNone(self.fake.commands[1]["ok"])

    def test_interleaved_ok_resets_error_counter(self):
        loop, farms, events, t0 = self._setup()
        # Three consecutive errors: below the limit, the ack stays queued.
        self.fake.force_ack_error[1] = 3
        self.write_outbox(outbox_text(farms=farms, events=events,
                                      acks=[ack_xml(1)]))
        for step in range(3):
            loop.tick(t0 + 20 + 5 * step)
        state = read_state_file(self.state_path)
        self.assertIn("1", state["commands"])
        self.assertNotIn("1", state["confirmed"])
        self.assertEqual(loop._ack_error_counts.get("1"), 3)

        # An ok result resets the counter and settles the command.
        self.fake.force_ack_error.clear()
        loop.tick(t0 + 35)
        state = read_state_file(self.state_path)
        self.assertNotIn("1", state["commands"])
        self.assertIn("1", state["confirmed"])
        self.assertEqual(loop._ack_error_counts, {})
        self.assertEqual(self.fake.commands[1]["status"], "acked")

        # The mod stops carrying the ack -> the confirmation is cleaned up,
        # so the command could be acked again with a fresh error budget.
        self.write_outbox(outbox_text(farms=farms, events=events))
        loop.tick(t0 + 40)
        state = read_state_file(self.state_path)
        self.assertNotIn("1", state["confirmed"])

        # Four more errors must NOT add up to the previous three.
        self.fake.force_ack_error[1] = 4
        self.write_outbox(outbox_text(farms=farms, events=events,
                                      acks=[ack_xml(1)]))
        for step in range(4):
            loop.tick(t0 + 45 + 5 * step)
        state = read_state_file(self.state_path)
        self.assertNotIn("1", state["confirmed"])  # 4 < 5: still queued
        self.assertEqual(loop._ack_error_counts.get("1"), 4)
        self.assertEqual(self.fake.acks_posts, 3 + 1 + 4)


class TestCreditRefusalRetry(AgentTest):
    """M2: a refused credit stays 'sent' with ok=FALSE (real-server
    semantics, logic.py _ack_credit_failed) until MAX_CREDIT_ATTEMPTS is
    exhausted; the same command id is redelivered after cmd_retry_s.
    """

    def _deliver_credit_command(self, t0):
        """Export -> order -> debit ack -> seller credit command 2 delivered
        (attempts=1).  Returns (loop, farms, events, delivered_at)."""
        invite = self.fake.add_invite("INV-M2")
        self.fake.allow_same_server = True
        loop = self.make_loop(self.make_config(invite=invite))
        farms = [farm_xml(1, "Seller Farm", "wheat"),
                 farm_xml(2, "Buyer Farm", "")]
        events = [export_event("op-1", 1, "wheat", 5000, 42)]
        self.write_outbox(outbox_text(farms=farms, events=events))
        loop.tick(t0)  # register
        self.fake.approve(read_state_file(self.state_path)["server_id"])
        loop.tick(t0 + 5)   # export -> lot 1
        events.append(order_event("op-2", 2, 1, 500))
        self.write_outbox(outbox_text(farms=farms, events=events))
        loop.tick(t0 + 10)  # order -> command 1 queued
        loop.tick(t0 + 15)  # command 1 delivered
        # The debit ack completes the order and creates the seller credit.
        self.write_outbox(outbox_text(farms=farms, events=events,
                                      acks=[ack_xml(1)]))
        loop.tick(t0 + 20)
        # The mod stops carrying ack 1; the next heartbeat delivers credit
        # command 2 (attempts=1).
        self.write_outbox(outbox_text(farms=farms, events=events))
        loop.tick(t0 + 25)
        return loop, farms, events, t0 + 25

    def test_refused_credit_is_redelivered_with_same_id(self):
        t0 = time.time()
        loop, farms, events, d = self._deliver_credit_command(t0)
        cmd = self.fake.commands[2]
        self.assertEqual(cmd["kind"], "credit")
        self.assertEqual(cmd["attempts"], 1)
        self.assertEqual(cmd["status"], "sent")
        self.assertIsNone(cmd["ok"])

        # The game refuses the payout.
        self.write_outbox(outbox_text(farms=farms, events=events,
                                      acks=[ack_xml(2, ok=False,
                                                 reason="refused")]))
        loop.tick(d + 5)
        # Real-server semantics: the command stays 'sent' with ok=FALSE and
        # the refusal reason -- it is NOT failed immediately.
        self.assertEqual(cmd["status"], "sent")
        self.assertFalse(cmd["ok"])
        self.assertEqual(cmd["reason"], "refused")
        self.assertEqual(cmd["attempts"], 1)
        # The agent still received result "ok" and confirmed the ack.
        state = read_state_file(self.state_path)
        self.assertIn("2", state["confirmed"])

        # The mod stops carrying the ack; cleanup drops the confirmation.
        self.write_outbox(outbox_text(farms=farms, events=events))
        loop.tick(d + 10)
        state = read_state_file(self.state_path)
        self.assertNotIn("2", state["confirmed"])
        self.assertNotIn("2", state["commands"])
        self.assertEqual(cmd["attempts"], 1)  # not stale yet

        # Past cmd_retry_s the SAME command id is redelivered.
        self.fake.advance(self.fake.cmd_retry_s + 1)
        loop.tick(d + 46)
        self.assertEqual(cmd["attempts"], 2)
        self.assertEqual(cmd["status"], "sent")
        state = read_state_file(self.state_path)
        self.assertEqual(state["commands"]["2"]["attempt"], 2)
        inbox = parse_inbox(self.inbox_path)
        self.assertEqual(set(inbox["commands"].keys()), {"2"})
        # No duplicated side effects: one order, one completed sale, one
        # buyer pickup, and the results are unchanged.
        self.assertEqual(len(self.fake.orders), 1)
        self.assertEqual(self.fake.orders[1]["status"], "completed")
        self.assertEqual(self.fake.lots[1]["qty_sold"], 500)
        self.assertEqual(self.fake.lots[1]["qty_reserved"], 0)
        wheat_pickups = sum(qty for (fid, sku), qty
                            in self.fake.pickups.items() if sku == "wheat")
        self.assertEqual(wheat_pickups, 500)
        self.assertEqual(set(state["results"].keys()), {"op-1", "op-2"})

        # The mod re-queues the ack (redelivery means "not done yet"):
        # acking again takes the same refusal path, still 'sent'.
        self.write_outbox(outbox_text(farms=farms, events=events,
                                      acks=[ack_xml(2, ok=False,
                                                 reason="refused")]))
        acks_before = self.fake.acks_posts
        loop.tick(d + 51)
        self.assertEqual(self.fake.acks_posts, acks_before + 1)
        self.assertEqual(cmd["status"], "sent")
        self.assertEqual(cmd["attempts"], 2)
        self.assertIn("2", parse_inbox(self.inbox_path)["confirmed"])

    def test_refused_credit_fails_after_attempt_budget(self):
        t0 = time.time()
        loop, farms, events, d = self._deliver_credit_command(t0)
        cmd = self.fake.commands[2]
        ack = ack_xml(2, ok=False, reason="refused")
        t = d
        # Nine refusal cycles: each one stays 'sent' while attempts < 10.
        for _ in range(9):
            self.write_outbox(outbox_text(farms=farms, events=events,
                                          acks=[ack]))
            loop.tick(t + 5)   # refused -> stays 'sent'
            self.assertEqual(cmd["status"], "sent")
            self.write_outbox(outbox_text(farms=farms, events=events))
            loop.tick(t + 10)  # cleanup drops the local confirmation
            self.fake.advance(self.fake.cmd_retry_s + 1)
            loop.tick(t + 46)  # redelivery: attempts + 1
            t += 46
        self.assertEqual(cmd["attempts"], 10)

        # The 10th refusal exhausts the budget -> the command is failed.
        self.write_outbox(outbox_text(farms=farms, events=events, acks=[ack]))
        loop.tick(t + 5)
        self.assertEqual(cmd["status"], "failed")
        self.assertFalse(cmd["ok"])

        # Exhausted credits are never re-delivered, even past the retry
        # window; the agent's local state settles too.
        self.write_outbox(outbox_text(farms=farms, events=events))
        loop.tick(t + 10)
        self.fake.advance(self.fake.cmd_retry_s + 40)
        loop.tick(t + 90)
        self.assertEqual(cmd["attempts"], 10)
        state = read_state_file(self.state_path)
        self.assertEqual(state["commands"], {})
        self.assertNotIn("2", parse_inbox(self.inbox_path)["commands"])


class TestRequestSizeCaps(AgentTest):
    """M3: the fake enforces the real request-size caps with a 422
    validation_error envelope (never a silent truncation)."""

    def _register(self, invite_note):
        """Register + approve + first heartbeat.  Returns
        (loop, farms, server_id, t0); call sites tick at t0 + 10 so the
        status is active before the events go out."""
        invite = self.fake.add_invite(invite_note)
        loop = self.make_loop(self.make_config(invite=invite))
        farms = [farm_xml(1, "Farm One", "wheat")]
        self.write_outbox(outbox_text(farms=farms))
        t0 = time.time()
        loop.tick(t0)
        server_id = read_state_file(self.state_path)["server_id"]
        self.fake.approve(server_id)
        loop.tick(t0 + 5)  # active; the outbox carries no events yet
        return loop, farms, server_id, t0

    def test_150_events_split_into_100_and_50(self):
        loop, farms, server_id, t0 = self._register("INV-M3A")
        events = [export_event("op-%03d" % i, 1, "wheat", 5000, 42)
                  for i in range(150)]
        self.write_outbox(outbox_text(farms=farms, events=events))
        loop.tick(t0 + 10)  # active -> both chunks go out in one tick
        self.assertEqual(self.fake.events_posts, 2)
        self.assertEqual(self.fake.events_batch_sizes, [100, 50])
        results = read_state_file(self.state_path)["results"]
        self.assertEqual(len(results), 150)
        self.assertTrue(all(r["ok"] for r in results.values()))

    def test_batch_422_falls_back_to_per_event(self):
        loop, farms, server_id, t0 = self._register("INV-M3B")
        self.fake.max_events_per_request = 10
        events = [export_event("op-%02d" % i, 1, "wheat", 5000, 42)
                  for i in range(30)]
        self.write_outbox(outbox_text(farms=farms, events=events))
        loop.tick(t0 + 10)
        # First post: batch of 30 -> 422.  Then 30 single-event posts, all
        # accepted (one per chunk of 1 <= 10).
        self.assertEqual(self.fake.events_posts, 31)
        self.assertEqual(self.fake.events_batch_sizes[0], 30)
        self.assertTrue(all(size == 1
                            for size in self.fake.events_batch_sizes[1:]))
        results = read_state_file(self.state_path)["results"]
        self.assertEqual(len(results), 30)
        self.assertTrue(all(r["ok"] for r in results.values()))

    def test_401_mid_fallback_breaks_into_pause(self):
        loop, farms, server_id, t0 = self._register("INV-M3C")
        self.fake.max_events_per_request = 10
        # Posts #4 and later get a forced 401 (invalid key).
        self.fake.events_fail_after = 3
        events = [export_event("op-%02d" % i, 1, "wheat", 5000, 42)
                  for i in range(30)]
        self.write_outbox(outbox_text(farms=farms, events=events))
        loop.tick(t0 + 10)
        # post 1: batch 30 -> 422; posts 2-3: single events ok; post 4:
        # 401 -> the fallback loop breaks and the loop pauses.
        self.assertEqual(self.fake.events_posts, 4)
        results = read_state_file(self.state_path)["results"]
        self.assertEqual(sorted(results.keys()), ["op-00", "op-01"])
        state = read_state_file(self.state_path)
        self.assertEqual(state["status"], "unauthorized")
        # Inside the pause nothing further is posted.
        calls_before = self.fake.heartbeat_calls
        loop.tick(t0 + 20)
        self.assertEqual(self.fake.events_posts, 4)
        self.assertEqual(self.fake.heartbeat_calls, calls_before)

    def test_all_invalid_prices_event_never_posted(self):
        loop, farms, server_id, t0 = self._register("INV-M3D")
        # Every price is invalid (zero / unparseable): the agent refuses the
        # event locally and never posts it.
        bad = ('    <event opId="op-bad" type="prices" farmId="0" sku=""'
               ' qty="0" priceC="0" lotId="0">\n'
               '      <price sku="wheat" priceC="0"/>\n'
               '      <price sku="barley" priceC="abc"/>\n'
               '    </event>')
        self.write_outbox(outbox_text(farms=farms, events=[bad]))
        loop.tick(t0 + 10)
        self.assertEqual(self.fake.events_posts, 0)
        results = read_state_file(self.state_path)["results"]
        self.assertEqual(results["op-bad"]["error"], "invalid_event")
        self.assertNotIn("op-bad",
                         [key[1] for key in self.fake.processed_ops])
        inbox = parse_inbox(self.inbox_path)
        self.assertEqual(inbox["results"]["op-bad"]["error"],
                         "invalid_event")

    def test_oversized_heartbeat_fields_are_trimmed_and_caps_reject(self):
        invite = self.fake.add_invite("INV-M3E")
        loop = self.make_loop(self.make_config(invite=invite))
        t0 = time.time()
        exports25 = ",".join("sku%02d" % i for i in range(1, 26))
        farms = [farm_xml(1, "x" * 120, exports25)]
        farms += [farm_xml(i, "Farm %d" % i) for i in range(2, 502)]
        self.write_outbox(outbox_text(farms=farms))
        loop.tick(t0)
        server_id = read_state_file(self.state_path)["server_id"]
        self.fake.approve(server_id)
        loop.tick(t0 + 5)
        # The agent trims (not rejects): 500 farms, 60-char name, 20 exports.
        state = read_state_file(self.state_path)
        self.assertEqual(state["status"], "active")
        self.assertEqual(self.fake.heartbeat_calls, 1)
        self.assertEqual(len(self.fake.farms), 500)
        stored = [f for f in self.fake.farms.values()
                  if f["game_farm_id"] == 1][0]
        self.assertEqual(len(stored["name"]), 60)
        self.assertEqual(len(stored["exports"]), 20)
        self.assertTrue(all(len(sku) <= 100 for sku in stored["exports"]))

        # The fake rejects (never truncates) an oversized payload that the
        # agent's own trimming keeps away from it.
        server = self.fake.servers[server_id]
        status, data = self.fake.handle_heartbeat(
            server, {"tier": "normal", "save_uid": "save-1",
                     "op_counter": 2,
                     "farms": [{"game_farm_id": 9999,
                                "name": "x" * 61, "exports": []}]})
        self.assertEqual(status, 422)
        self.assertEqual(data["error"], "validation_error")
        status, data = self.fake.handle_events(
            server, {"events": [{"op_id": "x%d" % i, "type": "unknown"}
                                for i in range(101)]})
        self.assertEqual(status, 422)
        self.assertEqual(data["error"], "validation_error")
        status, data = self.fake.handle_acks(
            server, {"acks": [{"command_id": i, "ok": True}
                              for i in range(201)]})
        self.assertEqual(status, 422)
        self.assertEqual(data["error"], "validation_error")


class TestAckOwnership(AgentTest):
    """m1: only the server a command was delivered to may ack it; anyone
    else gets unknown_command (and the agent counts the occurrences)."""

    def test_foreign_server_acks_get_unknown_command(self):
        t0 = time.time()
        invite_a = self.fake.add_invite("INV-M1A")
        invite_b = self.fake.add_invite("INV-M1B")
        self.fake.allow_same_server = True
        loop_a = self.make_loop(self.make_config(invite=invite_a))
        # Server B: its own mod dir and state file, everything else shared.
        mod_b = os.path.join(self.tmpdir, "mod_b")
        os.makedirs(mod_b)
        state_b = os.path.join(self.tmpdir, "state_b.json")
        loop_b = agent_mod.AgentLoop(self.make_config(invite=invite_b,
                                                      mod_dir=mod_b),
                                     state_b)

        def write_b(text):
            with open(os.path.join(mod_b, "outbox.xml"), "w",
                      encoding="utf-8", newline="\n") as fh:
                fh.write(text)

        # Server A: export -> order -> command 1 delivered to A.
        farms = [farm_xml(1, "Seller Farm", "wheat"),
                 farm_xml(2, "Buyer Farm", "")]
        events = [export_event("op-1", 1, "wheat", 5000, 42)]
        self.write_outbox(outbox_text(farms=farms, events=events))
        loop_a.tick(t0)
        self.fake.approve(read_state_file(self.state_path)["server_id"])
        loop_a.tick(t0 + 5)
        events.append(order_event("op-2", 2, 1, 500))
        self.write_outbox(outbox_text(farms=farms, events=events))
        loop_a.tick(t0 + 10)
        loop_a.tick(t0 + 15)  # command 1 delivered to A ('sent')

        # Server B registers (it needs a healthy outbox of its own) and
        # tries to ack A's command 1.
        write_b(outbox_text(farms=[farm_xml(1, "B Farm")]))
        loop_b.tick(t0)
        self.fake.approve(read_state_file(state_b)["server_id"])

        write_b(outbox_text(acks=[ack_xml(1)]))
        loop_b.tick(t0 + 10)
        # B's ack is rejected as unknown_command; the real command stays
        # untouched for A.
        self.assertEqual(self.fake.commands[1]["status"], "sent")
        self.assertIsNone(self.fake.commands[1]["ok"])
        state_b_data = read_state_file(state_b)
        self.assertEqual(state_b_data["commands"], {})
        self.assertIn("1", state_b_data["confirmed"])
        # The optional unknown_command counter keeps counting.
        self.assertEqual(loop_b._unknown_command_acks, 1)

        # The mod stops carrying the ack; re-queueing it counts again.
        write_b(outbox_text())
        loop_b.tick(t0 + 15)  # cleanup drops the confirmation
        write_b(outbox_text(acks=[ack_xml(1)]))
        loop_b.tick(t0 + 20)
        self.assertEqual(loop_b._unknown_command_acks, 2)


class TestMarketDealIndex(AgentTest):
    """m3: the fake market computes the deal price index like the real
    market_snapshot: median price_c of completed orders per sku/tier inside
    the 7-day window, with the corridor narrowed by the deal band only
    once index_min_deals is reached."""

    def test_index_from_completed_orders(self):
        t0 = time.time()
        invite = self.fake.add_invite("INV-MIDX")
        self.fake.allow_same_server = True
        loop = self.make_loop(self.make_config(invite=invite))
        farms = [farm_xml(1, "Seller Farm", "wheat"),
                 farm_xml(2, "Buyer Farm", "")]
        events = [export_event("op-1", 1, "wheat", 5000, 42)]
        self.write_outbox(outbox_text(farms=farms, events=events))
        loop.tick(t0)
        server_id = read_state_file(self.state_path)["server_id"]
        self.fake.approve(server_id)
        loop.tick(t0 + 5)  # export -> lot 1; market.xml written
        # No completed order yet: the index is empty.
        with open(self.market_path, "r", encoding="utf-8") as fh:
            root = ET.fromstring(fh.read())
        crops = {el.get("sku"): el for el in root.find("catalog")}
        self.assertEqual(crops["wheat"].get("indexPriceC"), "")

        events.append(order_event("op-2", 2, 1, 500))
        self.write_outbox(outbox_text(farms=farms, events=events))
        loop.tick(t0 + 10)
        loop.tick(t0 + 15)  # command 1 delivered
        self.write_outbox(outbox_text(farms=farms, events=events,
                                      acks=[ack_xml(1)]))
        loop.tick(t0 + 20)  # debit acked -> order completed at 42

        # The market refresh on the same tick sees the completed order.
        with open(self.market_path, "r", encoding="utf-8") as fh:
            root = ET.fromstring(fh.read())
        crops = {el.get("sku"): el for el in root.find("catalog")}
        self.assertEqual(crops["wheat"].get("indexPriceC"), "42")
        snapshot = self.fake.market_snapshot(self.fake.servers[server_id])
        catalog = {crop["sku"]: crop for crop in snapshot["catalog"]}
        self.assertEqual(catalog["wheat"]["index_price_c"], 42)
        self.assertEqual(catalog["wheat"]["index_deals"], 1)
        self.assertIsNone(catalog["barley"]["index_price_c"])
        self.assertEqual(catalog["barley"]["index_deals"], 0)
        # One deal is below index_min_deals: the hard corridor stays wide.
        self.assertEqual(catalog["wheat"]["min_price_c"], 28)
        self.assertEqual(catalog["wheat"]["max_price_c"], 52)


class TestHeartbeatRateLimitPause(AgentTest):
    """Optional: a 429 on the heartbeat pauses the loop for 30 s (the
    pattern test 7 already covers for orders)."""

    def test_429_heartbeat_pauses_loop(self):
        invite = self.fake.add_invite("INV-429")
        loop = self.make_loop(self.make_config(invite=invite))
        t0 = time.time()
        self.write_outbox(outbox_text(farms=[farm_xml(1, "Alpha Farm")]))
        loop.tick(t0)
        self.fake.approve(read_state_file(self.state_path)["server_id"])
        loop.tick(t0 + 5)  # active
        calls_after_active = self.fake.heartbeat_calls

        self.fake.force("/v1/heartbeat", 429, "too_many_requests")
        loop.tick(t0 + 10)
        # The 429 pauses the loop but does not change the stored status.
        self.assertEqual(read_state_file(self.state_path)["status"],
                         "active")
        calls_after_429 = self.fake.heartbeat_calls
        self.assertEqual(calls_after_429, calls_after_active + 1)

        # Inside the 30 s pause no further heartbeat is sent.
        loop.tick(t0 + 20)
        self.assertEqual(self.fake.heartbeat_calls, calls_after_429)

        # After the pause the agent sends another heartbeat.
        self.fake.clear_force("/v1/heartbeat")
        loop.tick(t0 + 41)
        self.assertEqual(self.fake.heartbeat_calls, calls_after_429 + 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)