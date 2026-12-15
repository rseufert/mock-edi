"""One despatch advice for goods of two orders: an 856 or a DESADV (#355).

Each item belongs to the order it is under, in X12 the order level above it
and in EDIFACT the `RFF+ON` in its own line group, and the document is filed
under each order it names. One order it names that was never placed refuses
the whole document.
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

from mockedi import edifact, schema, transactions, x12
from mockedi.envelope import seg

from support import _next_control, parse
from test_purchase import NORTHWIND, BuyingCase
from test_readers import edifact_message, x12_message

NORDIC = "NORDIC"


def x12_body(*orders):
    """Shipment, then each (order, [(line, sku, quantity)]) with its items."""
    out = [seg("BSN", "00", "SH-9", "20260928", "1200", "0001"),
           seg("HL", "1", "", "S", "1"),
           seg("TD5", "", "2", "UPSN", "M", "UPS"),
           seg("DTM", "011", "20260928")]
    node = 1
    for po_number, items in orders:
        node += 1
        above = str(node)
        out.append(seg("HL", above, "1", "O", "1"))
        out.append(seg("PRF", po_number, "", "", "20260924"))
        for line, sku, quantity in items:
            node += 1
            out += [seg("HL", str(node), above, "I", "0"),
                    seg("LIN", line, "VP", sku),
                    seg("SN1", line, quantity, "EA")]
    return out + [seg("CTT", str(node))]


def edifact_body(*orders, header=""):
    out = [seg("BGM", "351", "SH-9", "9"), seg("DTM", ["137", "20260928", "102"]),
           seg("DTM", ["11", "20260928", "102"])]
    if header:
        out.append(seg("RFF", ["ON", header]))
    out += [seg("NAD", "BY", ["MOCKEDI", "", "9"]), seg("NAD", "SU", [NORDIC, "", "9"]),
            seg("CPS", "1")]
    at = 0
    for po_number, items in orders:
        for line, sku, quantity in items:
            at += 1
            out += [seg("LIN", str(at), "", [sku, "VP"]),
                    seg("QTY", ["12", quantity, "PCE"])]
            if po_number:
                out.append(seg("RFF", ["ON", po_number, line]))
    return out + [seg("CNT", ["2", str(at)])]


def sent_x12(*orders):
    control = _next_control(9)
    return x12.render(x12.wrap([x12.message("856", "0001", x12_body(*orders))], NORTHWIND,
                               "MOCKEDI", control, control.lstrip("0"), "SH"))


def sent_edifact(*orders, header=""):
    return edifact.render(edifact.wrap(
        [edifact.message("DESADV", "1", edifact_body(*orders, header=header), "D:96A:UN")],
        NORDIC, "MOCKEDI", _next_control(9)))


ONE = ("PO-1", [("1", "WIDGET-001", "100")])
TWO = ("PO-2", [("1", "BRKT-050", "40")])


class Read(unittest.TestCase):
    def items(self, despatch):
        return [(item.po_number, item.sku, str(item.quantity)) for item in despatch.items]

    def test_each_item_has_the_order_it_is_under(self):
        both = [("PO-1", "WIDGET-001", "100"), ("PO-2", "BRKT-050", "40")]
        despatch = transactions.read_despatch(x12_message("856", x12_body(ONE, TWO)), "X12")
        self.assertEqual((self.items(despatch), list(despatch.orders)), (both, ["PO-1", "PO-2"]))
        self.assertEqual(despatch.po_number, "PO-1")
        despatch = transactions.read_despatch(
            edifact_message("DESADV", edifact_body(ONE, TWO)), "EDIFACT")
        self.assertEqual((self.items(despatch), list(despatch.orders)), (both, ["PO-1", "PO-2"]))

    def test_one_orders_part_keeps_the_shipments_own_facts(self):
        despatch = transactions.read_despatch(x12_message("856", x12_body(ONE, TWO)), "X12")
        part = despatch.of_order("PO-2")
        self.assertEqual((part.po_number, self.items(part)),
                         ("PO-2", [("PO-2", "BRKT-050", "40")]))
        self.assertEqual((part.shipment_id, part.scac, part.shipped_on),
                         (despatch.shipment_id, despatch.scac, despatch.shipped_on))

    def test_an_edifact_line_that_names_no_order_is_the_headers(self):
        despatch = transactions.read_despatch(edifact_message("DESADV", edifact_body(
            ("", ONE[1]), TWO, header="PO-1")), "EDIFACT")
        self.assertEqual([item.po_number for item in despatch.items], ["PO-1", "PO-2"])

    def test_a_position_among_several_orders_is_nobodys_line_number(self):
        """The second line of the despatch is the first line of its order."""
        body = [seg("RFF", ["ON", s.comp(1, 2)]) if s.tag == "RFF" else s
                for s in edifact_body(ONE, TWO)]
        despatch = transactions.read_despatch(edifact_message("DESADV", body), "EDIFACT")
        self.assertEqual([item.line for item in despatch.items], ["", ""])
        body = [s for s in edifact_body(("", ONE[1] + TWO[1]), header="PO-1")]
        despatch = transactions.read_despatch(edifact_message("DESADV", body), "EDIFACT")
        self.assertEqual([item.line for item in despatch.items], ["1", "2"])


class Filed(BuyingCase):
    def setUp(self):
        super().setUp()
        self.post("/_mock/partners", {"id": NORDIC, "dialect": "EDIFACT",
                                      "version": "D:96A:UN", "role": "supplier",
                                      "qualifier": "14"})

    def place(self, partner):
        for po_number, items in (ONE, TWO):
            self.placed(partner=partner, po_number=po_number, lines=[
                {"sku": sku, "quantity": quantity, "price": "5.00"}
                for _line, sku, quantity in items])

    def shipped(self, po_number):
        return [line["shipped"] for line in self.get("/_mock/orders/" + po_number)[2]["lines"]]

    def rules(self, po_number):
        return sorted({found["rule"] for event in
                       self.get("/_mock/orders/%s/timeline" % po_number)[2]["events"]
                       for found in event.get("disagreements", [])})

    def check(self, partner, text, code, headers=None):
        summary = self.send(text, headers=headers)
        self.assertTrue(summary["accepted"], summary["transactionSets"])
        self.assertEqual([(f["code"], f["order"]) for f in summary["filed"]],
                         [(code, "PO-1"), (code, "PO-2")])
        self.assertEqual((self.shipped("PO-1"), self.shipped("PO-2")), (["100"], ["40"]))
        for po_number in ("PO-1", "PO-2"):
            self.assertNotIn("shipped-more-than-ordered", self.rules(po_number))
            self.assertNotIn("shipped-not-ordered", self.rules(po_number))
            events = self.get("/_mock/orders/%s/timeline" % po_number)[2]["events"]
            self.assertEqual([(e["order"], e["shipment"]) for e in events
                              if e["event"] == "received" and e["code"] == code],
                             [(po_number, "SH-9")])
            found = self.get("/_mock/documents?direction=in&reference=" + po_number)[2]
            self.assertEqual([d["code"] for d in found], [code])
        self.assertEqual(len(self.get("/_mock/documents?direction=in")[2]), 1)

    def test_an_856_is_filed_under_both(self):
        self.place(NORTHWIND)
        self.check(NORTHWIND, sent_x12(ONE, TWO), "856")

    def test_a_desadv_is_filed_under_both(self):
        self.place(NORDIC)
        self.check(NORDIC, sent_edifact(ONE, TWO), "DESADV",
                   {"Content-Type": "application/edifact"})

    def test_the_same_file_again_is_refused_and_on_neither_order(self):
        """Only what was taken is on an order, though the numbers are the same."""
        self.place(NORTHWIND)
        text = sent_x12(ONE, TWO)
        self.assertTrue(self.send(text)["accepted"])
        self.assertFalse(self.send(text)["accepted"])
        for po_number in ("PO-1", "PO-2"):
            events = self.get("/_mock/orders/%s/timeline" % po_number)[2]["events"]
            self.assertEqual([e["accepted"] for e in events
                              if e["event"] == "received" and e["code"] == "856"], [True])
            found = self.get("/_mock/documents?direction=in&reference=" + po_number)[2]
            self.assertEqual(len(found), 1)

    def test_one_order_never_placed_refuses_all_of_it_and_is_the_one_named(self):
        self.place(NORTHWIND)
        summary = self.send(sent_x12(ONE, ("PO-NEVER", TWO[1])))
        self.assertEqual((summary["accepted"], summary["filed"]), (False, []))
        self.assertEqual(self.shipped("PO-1"), ["0"])
        message = parse(self.sent(schema.ACKNOWLEDGMENT)).groups[0].messages[0]
        # The second PRF, the twelfth segment counting ST, and not the first.
        self.assertEqual((message.find("AK3").get(1), message.find("AK3").get(2),
                          message.find("AK4").get(4)), ("PRF", "12", "PO-NEVER"))


if __name__ == "__main__":
    unittest.main()
