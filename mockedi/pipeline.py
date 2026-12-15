"""What happens when a document arrives, and what goes back.

This is the module that makes the mock a *trading partner* rather than an EDI
parser with a web server bolted on.  An 850 arrives and four things follow it,
in order, each a real document with real control numbers:

    850 in  ->  997 out   the syntax parsed
            ->  855 out   line by line, what the seller will supply
            ->  856 out   what is on the truck
            ->  810 out   what to pay

Each is queued with a delay, so a test can choose between "everything is there
by the time the POST returns" (the default, every delay zero) and "the
acknowledgment comes back in two seconds and the invoice tomorrow", which is
what the real thing does and what your timeout handling was written for.

`advance()` releases whatever is due.  Nothing is released on a timer of its
own, because a test that has to sleep is a test that is slow and flaky; a test
that calls `advance()` is neither.
"""
from __future__ import annotations

import datetime
import json
import sqlite3
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import (ack, charsets, claims, db, documents, edifact, partners,
               profiles, reconcile, remittance, schema, transactions, x12)
from .envelope import (DocumentZone, EdiSyntaxError, Interchange, Seg, local,
                       sniff)
from .transactions import Party
from .validate import (FATAL, ElementFinding, EnvelopeFinding, InterchangeReport,
                       SegmentFinding, validate, validate_message)

PENDING = "pending"
# How much later the `late` partner answers than it otherwise would: an hour.
LATE_MS = 60 * 60 * 1000
# The furthest `advance` will move the clock past the real one, in total.
# Fixed rather than "whatever datetime can still hold": everything written
# after an advance adds to the clock again - a delay, `late`'s hour - and
# converts it to local time, so a clock just short of year 9999 fails anyway,
# only later and somewhere less obvious. A century is past anything a
# scenario needs and keeps every date a four-digit year.
MAX_ADVANCE = datetime.timedelta(days=100 * 365)
READY = "ready"
DELIVERED = "delivered"
COLLECTED = "collected"
FAILED = "failed"

# The order documents leave in, and which behaviours suppress each one.
FOLLOW_UPS = (schema.RESPONSE, schema.DESPATCH, schema.INVOICE)

# What a supplier sends about an order the mock placed, and how to read it.

# The kinds of work a misbehaving *buyer* promises itself when a supplier's
# document arrives (#127). They name rows in `scheduled` beside the seller's
# despatch and invoice, so `/_mock/advance` releases them the same way.
CHANGE_LINE = "buyer-change"
CANCEL_ORDER = "buyer-cancel"
# What a seller promises itself when it confirms a line short of stock: on
# the day the line is scheduled for, the balance is confirmed and a second
# consignment is packed and billed (#335). A kind of its own and not a
# `despatch` waiting days ahead, because work already scheduled is not
# doubled: an 860 raising a shipped line would find that despatch still to
# come, promise nothing, and leave the raised quantity waiting for the
# backorder's date.
BACKORDER = "backorder"

SUPPLIER_DOCUMENTS = {
    schema.RESPONSE: transactions.read_response,
    schema.CHANGE_RESPONSE: transactions.read_change_response,
    schema.DESPATCH: transactions.read_despatch,
    schema.INVOICE: transactions.read_invoice,
}

# Where each of them names the purchase order, for a finding that points at
# it: X12 in a header element, EDIFACT in RFF+ON's second component.
_X12_ORDER_REFERENCE = {"855": ("BAK", 3), "865": ("BCA", 3), "810": ("BIG", 4),
                        "856": ("PRF", 1)}


@dataclass
class Queued:
    """One document the mock has decided to send."""
    id: int
    kind: str
    code: str
    reference: str
    due_at: str
    status: str


@dataclass
class Receipt:
    """What came of an inbound interchange."""
    ok: bool = True
    error: str = ""
    interchange_id: int = 0
    partner: str = ""
    dialect: str = ""
    control: str = ""
    report: Optional[InterchangeReport] = None
    queued: List[Queued] = field(default_factory=list)
    orders: List[str] = field(default_factory=list)
    changes: List[str] = field(default_factory=list)
    change_requests: Dict[str, Any] = field(default_factory=dict)
    change_outcomes: Dict[str, Any] = field(default_factory=dict)
    acknowledged: List[Dict[str, Any]] = field(default_factory=list)
    refusals: List[Dict[str, str]] = field(default_factory=list)
    # What a supplier sent about an order the mock placed, and which order.
    filed: List[Dict[str, str]] = field(default_factory=list)
    # The orders that were refused outright, by number, so that the 855 saying
    # so can be queued after the 997 rather than before it. Mirrors
    # `change_requests`: what arrived, kept until there is somewhere to answer.
    refused_orders: Dict[str, Any] = field(default_factory=dict)

    # An interchange whose whole content is a partner's TA1, read (#360).
    interchange_acknowledged: bool = False

    @property
    def accepted(self) -> bool:
        if self.interchange_acknowledged:
            return self.ok
        return self.ok and bool(self.report) and self.report.accepted > 0


def parse_start(text: str, name: str = "start time") -> datetime.datetime:
    """A `--start-at` value as a moment in the zone it was written in.

    ISO 8601 with a `Z` or an offset. One with neither is refused: read as
    UTC or as the host's zone it would be a guess, and the point of a start
    time is that it means the same on every machine.

    `name` is what the refusals call the value, so `advance?to=` is told
    about `to` and not about a start time it was never given (#341).
    """
    given = (text or "").strip()
    try:
        moment = datetime.datetime.fromisoformat(
            given[:-1] + "+00:00" if given[-1:] in ("Z", "z") else given)
    except ValueError:
        raise ValueError(
            "%s %r is not an ISO 8601 time such as "
            "2026-11-02T09:00:00Z" % (name, text)) from None
    if moment.tzinfo is None:
        raise ValueError(
            "%s %r says no zone; write it with Z or an offset, as "
            "in %sZ or %s+01:00" % (name, text, given, given))
    return moment.replace(tzinfo=DocumentZone(moment.utcoffset()))


def _parse_advance_to(text: str) -> datetime.datetime:
    """`advance?to=` as a moment, refused in words about `to`."""
    try:
        return parse_start(text, name="to")
    except ValueError as error:
        raise ValueError("%s%s" % (error, _plus_hint(text))) from None


def _plus_hint(text: str) -> str:
    """The advice a value whose `+` a query string ate has earned.

    `+` in a query string decodes to a space, so `?to=2026-11-02T10:01:30
    +01:00` arrives as `...30 01:00` and does not parse. Said rather than
    repaired: there is only one character that space could have been, but a
    URL this mock alone accepts is a script that breaks against every other
    server, and `to` is for a script that drives several (#341). Offered
    only where putting the `+` back would in fact have parsed, so a value
    that is wrong some other way is not sent looking for a plus it never
    had.
    """
    head, space, tail = (text or "").rpartition(" ")
    if not space:
        return ""
    try:
        parse_start("%s+%s" % (head, tail))
    except ValueError:
        return ""
    return "; a + offset must be written %2B in a query string"


def start_text(moment: datetime.datetime) -> str:
    """A start time as `--start-at` takes it."""
    text = moment.replace(tzinfo=datetime.timezone(moment.utcoffset())).isoformat()
    return text[:-6] + "Z" if text.endswith("+00:00") else text


def clock_text(moment: datetime.datetime) -> str:
    """The clock as it is reported: in whole seconds as every `at` is, and
    spelt as a start time is, so that a clock in UTC reads as an `at` does."""
    return start_text(moment.replace(microsecond=0))


_EPOCH = datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)


def _microseconds(moment: datetime.datetime) -> int:
    return (moment - _EPOCH) // datetime.timedelta(microseconds=1)


def _unkept(pin) -> datetime.datetime:
    zone = DocumentZone(datetime.timedelta(seconds=pin[1]))
    return (_EPOCH + datetime.timedelta(microseconds=pin[0])).astimezone(zone)


class Pipeline:
    """The mock's own behaviour as a trading partner."""

    def __init__(self, conn: sqlite3.Connection, config):
        self.conn = conn if isinstance(conn, db.UnitOfWork) else db.UnitOfWork(conn)
        self.config = config
        # How far `advance?seconds=` has moved the mock's clock past the real
        # one. Every due time, document date and MDN date reads `now()`, so
        # all of them see the moved clock; a reset puts it back.
        # It is kept in the file as well as here, so a mock restarted on a
        # file database comes back as far ahead as it was stopped (#228).
        self._offset = db.clock_offset(self.conn)
        # Where the clock was pinned at start, if it was (#280): it then
        # reads this plus the advance and never the host's clock, so two
        # runs of one script write the same times.
        self.pin = self._pinned(config)
        # The connection tells everything that writes a stamp what time it
        # is, and it is this clock (#196): `db.now(conn)` anywhere below the
        # pipeline is `self.now()`, moved by the same advance.
        self.conn._conn.clock = self.now
        # Set by the server to the courier that posts documents to partners
        # who have an AS2 URL. Left unset, documents wait in the mailbox,
        # which is what a test without a listener of its own wants.
        self.on_release = None

    # -- identity

    @property
    def us(self) -> Party:
        return partners.us(self.config)

    @property
    def offset(self) -> datetime.timedelta:
        return self._offset

    @offset.setter
    def offset(self, value: datetime.timedelta) -> None:
        # Every change is written down as it is made - an advance, each step
        # of `advance?all`, a reset - so there is no moment at which the file
        # holds stamps from a clock it could not put back.
        self._offset = value
        db.keep_clock_offset(self.conn, value)

    def _pinned(self, config) -> Optional[datetime.datetime]:
        """The start time this mock runs from, checked against its file.

        A file remembers the clock its stamps were written by. Starting it
        on another one - a different start time, or the host's clock for a
        file that was pinned, or a pin for a file that has already traded by
        the host's clock - would put later stamps before earlier ones, so
        each of those is refused and says what the file wants.
        """
        text = getattr(config, "start_at", "") or ""
        kept = db.clock_pin(self.conn)
        if not text:
            if kept is not None:
                raise db.DatabaseError(
                    "%s was started at %s and its clock stands where it was "
                    "left; start it with --start-at %s, or use another file"
                    % (config.db_path, start_text(_unkept(kept)),
                       start_text(_unkept(kept))))
            return None
        start = parse_start(text)
        wanted = (_microseconds(start), int(start.utcoffset().total_seconds()))
        if kept is None:
            if db.has_traded(self.conn):
                raise db.DatabaseError(
                    "%s already holds documents stamped by the host's clock, "
                    "so it cannot be given a start time; --start-at is for a "
                    "new file" % config.db_path)
            db.keep_clock_pin(self.conn, wanted)
        elif kept != wanted:
            raise db.DatabaseError(
                "%s was started at %s, not %s; a file keeps the clock it was "
                "started on. Start it with --start-at %s, or use another file"
                % (config.db_path, start_text(_unkept(kept)), start_text(start),
                   start_text(_unkept(kept))))
        return start

    def keep_pin(self) -> None:
        """Write the start time back into the file, after a reset cleared it."""
        if self.pin is not None:
            db.keep_clock_pin(self.conn, (
                _microseconds(self.pin),
                int(self.pin.utcoffset().total_seconds())))

    def now(self) -> datetime.datetime:
        """The mock's clock: the real time in UTC, plus how far it was advanced.

        Pinned (`--start-at`), it is the start time plus how far it was
        advanced, and it stands still between advances. It then carries the
        zone the start time was written in, which is the zone its documents
        are dated in.

        Aware, and the only clock anything about the conversation reads:
        every `at` as well as every `due_at`, through `db.now(conn)`.
        Everything it ends up written as goes through `db.stamp`, so that the
        string comparisons in `release` and in the `unacknowledged` cutoff
        are between values of the same shape.
        """
        if self.pin is not None:
            return self.pin + self.offset
        return db.utcnow() + self.offset

    # -- inbound

    def receive(self, payload: bytes, transport: str = "http",
                message_id: str = "", mic: str = "",
                charset: str = "", as2_from: str = "") -> List[Receipt]:
        """Read every interchange in the payload and queue the answers.

        One receipt per interchange, in the order they arrived. A payload
        usually holds one, and then this is a list of one; a file from a VAN
        or an SFTP drop may hold several, and each is a separate interchange
        with its own control number, its own acknowledgment and its own
        verdict - one being refused does not touch the others.

        All of it or none of it: an exception anywhere leaves the database as
        it was before the *payload* arrived. Documents released along the way
        are handed to the courier only once that is certain, so it never posts
        one that was rolled back.
        """
        notify, released = self.on_release, []
        if notify is not None:
            self.on_release = released.extend
        try:
            with self.conn.atomic():
                receipts = self._receive_all(payload, transport, message_id, mic,
                                             charset, as2_from)
        finally:
            self.on_release = notify
        if notify is not None and released:
            notify(released)
        return receipts

    def _receive_all(self, payload: bytes, transport: str, message_id: str,
                     mic: str, charset: str = "", as2_from: str = "") -> List[Receipt]:
        """Cut the payload into interchanges, then read each in its own charset.

        `charset` is what the transport said - HTTP's Content-Type - and only
        X12 needs it: an EDIFACT interchange declares its own in UNB.
        """
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
            charset = charset or "utf-8"
        # Viewed as ISO 8859-1 only to be cut: every byte survives the trip.
        view = payload.decode(charsets.BYTES)
        try:
            dialect = sniff(view)
            parts = x12.split(view) if dialect == "X12" else edifact.split(view)
        except EdiSyntaxError as error:
            return [Receipt(ok=False, error=str(error))]
        # The cut leaves out whatever follows the last trailer - usually a
        # newline. It belongs to the last interchange, so that the archived
        # rows put together are exactly the payload that arrived.
        tail = view[sum(len(part) for part in parts):]
        if tail and parts:
            parts[-1] += tail
        out = []
        for part in parts:
            raw = part.encode(charsets.BYTES)
            declared = charsets.declared(dialect, raw, charset)
            out.append(self._receive(charsets.decode(raw, declared), dialect,
                                     transport, message_id, mic, raw, declared,
                                     as2_from))
        return out

    def _receive(self, text: str, dialect: str, transport: str,
                 message_id: str, mic: str, raw: Optional[bytes] = None,
                 charset: str = "", as2_from: str = "") -> Receipt:
        try:
            interchange = (x12.parse(text) if dialect == "X12"
                           else edifact.parse(text))
        except EdiSyntaxError as error:
            return Receipt(ok=False, dialect=dialect, error=str(error))

        partner = partners.get(self.conn, interchange.sender)
        if partner is None:
            return Receipt(ok=False, dialect=dialect, control=interchange.control,
                           error="no trading partner is registered as %r; the "
                                 "interchange sender must match a partner id"
                                 % interchange.sender)
        if (self.config.strict_receiver and interchange.receiver
                and interchange.receiver != self.config.as2_id):
            return Receipt(ok=False, dialect=dialect, partner=partner["id"],
                           control=interchange.control,
                           error="the interchange is addressed to %r, this mock is %r"
                                 % (interchange.receiver, self.config.as2_id))
        if as2_from and as2_from.strip() != interchange.sender:
            # A partner's AS2 id is its interchange id here, as the receipts
            # the mock sends say. One that is not is somebody else posting in
            # that partner's name, and the receipt would go to them (#361).
            return Receipt(ok=False, dialect=dialect, partner=partner["id"],
                           control=interchange.control,
                           error="AS2-From is %r, but the interchange is from %r"
                                 % (as2_from.strip(), interchange.sender))

        # Before it is stored, or it would find itself.
        faults = self._duplicate_fault(partner["id"], interchange)

        interchange_id = self._store_interchange(
            "in", interchange, partner["id"], text, transport, message_id, mic,
            raw, charset)

        role = partners.mock_role(partner)
        report = validate(interchange, strict=partner["behaviour"] == "strict",
                          envelope_faults=faults, role=role,
                          profile=profiles.load(self.conn, partner["id"]))
        if partner["behaviour"] == "reject-ack":
            # A translator misconfigured into refusing everything: every set
            # is rejected in the acknowledgment, and none is acted on. Its
            # acknowledgments of what the mock sent are still read.
            for item in report.messages:
                if item.kind != schema.ACKNOWLEDGMENT:
                    item.accepted, item.refused = False, True
        receipt = Receipt(interchange_id=interchange_id, partner=partner["id"],
                          dialect=dialect, control=interchange.control, report=report)

        for (_group, message), message_report in zip(interchange.messages(),
                                                     report.messages):
            reference = None
            # The shipment or invoice a filed document is, as it was read.
            numbers: Dict[str, str] = {}
            if (message_report.kind in SUPPLIER_DOCUMENTS
                    and message_report.accepted):
                # Only a supplier's can get here: the role table refused the
                # same documents from a customer.
                reference = self._file(partner, message, message_report,
                                       dialect, receipt, interchange.control,
                                       numbers)
            self._record(interchange_id, partner, message, message_report,
                         dialect, reference, numbers)
            if (message_report.kind == schema.ORDER and message_report.accepted):
                order = transactions.read_order(message, dialect)
                if order.po_number:
                    # A buyer may restate a whole order rather than send an
                    # 860, and BEG01 or BGM 1225 says so. That is a change to
                    # an order the mock holds, not a replacement - and when
                    # the mock holds none it is refused as a change to an
                    # unknown order is, not taken as a new one: fulfilling a
                    # cancellation ships what the buyer withdrew (#198).
                    # This partner's own order with the number: another
                    # partner's order with it is a different order (#132).
                    known = documents.order_row(self.conn, order.po_number,
                                                partner["id"])
                    restated = transactions.restated_purpose(order, dialect)
                    if restated:
                        held = [row["line"] for row in documents.order_lines(
                            self.conn, order.po_number, partner["id"])]
                        self._apply_change(
                            partner, transactions.change_from_order(
                                order, held, restated), receipt)
                    elif known is not None and (
                            known["direction"] == documents.PLACED
                            or (known["status"] != documents.RECEIVED
                                and not self.config.allow_duplicates)):
                        # Two ways one number can already be spoken for.
                        #
                        # The mock placed an order under it with this partner
                        # when it was a supplier: recording this one would
                        # replace the mock's own purchase order with one it
                        # received.
                        #
                        # Or this partner's own order under it has been acted
                        # on - shipped, invoiced, cancelled, refused (#165).
                        # An order still only `received` may be restated, and
                        # that is useful; one already fulfilled cannot, because
                        # replacing it starts the fulfilment again and the mock
                        # ships and bills the whole order twice. A retry bug
                        # sends an original a second time, not a change, so
                        # nothing above catches it.
                        #
                        # Refused, rather than accepted and quietly not acted
                        # on, because "pick another number" is the only answer
                        # the sender can do anything with. `--allow-duplicates`
                        # turns that half off with the rest of #44's refusals:
                        # a flag that says "send me the same thing twice" has
                        # to mean it.
                        receipt.refusals.append(
                            {"order": order.po_number,
                             "reason": documents.NUMBER_IN_USE})
                        receipt.refused_orders[order.po_number] = order
                    else:
                        if known is not None:
                            # The order this one replaces was promised a
                            # despatch and an invoice, and this one is about
                            # to be promised its own. Left waiting, the first
                            # pair come due too, and the same shipment is
                            # advised twice (#200).
                            self._withdraw_fulfilment(partner, order.po_number,
                                                      "order restated")
                        documents.record_order(self.conn, partner, order,
                                               self.now())
                        receipt.orders.append(order.po_number)
            elif (message_report.kind == schema.CHANGE and message_report.accepted):
                change = transactions.read_change(message, dialect)
                self._apply_change(partner, change, receipt)
            elif (message_report.kind == schema.REMITTANCE
                  and message_report.accepted):
                # Acknowledged whatever its arithmetic says: what does not
                # add up is a business finding, beside the 997 (#156).
                message_report.disagreements.extend(remittance.record(
                    self.conn, partner, message, dialect, message_report.kind,
                    interchange.control,
                    today=local(self.now()).date()))
            elif (message_report.kind == schema.ACKNOWLEDGMENT
                  and not message_report.envelope_rejected):
                # A receipt for something the mock sent, rather than something
                # for the mock to act on.
                for result in reconcile.apply(self.conn, partner["id"], dialect,
                                              message, interchange.control):
                    receipt.acknowledged.append({
                        "code": result.code, "control": result.control,
                        "groupControl": result.group_control,
                        "status": result.status, "verdict": result.verdict,
                        "note": result.note, "matched": result.matched,
                        "document": result.document_id,
                        "reference": result.reference,
                    })

        if (dialect == "X12" and not interchange.groups
                and not report.interchange_rejected):
            # A TA1 travels with no group round it, so the loop above never
            # meets it: it is read here, against the interchange it names.
            for item in interchange.preamble:
                if item.tag != "TA1":
                    continue
                receipt.interchange_acknowledged = True
                for result in reconcile.apply_ta1(self.conn, partner["id"], item):
                    receipt.acknowledged.append({
                        "code": result.code, "control": result.control,
                        "groupControl": result.group_control,
                        "status": result.status, "verdict": result.verdict,
                        "note": result.note, "matched": result.matched,
                        "document": result.document_id,
                        "reference": result.reference,
                    })

        self._plan(partner, interchange, report, receipt)
        return receipt

    def _duplicate_fault(self, partner_id: str, interchange: Interchange):
        """Refuse an interchange control number this partner has used before.

        A retry bug on the sender's side is common and processing a duplicate
        order is expensive, so a real receiver refuses the second copy in the
        envelope's own words rather than shipping the goods twice. The mock
        can already *produce* that bug with the `duplicate-invoice` behaviour;
        this is the other side of it, which is what a buyer's retry logic
        needs to be tested against.

        Turned off with `--allow-duplicates`, for a test that wants the older
        behaviour of replacing the order.
        """
        if self.config.allow_duplicates or not interchange.control:
            return []
        seen = db.one(self.conn,
                      "SELECT id, at FROM interchange WHERE direction = 'in'"
                      " AND partner = ? AND control = ? ORDER BY id LIMIT 1",
                      (partner_id, interchange.control))
        if seen is None:
            return []
        if interchange.dialect == "X12":
            return [EnvelopeFinding(
                code="025",            # I18: duplicate interchange control number
                tag="ISA", position=13,
                note="interchange control number %s was already received from "
                     "%s at %s" % (interchange.control, partner_id, seen["at"]))]
        return [EnvelopeFinding(
            code="26",                 # 0085: duplicate detected
            tag="UNB", position=5,
            note="interchange control reference %s was already received from "
                 "%s at %s" % (interchange.control, partner_id, seen["at"]))]

    def _file(self, partner: Dict[str, Any], message, message_report,
              dialect: str, receipt: Receipt, interchange_control: str,
              numbers: Dict[str, str]) -> str:
        """Match a supplier's document to the order the mock placed with it.

        One that names an order the mock never placed with this supplier is
        refused - the one business disagreement that is also a 997's business,
        because with no order there is nothing to reconcile the document
        against (#116). Returns the PO number to archive it under, or "" for
        a refused one, which is no order's story.

        A despatch may hold goods of several orders (#355): each is filed
        with its own items, all of them or none, and the first is the one the
        document is archived under.

        A document that is filed is also reconciled against the order (#126):
        where it disagrees goes on `message_report.disagreements`, which
        nothing that decides the 997 reads.

        `numbers` is filled with the supplier's shipment or invoice number
        when the document is filed, for the transaction set to record (#273).
        """
        kind = message_report.kind
        document = SUPPLIER_DOCUMENTS[kind](message, dialect)
        each = [document]
        if kind == schema.DESPATCH and len(document.orders) > 1:
            each = [document.of_order(po_number) for po_number in document.orders]
        unknown = [one.po_number for one in each
                   if not self._placed_with(partner, one.po_number)]
        if not unknown:
            for one in each:
                receipt.filed.append({"kind": kind, "code": message.code,
                                      "control": message.control,
                                      "order": one.po_number})
                message_report.disagreements.extend(claims.record(
                    self.conn, partner, kind, message.code, message.control,
                    interchange_control, one))
                self._promise_buyer_change(partner, kind, one.po_number)
            if kind == schema.DESPATCH:
                numbers["shipment"] = document.shipment_id
            elif kind == schema.INVOICE:
                numbers["invoice"] = document.invoice_number
                numbers["shipment"] = document.shipment_id
            return document.po_number
        message_report.segments.extend(
            _unknown_order(message, dialect, po_number, partner["id"])
            for po_number in unknown)
        message_report.accepted = False
        if not any(code == "5" for code, _ in message_report.set_errors):
            message_report.set_errors.append(("5", "one or more segments in error"))
        return ""

    def _placed_with(self, partner: Dict[str, Any], po_number: str) -> bool:
        """Whether the mock placed this order with this supplier."""
        order = (documents.order_row(self.conn, po_number, partner["id"])
                 if po_number else None)
        return order is not None and order["direction"] == documents.PLACED

    def _record(self, interchange_id: int, partner: Dict[str, Any], message,
                message_report, dialect: str, reference: Optional[str] = None,
                numbers: Optional[Dict[str, str]] = None) -> str:
        """Log one inbound transaction set and what validation made of it."""
        numbers = numbers or {}
        # A set from the wrong direction is archived, as everything received
        # is, but not under the PO number it names: it is not part of that
        # order's story, and ?reference= would otherwise show a stranger's
        # invoice beside it.
        if reference is None:
            reference = ("" if message_report.misdirected
                         else _reference_of(message, dialect, message_report.kind))
        self.conn.execute(
            "INSERT INTO transaction_set (interchange_id, direction, dialect,"
            " partner, code, kind, control, group_control, reference,"
            " shipment_id, invoice_number, accepted, findings, at, seq)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (interchange_id, "in", dialect, partner["id"], message.code,
             message_report.kind, message.control, message_report.group_control,
             reference, numbers.get("shipment", ""), numbers.get("invoice", ""),
             1 if message_report.accepted else 0,
             json.dumps(_findings(message_report)), db.now(self.conn),
             db.next_seq(self.conn)))
        self.conn.commit()
        return reference

    def _apply_change(self, partner, change, receipt: Receipt) -> None:
        """Hand a change to the seller, and remember what it decided.

        A change to an order the partner does not hold, or one already
        invoiced, is refused beside the acknowledgment: it is reported in the
        receipt's `refusals`, and no 865 or ORDRSP is sent for it. A change
        the seller takes is answered line by line, including the lines it
        turns down.
        """
        outcome = documents.apply_change(self.conn, partner, change, self.now())
        if outcome.refused:
            receipt.refusals.append({"order": change.po_number,
                                     "reason": outcome.reason})
            return
        receipt.changes.append(change.po_number)
        receipt.change_requests[change.po_number] = change
        receipt.change_outcomes[change.po_number] = outcome
        if outcome.cancelled:
            # Nothing more will be packed or billed for a cancelled order.
            self._withdraw_fulfilment(partner, change.po_number,
                                      "order cancelled")
            return
        self._schedule_the_difference(partner, change.po_number, self.now())
        self._promise_backorders(partner, change.po_number)

    def _withdraw_fulfilment(self, partner, po_number, note: str) -> None:
        """Close what an order is still waiting for, unkept, and say why.

        The rows stay, marked done with the note, so `/_mock/scheduled?all`
        shows a promise that was withdrawn rather than one that never was.
        Only the packing and the billing: anything else promised against the
        order's number is not this order's fulfilment.
        """
        self.conn.execute(
            "UPDATE scheduled SET done_at = ?, note = ?"
            " WHERE partner = ? AND po_number = ? AND done_at = ''"
            " AND kind IN (?, ?, ?)",
            (db.now(self.conn), note, partner["id"], po_number,
             schema.DESPATCH, schema.INVOICE, BACKORDER))
        self.conn.commit()

    def _promise_backorders(self, partner, po_number) -> None:
        """Promise the balance of every line confirmed short of stock.

        One promise for each date the order's lines are scheduled for, due
        as that day starts where the mock's documents are dated, and none
        where one already waits. Made when the 855 or ORDRSP is decided, so
        `/_mock/scheduled` shows the backorder from the moment the buyer is
        told of it (#335).
        """
        waiting = {row["due_at"] for row in db.rows(
            self.conn, "SELECT due_at FROM scheduled WHERE partner = ?"
                       " AND po_number = ? AND kind = ? AND done_at = ''",
            (partner["id"], po_number, BACKORDER))}
        wanted = [db.stamp(self._start_of(datetime.date.fromisoformat(day)))
                  for day in documents.backorder_dates(self.conn, po_number,
                                                       partner["id"])]
        for due in waiting - set(wanted):
            # A change took the line away, or moved its date: the promise is
            # closed unkept and says so, as a withdrawn despatch does.
            self.conn.execute(
                "UPDATE scheduled SET done_at = ?, note = ? WHERE partner = ?"
                " AND po_number = ? AND kind = ? AND done_at = '' AND due_at = ?",
                (db.now(self.conn), "nothing is waiting for stock that day",
                 partner["id"], po_number, BACKORDER, due))
        for due in wanted:
            if due in waiting:
                continue
            self.conn.execute(
                "INSERT INTO scheduled (partner, po_number, kind, due_at, at, seq)"
                " VALUES (?,?,?,?,?,?)",
                (partner["id"], po_number, BACKORDER, due, db.now(self.conn),
                 db.next_seq(self.conn)))
        self.conn.commit()

    def _start_of(self, day: datetime.date) -> datetime.datetime:
        """The first moment of `day` where the mock's documents are dated.

        The host's zone, or a pinned clock's own: the same reading of the
        clock that put the date on the line (`envelope.local`).
        """
        midnight = datetime.datetime.combine(day, datetime.time.min)
        zone = local(self.now()).tzinfo
        if isinstance(zone, DocumentZone):
            return midnight.replace(tzinfo=zone)
        return midnight.astimezone()

    def _release_backorder(self, partner, row, moment, receipt) -> None:
        """Keep a backorder: confirm the balance, and have it packed and billed.

        Exactly what an 865 raising a shipped line does from here on
        (`_schedule_the_difference`, #222), so the balance is a second
        consignment with a shipment number, an 856, an invoice number and an
        810 of its own, and nothing about it can be taken for the first one
        arriving again. With the default delays of zero both are due now and
        are kept before this returns.
        """
        due = datetime.datetime.strptime(
            row["due_at"], "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=datetime.timezone.utc)
        # The day the promise was for, even if the clock was not allowed to
        # reach it (#203): the promise is being kept, so the stock is in.
        day = max(local(moment).date(),
                  local(due.astimezone(local(moment).tzinfo)).date())
        if not documents.release_backorders(self.conn, row["po_number"],
                                            partner["id"], day):
            return
        before = self.conn.execute(
            "SELECT COALESCE(MAX(id), 0) FROM scheduled").fetchone()[0]
        self._schedule_the_difference(partner, row["po_number"], moment)
        # Only what was just promised, and not `run_due` again: the caller
        # is part-way through its own list of what is due, and anything on
        # it kept from here would be kept a second time when it got there.
        for made in db.rows(
                self.conn, "SELECT * FROM scheduled WHERE id > ? AND done_at = ''"
                           " AND due_at <= ? ORDER BY due_at, id",
                (before, db.stamp(moment))):
            self.conn.execute("UPDATE scheduled SET done_at = ? WHERE id = ?",
                              (db.now(self.conn), made["id"]))
            self.conn.commit()
            self._fulfil(made, moment, receipt)

    def _schedule_the_difference(self, partner, po_number, moment) -> None:
        """Keep what a change confirmed: pack and bill it if nothing will.

        A change that raises a shipped line, adds a line after despatch, or
        revives a cancelled or rejected order confirms goods no scheduled
        work is left to pack. The 865 has promised them, so a despatch and an
        invoice are scheduled for the difference - a second consignment, with
        an 856 and an 810 of its own. Work already scheduled is not doubled:
        a despatch still to come packs whatever is confirmed by then.

        An invoice still to come bills it too - unless it comes due before
        the new despatch does. That is the first consignment's invoice, and
        left to bill the second it would bill goods nobody has advised
        (#222). The second consignment is promised an invoice of its own
        then, and `_fulfil` leaves the packing to the despatch.
        """
        lines = documents.order_lines(self.conn, po_number, partner["id"])
        if not any(transactions.number(row["confirmed"])
                   > transactions.number(row["shipped"]) for row in lines):
            return
        # The latest each kind is due: the last invoice waiting is the one
        # that would bill whatever is packed by then.
        waiting = {row["kind"]: row["due_at"] for row in db.rows(
            self.conn, "SELECT kind, due_at FROM scheduled WHERE partner = ?"
                       " AND po_number = ? AND done_at = '' ORDER BY due_at, id",
            (partner["id"], po_number))}
        skip = set(waiting)
        if (schema.INVOICE in waiting and schema.DESPATCH not in waiting
                and partner["behaviour"] != "out-of-order"):
            despatch_due = db.stamp(moment + datetime.timedelta(
                milliseconds=self.config.despatch_delay_ms))
            if waiting[schema.INVOICE] <= despatch_due:
                skip.discard(schema.INVOICE)
        self._schedule_fulfilment(partner, po_number, moment, skip=skip)

    # -- planning the answers

    def _plan(self, partner: Dict[str, Any], interchange: Interchange,
              report: InterchangeReport, receipt: Receipt) -> None:
        behaviour = partner["behaviour"]
        if behaviour == "no-ack":
            # The partner that says nothing. Everything below is skipped on
            # purpose: this is the failure that is hardest to test against a
            # real system, because a real system does not fail on request.
            return

        moment = self.now()
        self._queue_acknowledgment(partner, interchange, report, receipt, moment)

        for po_number in receipt.orders:
            order = documents.order_row(self.conn, po_number, partner["id"])
            if order is None:
                continue
            if behaviour == "out-of-order" and any(
                    transactions.number(row["confirmed"]) > 0
                    for row in documents.order_lines(self.conn, po_number,
                                                     partner["id"])):
                # The response waits until the goods have shipped; see
                # _fulfil. An order with nothing to ship has no despatch to
                # wait for, and is answered now.
                self._schedule_fulfilment(partner, po_number, moment)
                self._promise_backorders(partner, po_number)
                continue
            self._queue_response(partner, order, receipt, moment)
            if behaviour == "reject-all":
                continue
            self._schedule_fulfilment(partner, po_number, moment)
            self._promise_backorders(partner, po_number)

        for po_number, refused in receipt.refused_orders.items():
            # After the acknowledgment, like every other answer: the 997 says
            # the syntax was read, and the 855 says the order was not taken.
            self._queue_refusal(partner, refused, receipt,
                                documents.NUMBER_IN_USE, moment)

        for po_number in receipt.changes:
            order = documents.order_row(self.conn, po_number, partner["id"])
            if order is not None:
                self._queue_change_response(partner, order, po_number, receipt,
                                            moment)

        self.release(moment, receipt)

    def _queue_acknowledgment(self, partner, interchange, report, receipt,
                              moment) -> None:
        dialect = interchange.dialect
        delay = self.config.ack_delay_ms
        if dialect == "X12":
            # A TA1 when ISA14 asks for one, and whenever the envelope itself
            # is at fault, asked or not: that is the only place to say so.
            if interchange.ack_requested or report.interchange_findings:
                self._send_interchange_acknowledgment(
                    partner, interchange, report, receipt, moment, delay)
            if report.interchange_rejected:
                # Nothing inside a refused envelope was read, so there is no
                # group to acknowledge. The TA1 is the whole answer.
                return
            answers_itself = schema.lookup("X12", schema.set_code(
                "X12", schema.ACKNOWLEDGMENT)).group
            said = ack.trailer_counts(interchange)
            for functional_id, control, version, messages in ack.group_reports(
                    interchange, report):
                if functional_id == answers_itself:
                    # A 997 is never acknowledged with a 997: two systems that
                    # both did so would answer each other for ever.
                    continue
                body = ack.functional_acknowledgment(
                    functional_id, control, version, messages,
                    report.group_errors.get((functional_id, control), []),
                    carries_version=self._x12_version(partner) >= "005010",
                    included=said.get((functional_id, control), ""))
                self._send(partner, schema.ACKNOWLEDGMENT, body, interchange.control,
                           receipt, moment, delay, dialect="X12")
        else:
            # Nor is a CONTRL answered by a CONTRL. One travelling with
            # business messages is left out of the UCMs; an interchange of
            # nothing else gets no answer at all.
            messages = [m for m in report.messages
                        if m.kind != schema.ACKNOWLEDGMENT]
            if report.messages and not messages:
                return
            body = ack.syntax_report(interchange, report, messages)
            self._send(partner, schema.ACKNOWLEDGMENT, body, interchange.control,
                       receipt, moment, delay, dialect="EDIFACT")

    def _queue_refusal(self, partner, order, receipt, reason: str,
                       moment) -> None:
        """Answer an order the mock will not take, having stored none of it.

        A refusal is still an answer: the 855 rejects every line and says why,
        which is what a real seller sends and what a buyer's own retry logic
        waits for. Nothing was written to the database - that is the whole
        point - so the response is built from the order that arrived rather
        than from a stored row.
        """
        rows = [{"line": line.number, "sku": line.sku, "upc": line.upc,
                 "description": line.description,
                 "quantity": transactions.quantity_text(line.quantity),
                 "uom": line.uom,
                 "price": transactions.unit_price(line.price),
                 "confirmed": "0", "status": transactions.REJECTED,
                 "reason": reason, "scheduled_on": ""}
                for line in order.lines]
        # The ship-to the buyer named, carried through: an 855 that refuses an
        # order still addresses the order it was sent, and leaving it out
        # writes an N1*ST with nothing in it.
        ship_to = order.ship_to
        stub = {"po_number": order.po_number,
                "ordered_on": (order.ordered_on.isoformat()
                               if order.ordered_on else ""),
                "currency": order.currency, "seller_order": "",
                "ship_to_name": ship_to.name, "ship_to_id": ship_to.identifier,
                "ship_to_street": ship_to.street, "ship_to_city": ship_to.city,
                "ship_to_region": ship_to.region,
                "ship_to_postal": ship_to.postal,
                "ship_to_country": ship_to.country}
        body = transactions.write_response(partner["dialect"], self.us, partner,
                                          stub, rows, moment)
        self._send(partner, schema.RESPONSE, body, order.po_number, receipt,
                   moment, self.config.response_delay_ms)

    def _queue_response(self, partner, order, receipt, moment) -> None:
        lines = documents.order_lines(self.conn, order["po_number"], order["partner"])
        body = transactions.write_response(
            partner["dialect"], self.us, partner, order, lines, moment)
        self._send(partner, schema.RESPONSE, body, order["po_number"], receipt,
                   moment, self.config.response_delay_ms)

    def _schedule_fulfilment(self, partner, po_number, moment,
                             skip: Sequence[str] = ()) -> None:
        """Promise to pack and to invoice, without doing either yet.

        The work is scheduled rather than done, because a despatch delay has
        to postpone the *packing* and not merely the posting.  A shipment
        created the instant the order arrives cannot reflect a change that
        arrives a minute later - and refusing every change would not be
        fidelity, it would be an artefact of having done the work too early.

        With the default delays of zero both promises come due immediately and
        are kept before the request returns, so nothing about the simple case
        changes.
        """
        work = [(schema.DESPATCH, self.config.despatch_delay_ms),
                (schema.INVOICE, self.config.invoice_delay_ms)]
        if partner["behaviour"] == "no-invoice":
            work = work[:1]
        elif partner["behaviour"] == "out-of-order":
            # The invoice first, due with the despatch: whichever runs first
            # packs, so the 810 goes out before the 856 advises the same
            # consignment.
            work = [(schema.INVOICE, self.config.despatch_delay_ms),
                    (schema.DESPATCH, self.config.despatch_delay_ms)]
        for kind, delay in work:
            if kind in skip:
                continue
            due = moment + datetime.timedelta(milliseconds=delay)
            self.conn.execute(
                "INSERT INTO scheduled (partner, po_number, kind, due_at, at, seq)"
                " VALUES (?,?,?,?,?,?)",
                (partner["id"], po_number, kind, db.stamp(due), db.now(self.conn),
                 db.next_seq(self.conn)))
        self.conn.commit()

    # What a misbehaving buyer does when a supplier's document arrives: the
    # behaviour that answers it, and the kind of change it promises (#127).
    BUYER_CHANGES = {
        "change-after-confirm": (schema.RESPONSE, CHANGE_LINE),
        "cancel-late": (schema.DESPATCH, CANCEL_ORDER),
    }

    def _promise_buyer_change(self, partner: Dict[str, Any], kind: str,
                              po_number: str) -> None:
        """Promise the 860 a misbehaving buyer sends back at this document.

        A promise rather than a send, for the reason the whole `scheduled`
        table exists: it is released by `/_mock/advance` like everything else,
        so a test never sleeps, and the row is written inside the interchange's
        transaction - a failure later takes the promise with it, instead of
        leaving the mock owing an 860 for an interchange that never happened.

        Once only. A supplier that corrects its 855, or advises a second
        consignment, has not earned a second change; a buyer sends one.
        """
        wanted = self.BUYER_CHANGES.get(partner["behaviour"])
        if wanted is None or wanted[0] != kind:
            return
        promised = self.conn.execute(
            "SELECT 1 FROM scheduled WHERE partner = ? AND po_number = ?"
            " AND kind = ?", (partner["id"], po_number, wanted[1])).fetchone()
        if promised is not None:
            return
        self.conn.execute(
            "INSERT INTO scheduled (partner, po_number, kind, due_at, at, seq)"
            " VALUES (?,?,?,?,?,?)",
            (partner["id"], po_number, wanted[1], db.stamp(self.now()),
             db.now(self.conn), db.next_seq(self.conn)))

    def _send_buyer_change(self, row, moment,
                           receipt: Optional[Receipt] = None) -> None:
        """Keep one of those promises: write the 860 or ORDCHG and send it.

        It goes through `documents.change_placed`, so the order is changed in
        the same way a change asked for over `/_mock/purchase/<po>/change`
        changes it, and the mock's own view of what it asked for stays true.
        """
        partner = partners.get(self.conn, row["partner"])
        if partner is None:
            return
        po_number = row["po_number"]
        order = documents.order_row(self.conn, po_number, partner["id"])
        if order is None or order["status"] == "cancelled":
            return
        if row["kind"] == CANCEL_ORDER:
            request: Dict[str, Any] = {"cancel": True}
        else:
            lines = documents.order_lines(self.conn, po_number, partner["id"])
            first = next((line for line in lines
                          if transactions.number(line["quantity"]) > 1), None)
            if first is None:
                return
            request = {"lines": [{"line": first["line"], "action": "change",
                                  "quantity": str(int(
                                      transactions.number(first["quantity"]) // 2))}]}
        try:
            change = documents.change_placed(self.conn, po_number, partner["id"],
                                             request, moment)
        except (documents.Refused, LookupError):
            return
        order = documents.order_row(self.conn, po_number, partner["id"])
        body = transactions.write_change(partner["dialect"], self.us, partner,
                                         order, change, moment)
        self._send(partner, schema.CHANGE, body, po_number, receipt, moment,
                   promise=int(row["id"]))

    def _fulfil(self, row, moment, receipt: Optional[Receipt] = None) -> None:
        """Keep one promise: pack the goods, or bill for them.

        A receipt is threaded through so that a document produced while
        answering a request still appears in that request's summary - with
        the default delays of zero, that is every document.
        """
        partner = partners.get(self.conn, row["partner"])
        if partner is None:
            return
        po_number = row["po_number"]
        # What is packed, billed and sent below is done in keeping this
        # promise, and says so (#211).
        promise = int(row["id"])

        if row["kind"] in (CHANGE_LINE, CANCEL_ORDER):
            self._send_buyer_change(row, moment, receipt)
            return

        if row["kind"] == BACKORDER:
            self._release_backorder(partner, row, moment, receipt)
            return

        if row["kind"] == schema.DESPATCH:
            shipment = documents.create_shipment(self.conn, po_number,
                                                 partner["id"], moment, promise)
            if shipment is None:
                return
            order = documents.order_row(self.conn, po_number, partner["id"])
            lines = documents.consignment_lines(self.conn, shipment["shipment_id"])
            body = transactions.write_despatch(
                partner["dialect"], self.us, partner, order, lines, shipment,
                moment)
            self._send(partner, schema.DESPATCH, body, po_number, receipt, moment,
                       shipment=shipment["shipment_id"], promise=promise)
            if partner["behaviour"] == "out-of-order" and not self._sent(
                    partner["id"], schema.RESPONSE, po_number):
                self._queue_response(partner, order, receipt, moment)
            return

        # Anything confirmed and not yet packed is packed now, the way a
        # seller who ships and invoices in one motion does: an invoice due
        # before the despatch, or before the second consignment of a quantity
        # raised after the first. The despatch, when it comes, advises that
        # consignment rather than packing another.
        #
        # Unless a despatch and a later invoice are both still promised: then
        # what is unpacked is a second consignment with its own 856 and 810
        # to come, and this invoice bills what has shipped and no more (#222).
        if not self._packing_is_promised(partner, po_number):
            documents.create_shipment(self.conn, po_number, partner["id"],
                                      moment, promise)
        for shipment in documents.uninvoiced_shipments(self.conn, po_number,
                                                       partner["id"]):
            invoice = documents.create_invoice(
                self.conn, po_number, partner["id"], shipment["shipment_id"],
                moment, self.config.tax_rate, promise)
            if invoice is None:
                continue
            order = documents.order_row(self.conn, po_number, partner["id"])
            lines = documents.consignment_lines(self.conn, shipment["shipment_id"])
            body = transactions.write_invoice(
                partner["dialect"], self.us, partner, order, lines, invoice,
                shipment, moment)
            numbers = {"invoice": invoice["invoice_number"],
                       "shipment": invoice["shipment_id"], "promise": promise}
            self._send(partner, schema.INVOICE, body, po_number, receipt, moment,
                       **numbers)
            if partner["behaviour"] == "duplicate-invoice":
                # The same invoice number, sent twice, a few moments apart: a
                # partner with a retry bug, which is where duplicate-payment
                # incidents come from.
                self._send(partner, schema.INVOICE, body, po_number, receipt,
                           moment, 1000, note="duplicate of the invoice above",
                           **numbers)

    def _packing_is_promised(self, partner, po_number) -> bool:
        """Whether a despatch and an invoice after it still wait for the order.

        `out-of-order` is the invoice going first, so it never waits.

        The invoice asking is not counted, because `run_due` marks a promise
        done before it is kept. If that order ever changes, an invoice would
        see itself waiting, leave the packing to the despatch, and nothing
        would bill what the despatch then packed.
        """
        if partner["behaviour"] == "out-of-order":
            return False
        waiting = {row["kind"] for row in db.rows(
            self.conn, "SELECT kind FROM scheduled WHERE partner = ?"
                       " AND po_number = ? AND done_at = ''",
            (partner["id"], po_number))}
        return schema.DESPATCH in waiting and schema.INVOICE in waiting

    def _queue_change_response(self, partner, order, po_number, receipt,
                               moment) -> None:
        """Answer the change, line by line, about the lines it asked about.

        The answer is about the *change*, not about the order: a line the
        seller refused to alter is reported refused here while the stored
        order keeps the quantity it already had. Reporting the order's state
        instead would tell the buyer its request succeeded.
        """
        change = receipt.change_requests.get(po_number)
        outcome = receipt.change_outcomes.get(po_number)
        stored = {row["line"]: row for row in
                  documents.order_lines(self.conn, po_number, partner["id"])}
        lines = []
        for entry in (outcome.lines if outcome else []):
            row = dict(stored.get(entry["line"], {}))
            if not row:
                row = {"line": entry["line"], "sku": "", "upc": "",
                       "description": "", "quantity": "0", "uom": "EA",
                       "price": "0.00", "confirmed": "0", "scheduled_on": ""}
            row["status"] = entry["status"]
            row["reason"] = entry["reason"]
            row["change_action"] = entry["action"]
            if entry["status"] == transactions.REJECTED:
                row["confirmed"] = "0"
            lines.append(row)
        if not lines:
            lines = list(stored.values())
        body = transactions.write_change_response(
            partner["dialect"], self.us, partner, order, lines, change, moment)
        self._send(partner, schema.CHANGE_RESPONSE, body, po_number, receipt,
                   moment, self.config.response_delay_ms)

    # -- outbound

    def _send(self, partner: Dict[str, Any], kind: str, body: Sequence[Seg],
              reference: str, receipt: Optional[Receipt],
              moment: datetime.datetime, delay_ms: int = 0,
              dialect: str = "", note: str = "", shipment: str = "",
              invoice: str = "", promise: int = 0) -> Queued:
        """Envelope a document, number it, and put it in the queue.

        `shipment` and `invoice` are the consignment and the invoice the
        document was written from, for the timeline to name (#273), and
        `promise` the promise it is sent in keeping, if any (#211).
        """
        delay_ms += self._lateness(partner)
        dialect = dialect or partner["dialect"]
        code = schema.set_code(dialect, kind)
        definition = schema.lookup(dialect, code)
        partner_id = partner["id"]

        control = str(db.next_number(self.conn, "transaction", partner_id))
        interchange_control = str(db.next_number(self.conn, "interchange", partner_id))
        group_control = ""
        # What goes on the wire, not what was drawn from the range: ST02 is
        # padded to four digits, and an acknowledgment will quote it back
        # exactly as it was written.
        set_control = control

        if dialect == "X12":
            group_control = str(db.next_number(self.conn, "group", partner_id))
            version = self._x12_version(partner)
            set_control = control.rjust(4, "0")
            message = x12.message(code, set_control, body, version)
            self._corrupt(partner, kind, message)
            interchange = x12.wrap(
                [message], self.config.as2_id, partner_id, interchange_control,
                group_control, definition.group,
                sender_qualifier=self.config.qualifier,
                receiver_qualifier=partner["qualifier"], version=version,
                interchange_version="00501" if version.startswith("005") else "00401",
                moment=moment, test=bool(partner["test"]))
            payload = x12.render(interchange, newline=self.config.pretty)
        else:
            # CONTRL is a service message: its UNH names the syntax
            # version (D:3:UN), not the directory the partner trades in.
            if kind == schema.ACKNOWLEDGMENT:
                version = definition.version
            else:
                version = partner["version"] if ":" in partner["version"] else "D:96A:UN"
            message = edifact.message(code, control, body, version)
            self._corrupt(partner, kind, message)
            interchange = edifact.wrap(
                [message], self.config.as2_id, partner_id, interchange_control,
                sender_qualifier=self.config.qualifier,
                receiver_qualifier=partner["qualifier"], moment=moment,
                # The syntax the partner is set to, not the one the mock
                # happens to default to. `render` fits every value to the
                # character set this declares (#199), so a UNOY partner keeps
                # the characters a UNOC answer used to substitute away (#263).
                syntax=partner["syntax"] or "UNOC",
                test=bool(partner["test"]))
            payload = edifact.render(interchange, newline=self.config.pretty)

        return self._enqueue(partner_id, dialect, code, kind, reference, payload,
                             interchange_control, group_control, set_control,
                             receipt, moment, delay_ms, note, shipment, invoice,
                             promise)

    @staticmethod
    def _lateness(partner) -> int:
        """What `late` adds to every delay: an hour, past any chase-up window
        worth the name, and on top of whatever the mock is configured with."""
        return LATE_MS if partner["behaviour"] == "late" else 0

    @staticmethod
    def _corrupt(partner, kind: str, message) -> None:
        """`corrupt`: a business document whose trailer miscounts by one.

        The one fault chosen, so a test knows what to expect: SE01 or UNT's
        count, which the receiving translator checks first and rejects the
        set for. The mock's acknowledgments are left intact - a corrupt 997
        would test something else entirely.
        """
        if partner["behaviour"] != "corrupt" or kind in (
                schema.ACKNOWLEDGMENT, schema.INTERCHANGE_ACKNOWLEDGMENT):
            return
        trailer = message.segments[-1]
        trailer.elements[0] = str(int(trailer.elements[0]) + 1)

    def _sent(self, partner_id: str, kind: str, reference: str) -> bool:
        return db.one(self.conn,
                      "SELECT id FROM outbound WHERE partner = ? AND kind = ?"
                      " AND reference = ? LIMIT 1",
                      (partner_id, kind, reference)) is not None

    @staticmethod
    def _x12_version(partner) -> str:
        """The X12 version the mock writes to a partner: its own, if the
        dictionary has it, and otherwise the one every set is declared at."""
        version = partner["version"] or ""
        return version if schema.supports("X12", version) else schema.VERSIONS["X12"][0]

    def _send_interchange_acknowledgment(self, partner: Dict[str, Any],
                                         interchange: Interchange,
                                         report: InterchangeReport,
                                         receipt: Optional[Receipt],
                                         moment: datetime.datetime,
                                         delay_ms: int = 0) -> Queued:
        """A TA1, in an interchange of its own with no functional group."""
        delay_ms += self._lateness(partner)
        partner_id = partner["id"]
        control = str(db.next_number(self.conn, "interchange", partner_id))
        version = interchange.version if interchange.version in ("00401", "00501") \
            else "00401"
        envelope = x12.wrap(
            [], self.config.as2_id, partner_id, control, "", "",
            sender_qualifier=self.config.qualifier,
            receiver_qualifier=partner["qualifier"], interchange_version=version,
            moment=moment, test=bool(partner["test"]))
        envelope.groups = []
        payload = x12.render(envelope, newline=self.config.pretty,
                             preamble=[ack.interchange_acknowledgment(interchange,
                                                                      report)])
        return self._enqueue(partner_id, "X12", "TA1",
                             schema.INTERCHANGE_ACKNOWLEDGMENT, interchange.control,
                             payload, control, "", "", receipt, moment, delay_ms)

    def _enqueue(self, partner_id: str, dialect: str, code: str, kind: str,
                 reference: str, payload: str, interchange_control: str,
                 group_control: str, set_control: str,
                 receipt: Optional[Receipt], moment: datetime.datetime,
                 delay_ms: int = 0, note: str = "", shipment: str = "",
                 invoice: str = "", promise: int = 0) -> Queued:
        message_id = "<%s.%s@%s>" % (
            db.next_number(self.conn, "message"), code, self.config.as2_id)
        due = moment + datetime.timedelta(milliseconds=delay_ms)
        cursor = self.conn.execute(
            "INSERT INTO outbound (partner, dialect, code, kind, reference,"
            " payload, message_id, control, group_control, set_control,"
            " shipment_id, invoice_number, promise_id, status, due_at, note,"
            " at, seq) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (partner_id, dialect, code, kind, reference, payload, message_id,
             interchange_control, group_control, set_control, shipment, invoice,
             promise, PENDING, db.stamp(due), note, db.now(self.conn),
             db.next_seq(self.conn)))
        self.conn.commit()

        queued = Queued(id=int(cursor.lastrowid), kind=kind, code=code,
                        reference=reference, due_at=db.stamp(due), status=PENDING)
        if receipt is not None:
            receipt.queued.append(queued)
        return queued

    def send_document(self, partner_id: str, kind: str, po_number: str = "",
                      delay_ms: int = 0, shipment_id: str = "") -> Queued:
        """Send a document on demand, outside the usual choreography.

        `/_mock/send` uses this: it is how a test gets an invoice sent again,
        or an unsolicited despatch advice, without arranging the whole order
        first.

        It *writes* a document, now, from the order as it stands: a new
        interchange with new control numbers, dated now, and saying what the
        order says today - a quantity ordered that a change has since raised
        is the raised one. Sending the bytes that went out before, unchanged,
        is `redeliver`'s job (`/_mock/outbox/<id>/retry`).

        A despatch advice or an invoice is about one consignment, and is
        written from that consignment's lines, as the original was (#201):
        the order's lines carry running totals over every consignment, and a
        replay written from them billed the whole order's quantity against
        one shipment's total. `shipment_id` names the consignment; without it
        the latest is meant.
        """
        partner = partners.require(self.conn, partner_id)
        moment = self.now()
        if kind == schema.ACKNOWLEDGMENT:
            raise ValueError("an acknowledgment answers an interchange; send the "
                             "interchange instead")
        order = (documents.order_row(self.conn, po_number, partner_id)
                 if po_number else None)
        if order is None:
            # Sending one partner's order to another is not a scenario, it is
            # a mistake - and a mock that performed it would let a test prove
            # something that could never happen on a real connection.
            others = [row["partner"] for row in
                      documents.orders_numbered(self.conn, po_number)]
            raise ValueError(
                "%s has no purchase order %r%s"
                % (partner_id, po_number,
                   "; %s does" % " and ".join(others) if others else ""))
        if order["direction"] == documents.PLACED:
            raise ValueError("purchase order %s is one the mock placed; the "
                             "supplier answers it, not the mock" % po_number)
        lines = documents.order_lines(self.conn, po_number, partner_id)
        numbers: Dict[str, str] = {}

        if kind == schema.RESPONSE:
            body = transactions.write_response(
                partner["dialect"], self.us, partner, order, lines, moment)
        elif kind == schema.DESPATCH:
            shipment = self._consignment(partner_id, po_number, shipment_id) or \
                documents.create_shipment(self.conn, po_number, partner_id,
                                          moment) or {}
            order = documents.order_row(self.conn, po_number, partner_id)
            body = transactions.write_despatch(
                partner["dialect"], self.us, partner, order,
                self._lines_of(shipment, po_number, partner_id), shipment, moment)
            numbers = {"shipment": shipment.get("shipment_id", "")}
        elif kind == schema.INVOICE:
            shipment = self._consignment(partner_id, po_number, shipment_id)
            # The invoice asked for: the named consignment's, or the latest.
            # Then the consignment is the one that invoice bills, which is
            # not always the latest - the latest may not be billed yet.
            invoice = db.one(
                self.conn, "SELECT * FROM invoice WHERE partner = ? AND po_number = ?"
                           + (" AND shipment_id = ?" if shipment_id else "")
                           + " ORDER BY rowid DESC LIMIT 1",
                (partner_id, po_number) + ((shipment_id,) if shipment_id else ()))
            if invoice is None:
                invoice = documents.create_invoice(
                    self.conn, po_number, partner_id, shipment.get("shipment_id", ""),
                    moment, self.config.tax_rate)
            if invoice is None:
                raise ValueError("nothing has shipped against %r, so there is "
                                 "nothing to invoice" % po_number)
            shipment = documents.shipment_row(
                self.conn, invoice["shipment_id"]) or shipment
            order = documents.order_row(self.conn, po_number, partner_id)
            body = transactions.write_invoice(
                partner["dialect"], self.us, partner, order,
                self._lines_of(shipment, po_number, partner_id), invoice,
                shipment, moment)
            numbers = {"invoice": invoice["invoice_number"],
                       "shipment": invoice["shipment_id"]}
        else:
            raise ValueError("unknown document kind %r; known: %s"
                             % (kind, ", ".join(FOLLOW_UPS)))

        queued = self._send(partner, kind, body, po_number, None, moment, delay_ms,
                            **numbers)
        self.release(self.now())
        return queued

    def _consignment(self, partner_id: str, po_number: str,
                     shipment_id: str) -> Dict[str, Any]:
        """The consignment a document on demand is about: the one named, or
        the latest, or `{}` when nothing has shipped."""
        if not shipment_id:
            return documents.latest_shipment(self.conn, po_number, partner_id)
        shipment = documents.shipment_row(self.conn, shipment_id)
        if (shipment is None or shipment["partner"] != partner_id
                or shipment["po_number"] != po_number):
            known = [row["shipment_id"] for row in db.rows(
                self.conn, "SELECT shipment_id FROM shipment WHERE partner = ?"
                           " AND po_number = ? ORDER BY rowid",
                (partner_id, po_number))]
            raise ValueError(
                "purchase order %s has no shipment %r%s"
                % (po_number, shipment_id,
                   "; it has %s" % " and ".join(known) if known
                   else "; nothing has shipped against it"))
        return shipment

    def _lines_of(self, shipment: Dict[str, Any], po_number: str,
                  partner_id: str) -> List[Dict[str, Any]]:
        """The lines a consignment carried, with its own quantities; the
        order's, for a despatch advice sent with nothing shipped."""
        if shipment.get("shipment_id"):
            return documents.consignment_lines(self.conn, shipment["shipment_id"])
        return documents.order_lines(self.conn, po_number, partner_id)

    # -- buying

    def place(self, partner_id: str, request: Dict[str, Any]) -> Tuple[Dict, Queued]:
        """Place an order with a supplier: store it, and send the 850 or ORDERS.

        It goes through `_send` like anything else the mock writes, so delays,
        `as2_url` delivery, the pickup directory and `/_mock/outbox` treat it
        as they treat an 855.
        """
        partner = self._supplier(partner_id)
        moment = self.now()
        # One unit of work, so that an order the document cannot carry leaves
        # nothing behind: not the order, and not its number used up.
        with self.conn.atomic():
            order = documents.place_order(self.conn, partner, self.us, request,
                                          moment)
            body = transactions.write_order(
                partner["dialect"], self.us, partner, order,
                documents.order_lines(self.conn, order["po_number"], partner["id"]),
                moment)
            self._refuse_unsendable(partner, schema.ORDER, body)
        queued = self._send(partner, schema.ORDER, body, order["po_number"], None,
                            moment)
        if partner["behaviour"] == "duplicate-order":
            # The same order number, sent twice a moment apart: a buyer with a
            # retry bug, and the mirror of `duplicate-invoice` (#127). The
            # supplier must fulfil it once.
            self._send(partner, schema.ORDER, body, order["po_number"], None,
                       moment, 1000, note="duplicate of the order above")
        self.release(self.now())
        return order, queued

    def _refuse_unsendable(self, partner: Dict[str, Any], kind: str,
                           body: Sequence[Seg]) -> None:
        """Refuse a document the mock's own dictionary would reject (#206).

        The check is the validator itself, run on the document as it would
        be sent to this partner, so it cannot drift from what
        `/_mock/validate` says about the same bytes afterwards.
        """
        dialect = partner["dialect"]
        code = schema.set_code(dialect, kind)
        if dialect == "X12":
            message = x12.message(code, "0001", body, self._x12_version(partner))
        else:
            version = partner["version"] if ":" in partner["version"] else "D:96A:UN"
            message = edifact.message(code, "1", body, version)
        problems = transactions.unsendable(
            message, validate_message(message, dialect))
        if problems:
            raise documents.Refused(problems)

    def change_placed(self, po_number: str, partner_id: str,
                      request: Dict[str, Any]) -> Tuple[Dict, Queued]:
        """Change or cancel an order the mock placed, and send the 860 or ORDCHG."""
        order = documents.order_row(self.conn, po_number, partner_id)
        if order is None or order["direction"] != documents.PLACED:
            raise LookupError("the mock placed no purchase order %r with %s"
                              % (po_number, partner_id))
        partner = self._supplier(partner_id)
        moment = self.now()
        with self.conn.atomic():
            change = documents.change_placed(self.conn, po_number, partner_id,
                                             request, moment)
            order = documents.order_row(self.conn, po_number, partner_id)
            # The supplier's own number for the order, once its 855 has given
            # one: BCH09 is where a buyer quotes it back (#232). Only for the
            # document - the order's row is the mock's record, not theirs.
            change.seller_order = claims.sellers_order(self.conn, partner_id,
                                                       po_number)
            body = transactions.write_change(partner["dialect"], self.us, partner,
                                             order, change, moment)
            self._refuse_unsendable(partner, schema.CHANGE, body)
        queued = self._send(partner, schema.CHANGE, body, po_number, None, moment)
        self.release(self.now())
        return order, queued

    def _supplier(self, partner_id: str) -> Dict[str, Any]:
        partner = partners.require(self.conn, partner_id)
        if partners.mock_role(partner) != schema.BUYER:
            raise documents.Refused(["the mock sells to %s; it does not order "
                                     "from it" % partner_id])
        return partner

    # -- the queue

    def run_due(self, moment: Optional[datetime.datetime] = None,
                receipt: Optional[Receipt] = None) -> List[int]:
        """Do the work that has come due, before releasing anything.

        Ordered by due time and then by the order it was promised, so the
        despatch is packed before the invoice is written even when both come
        due at the same instant.
        """
        when = (moment or self.now())
        rows = db.rows(self.conn,
                       "SELECT * FROM scheduled WHERE done_at = '' AND due_at <= ?"
                       " ORDER BY due_at, id", (db.stamp(when),))
        done: List[int] = []
        for row in rows:
            self.conn.execute("UPDATE scheduled SET done_at = ? WHERE id = ?",
                              (db.now(self.conn), row["id"]))
            self.conn.commit()
            self._fulfil(row, when if when.year < 9999 else self.now(), receipt)
            done.append(int(row["id"]))
        return done

    def release(self, moment: Optional[datetime.datetime] = None,
                receipt: Optional[Receipt] = None) -> List[int]:
        """Do what is due, then mark everything ready to collect."""
        self.run_due(moment, receipt)
        when = db.stamp(moment or self.now())
        due = db.rows(self.conn,
                      "SELECT * FROM outbound WHERE status = ? AND due_at <= ?"
                      " ORDER BY id", (PENDING, when))
        released: List[int] = []
        for row in due:
            raw, charset = self.wire(row)
            interchange_id = self._store_interchange_row(
                "out", row["dialect"], row["partner"], row["control"],
                row["payload"], "queue", row["message_id"], "", raw, charset)
            # The transaction set's own control number, not the interchange's:
            # an inbound 997 quotes ST02 in AK202, and matching it against
            # ISA13 - which is what this recorded before - matches nothing.
            # The moment and the sequence come from one instant, always, because
            # a timeline sorted on `(at, seq)` cannot have the two disagree
            # (#238). Every other event in the mock takes both in one
            # statement; this row is the only one with a choice to make, and
            # it turns on whether the document was held back.
            #
            # **Due the moment it was queued** - the ordinary document: the
            # queued pair. A release hands over everything that is due at once,
            # so a sequence taken here would put the 856 and the 810 after the
            # invoice raised between them (#195). Taking the sequence there and
            # the moment here, which is what this did until #238, let the two
            # disagree: a few milliseconds apart, and when they crossed a
            # second the document sorted after work sequenced before it.
            #
            # **Held** - the `late` behaviour, `--ack-delay`,
            # `--response-delay`, `/_mock/send` with `delayMs`: this moment,
            # and a sequence taken now.
            #
            # Not `--despatch-delay` or `--invoice-delay`, which postpone the
            # *work*: the promise comes due an hour later and the 856 is
            # queued then, due at once, so it takes the queued pair like any
            # other document. Only a delay on the document itself holds a row
            # that was already written. Being late is the whole point of those settings, and
            # stamping such a document when it was queued - which the first
            # attempt at #238 did to all of them - took the hour back out of
            # the timeline and out of `/_mock/documents`, the two places a
            # tester goes looking for it. The release moment rather than the
            # due moment because it is what actually happened - the poller
            # finds the row some seconds after it falls due, and `released_at`
            # has always said so. Never earlier than `due_at`, which #196
            # requires of anything the mock stamps.
            held = row["due_at"] > row["at"]
            sent_at = db.now(self.conn) if held else row["at"]
            sent_seq = db.next_seq(self.conn) if held else row["seq"]
            self.conn.execute(
                "INSERT INTO transaction_set (interchange_id, direction, dialect,"
                " partner, code, kind, control, group_control, reference,"
                " shipment_id, invoice_number, promise_id, accepted, findings,"
                " at, seq) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (interchange_id, "out", row["dialect"], row["partner"], row["code"],
                 row["kind"], row["set_control"], row["group_control"],
                 row["reference"], row["shipment_id"], row["invoice_number"],
                 row["promise_id"], 1, "", sent_at, sent_seq))
            self.conn.execute(
                "UPDATE outbound SET status = ?, released_at = ? WHERE id = ?",
                (READY, db.now(self.conn), row["id"]))
            released.append(int(row["id"]))
        self.conn.commit()
        if released and self.on_release is not None:
            self.on_release(released)
        return released

    def redeliver(self, outbound_id: int = 0, partner_id: str = "",
                  again: bool = False) -> List[int]:
        """Hand deliveries back to the courier, unchanged.

        Not `/_mock/send`, which writes a *new* document with a *new* control
        number, a different event on the wire. This is the same bytes and the
        same control numbers going out a second time, which is what happens
        when a partner's listener was down and their AS2 software retried -
        and the only way to test that a listener is idempotent about a
        control number it has already seen.

        Failed deliveries only, unless `again`: then one that was delivered,
        or collected from the mailbox, goes out a second time too (#262).
        That is the idempotency case itself - a listener that got the
        document and is given it again - which retrying a failure never
        reaches, because a delivery that failed may not have arrived at all.

        The document is not released again: it was released once, and its
        interchange and transaction set are already recorded. Only its
        delivery is tried again.

        Nothing here runs on a timer. A test that wants a retry asks for one.
        """
        wanted = (FAILED, DELIVERED, COLLECTED) if again else (FAILED,)
        clauses = ["status IN (%s)" % ",".join("?" * len(wanted))]
        params: List[Any] = list(wanted)
        if outbound_id:
            clauses.append("id = ?")
            params.append(outbound_id)
        if partner_id:
            clauses.append("partner = ?")
            params.append(partner_id)
        rows = db.rows(self.conn,
                       "SELECT id FROM outbound WHERE %s ORDER BY id"
                       % " AND ".join(clauses), tuple(params))
        if not rows:
            return []
        ids = [int(row["id"]) for row in rows]
        self.conn.execute(
            "UPDATE outbound SET status = ?, note = ? WHERE id IN (%s)"
            % ",".join("?" * len(ids)),
            tuple([READY, "sending again" if again else "redelivering"] + ids))
        self.conn.commit()
        if self.on_release is not None:
            self.on_release(ids)
        return ids

    def advance(self, seconds: float = 0.0, everything: bool = False) -> List[int]:
        """Move the mock's clock forward, and release what that makes due.

        The clock stays moved: two advances of 60 seconds release what is due
        in 90, and the documents written afterwards are dated by the moved
        clock.

        `everything` moves it as far as it has to go and no further, which is
        what a test wants when it has configured a one-day invoice delay and
        does not intend to wait: the clock steps to each due time in turn, the
        work due then is done and stamped then, and the clock is left at the
        last of them. Releasing early with the clock where it was stamped a
        despatch an hour before it was due (#196).
        """
        if everything:
            return self._advance_to_the_last_due_time()
        if seconds != seconds or seconds in (float("inf"), float("-inf")):
            raise ValueError("seconds must be a finite number, got %s" % seconds)
        if seconds < 0:
            raise ValueError("the clock only moves forward; seconds must not "
                             "be negative, got %s" % seconds)
        # Checked before the offset moves, and as plain numbers: 1e300 cannot
        # even be made into a timedelta. An offset `now()` cannot be computed
        # from fails every request after it, until a reset (#203).
        limit = MAX_ADVANCE.total_seconds()
        ahead = self.offset.total_seconds()
        if seconds > limit - ahead:
            raise ValueError(
                "the clock can be at most %d seconds (%d days) ahead in total; "
                "it is %s ahead already, which leaves %s, and seconds was %s. "
                "POST /_mock/reset puts the clock back"
                % (limit, MAX_ADVANCE.days, _seconds(ahead),
                   _seconds(limit - ahead), _seconds(seconds)))
        self.offset += datetime.timedelta(seconds=seconds)
        return self.release(self.now())

    def advance_to(self, text: str) -> List[int]:
        """Move the clock forward to a moment, releasing what that makes due.

        `advance(seconds=...)` measured the other way round, for a caller
        walking several mocks to one moment: the distance is taken from a
        single reading of `now()`, and everything after that - the ceiling,
        the release, what the documents are stamped with - is that method's.

        Forward only, and not to where the clock already stands: a caller
        that computed the moment from a reading it took a moment ago would
        otherwise be answered 200 for an advance that moved nothing.

        Pinned (`--start-at`) the clock then reads exactly the moment given.
        Unpinned it is the host's clock plus the advance, so it lands there
        as of the reading and the host's clock carries on - which is why the
        reproducible case is a pinned one.
        """
        moment = _parse_advance_to(text)
        standing = self.now()
        if moment <= standing:
            raise ValueError(
                "the clock only moves forward; it stands at %s and to was %s"
                % (db.stamp(standing), db.stamp(moment)))
        return self.advance((moment - standing).total_seconds())

    def _advance_to_the_last_due_time(self) -> List[int]:
        released = self.release(self.now())
        while True:
            due = self._next_due()
            if due is None:
                return released
            behind = due - self.now()
            if behind > datetime.timedelta(0):
                if self.offset + behind > MAX_ADVANCE:
                    # Due further off than the clock can go (#203): released
                    # all the same, as `?all` promises, with the clock left
                    # where it could get to.
                    return released + self.release(
                        datetime.datetime.max.replace(
                            tzinfo=datetime.timezone.utc))
                self.offset += behind
            # Keeping one promise can make another - an invoice's duplicate, a
            # buyer's change - so the next due time is looked up again.
            released.extend(self.release(self.now()))

    def _next_due(self) -> Optional[datetime.datetime]:
        """When the earliest thing still waiting is due, or None."""
        waiting = [row["due"] for row in db.rows(
            self.conn,
            "SELECT MIN(due_at) AS due FROM scheduled WHERE done_at = ''"
            " UNION ALL"
            " SELECT MIN(due_at) AS due FROM outbound WHERE status = ?",
            (PENDING,)) if row["due"]]
        if not waiting:
            return None
        return datetime.datetime.strptime(
            min(waiting), "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=datetime.timezone.utc)

    def collect(self, partner_id: str = "", kind: str = "",
                leave: bool = False) -> List[Dict[str, Any]]:
        """Take ready documents out of the mailbox, oldest first.

        Collecting marks them collected, the way reading a mailbox does.
        `leave` looks without taking, for a control plane that should not
        change what it is reporting on.
        """
        clauses = ["status = ?"]
        params: List[Any] = [READY]
        if partner_id:
            clauses.append("partner = ?")
            params.append(partner_id)
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        rows = db.rows(self.conn, "SELECT * FROM outbound WHERE %s ORDER BY id"
                       % " AND ".join(clauses), params)
        if not leave:
            for row in rows:
                self.conn.execute(
                    "UPDATE outbound SET status = ?, delivered_at = ?,"
                    " delivery = 'mailbox' WHERE id = ?",
                    (COLLECTED, db.now(self.conn), row["id"]))
            self.conn.commit()
        return rows

    # -- storage

    def _store_interchange(self, direction: str, interchange: Interchange,
                           partner_id: str, payload: str, transport: str,
                           message_id: str, mic: str, raw: Optional[bytes] = None,
                           charset: str = "") -> int:
        return self._store_interchange_row(
            direction, interchange.dialect, partner_id, interchange.control,
            payload, transport, message_id, mic, raw, charset)

    def _store_interchange_row(self, direction: str, dialect: str, partner_id: str,
                               control: str, payload: str, transport: str,
                               message_id: str = "", mic: str = "",
                               raw: Optional[bytes] = None, charset: str = "") -> int:
        cursor = self.conn.execute(
            "INSERT INTO interchange (direction, dialect, partner, control,"
            " transport, message_id, mic, payload, raw, charset, at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (direction, dialect, partner_id, control, transport, message_id, mic,
             payload, raw, charset, db.now(self.conn)))
        self.conn.commit()
        return int(cursor.lastrowid)

    def wire(self, row) -> Tuple[bytes, str]:
        """An outbound document as it goes on the wire: its bytes and charset.

        The one place a document the mock wrote becomes bytes, so that what
        is posted, what lands in the pickup directory, what `?raw` returns and
        what the archive holds are the same bytes.
        """
        charset = charsets.for_outbound(self.conn, row["partner"], row["dialect"],
                                        row["payload"])
        return charsets.encode(row["payload"], charset), charset


def _reference_of(message, dialect: str, kind: str) -> str:
    """The document number an inbound transaction set is about."""
    if dialect == "X12":
        for tag, position in (("BEG", 3), ("BCH", 3), ("BAK", 3), ("BIG", 4),
                              ("BSN", 2), ("TRN", 2)):
            found = message.find(tag)
            if found is not None:
                return found.get(position)
        return ""
    bgm = message.find("BGM")
    return bgm.comp(2, 1) if bgm is not None else ""


def _unknown_order(message, dialect: str, po_number: str,
                   partner_id: str) -> SegmentFinding:
    """A finding at the element naming an order the mock never placed."""
    note = ("purchase order %s was never placed with %s" % (po_number, partner_id)
            if po_number else "names no purchase order placed with %s" % partner_id)
    if dialect == "X12":
        tag, position = _X12_ORDER_REFERENCE[message.code]
        component = 0
        named = [item for item in message.segments if item.tag == tag]
        # A despatch may name several orders: the finding is at this one.
        found = next((item for item in named if item.get(position) == po_number),
                     named[0] if named else None)
    else:
        tag, position, component = "RFF", 1, 2
        named = [item for item in message.segments
                 if item.tag == "RFF" and item.comp(1, 1) == "ON"]
        found = next((item for item in named if item.comp(1, 2) == po_number),
                     named[0] if named else None)
    if found is None:
        # 720 code 3, a mandatory segment missing: without it there is no
        # order to hold the document against.
        return SegmentFinding(tag=tag, position=len(message.segments), code="3",
                              note=note, severity=FATAL)
    # 723 code 7 - which 0085 says as 12, Invalid value: an order number
    # that is not one of the buyer's is as wrong as a code not in its list.
    return SegmentFinding(
        tag=tag, position=found.position, code="8", note=note, severity=FATAL,
        loop="HL" if tag == "PRF" else "",
        elements=[ElementFinding(position=position, component=component,
                                 ref="324" if dialect == "X12" else "1154",
                                 code="7", value=po_number, note=note,
                                 severity=FATAL)])


def _findings(message_report) -> List[str]:
    out: List[str] = []
    for finding in message_report.segments:
        for element in finding.elements:
            out.append("%s@%d: %s" % (finding.tag, finding.position, element.note))
        if not finding.elements:
            out.append("%s@%d: %s" % (finding.tag, finding.position, finding.note))
    out.extend(note for _code, note in message_report.set_errors)
    return out


def _seconds(value: float) -> str:
    """A number of seconds for an error message, in full where it can be."""
    if abs(value) < 1e15:
        return ("%.3f" % value).rstrip("0").rstrip(".")
    return "%g" % value
