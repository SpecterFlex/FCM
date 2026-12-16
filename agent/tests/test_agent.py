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

        path = os.path.join(tmp.name, "config.ini")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                "[agent]\n"
                "vps_url = https://crossmarket.example.com\n"
                "mod_dir = %CM_TEST_MOD_DIR%\n"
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


if __name__ == "__main__":
    unittest.main(verbosity=2)