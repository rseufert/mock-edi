"""The EDI dictionary: the declarative heart of the mock.

Everything the mock does with a document is derived from what is defined
here - parsing names the elements, validation checks them, generation builds
segments in the order this file gives, and the documentation index is read
straight off these objects.  Nothing else in the package hard-codes a segment
tag or an element position.

The model is deliberately one model for both dialects.  X12 and EDIFACT
disagree about almost everything at the surface - delimiters, envelope tags,
whether an element may be composite - but they agree on the shape underneath:
a document is an ordered tree of segments and repeating loops, a segment is an
ordered list of elements, and an element is a typed, length-bounded field that
may carry a code list.  `Element`, `Segment`, `Use`, `Loop` and `TransactionSet`
describe that shape; `x12.py` and `edifact.py` differ only in how they write it
down.

What is *not* here: anything business.  The dictionary says a PO1 segment holds
a quantity in position 2; it does not say what a purchase order means.  That
lives in `documents.py`, and the mapping between the two in `transactions.py`.

Coverage is the commonly traded core of each set, not the full standard.  A
real 850 admits some fifty segment types and almost nobody sends more than a
dozen; the mock implements the dozen, validates them properly, and reports an
unrecognised segment rather than pretending to understand it.
"""
from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from typing import Dict, Iterator, List, Optional, Sequence, Tuple, Union

# Requirement designators, shared by both dialects.
MANDATORY = "M"
OPTIONAL = "O"
CONDITIONAL = "C"

# Element data types.  X12 spells them AN/ID/DT/TM/N0/R; EDIFACT spells them
# an/a/n; they mean close enough to the same thing that one set serves both.
#
#   AN  string            ID  string from a code list
#   DT  date              TM  time
#   N0  integer           Nn  integer with n implied decimals
#   R   decimal, explicit decimal point
TYPES = ("AN", "ID", "DT", "TM", "N0", "N1", "N2", "R")


@dataclass(frozen=True)
class Element:
    """One field of a segment, at one position.

    `ref` is the standard's own number for the element - X12 data element 353,
    EDIFACT 1225 - and exists so that a validation error can name the element
    the way the trading partner's spec names it.  `req` belongs to the
    *position*, not to the element: data element 373 is mandatory in BEG05 and
    optional in DTM02, and it is the same element both times.
    """
    ref: str
    name: str
    type: str = "AN"
    min_len: int = 1
    max_len: int = 80
    req: str = OPTIONAL
    codes: Optional[Dict[str, str]] = None
    components: Tuple["Element", ...] = ()
    # The header element this one has to say again, as the standards name
    # it: IEA02 repeats ISA13. Declared on the trailer's element, so that the
    # validator's check and the dictionary read one statement of it (#210).
    repeats: str = ""
    # How many components the standard gives this composite, declared or not -
    # the component-level `Segment.full_width`, and for the same reason. Most
    # composites here are deliberately short: D.96A's `C058` holds five
    # `3124`s and one carries almost every real address, so reporting the
    # other four as "no component at position" would be the false positive
    # #54 removed at the segment level. A composite that says its width is
    # saying it is *complete*, and a component past it then gets code 3.
    #
    # Left at 0, a composite's component list is not claimed to be complete
    # and nothing past it is reported, which is where every composite but
    # `C506` stands (#186).
    full_width: int = 0

    @property
    def composite(self) -> bool:
        return bool(self.components)

    @property
    def component_width(self) -> int:
        """How many components the standard allows, declared here or not."""
        return max(self.full_width, len(self.components))

    def code_meaning(self, value: str) -> str:
        """What a code means, for the human-readable side of an error."""
        return (self.codes or {}).get(value, "")


@dataclass(frozen=True)
class Segment:
    """A segment definition: a tag and an ordered list of element positions.

    Positions are 1-based to match how the standards refer to them.  BEG03 is
    `elements[2]`, and everything user-facing says BEG03.
    """
    tag: str
    name: str
    elements: Tuple[Element, ...]
    purpose: str = ""
    # How wide the standard makes this segment, when the definition above
    # stops short of it.
    #
    # The mock's coverage is the commonly traded core, which is a fair scope:
    # SAC has sixteen elements in 004010 and the five declared here carry
    # almost every real allowance. Reporting the other eleven as "too many
    # data elements" is not a fair scope, though - code 3 says the element
    # does not exist at that position, and there it does. A position past the
    # definition but within this width is simply not checked: no finding
    # either way, and the dictionary says which is which.
    #
    # Beyond it, code 3 is the truth and is still reported.
    full_width: int = 0

    @property
    def width(self) -> int:
        """How many elements the standard allows, declared here or not."""
        return max(self.full_width, len(self.elements))

    def element(self, position: int) -> Optional[Element]:
        if 1 <= position <= len(self.elements):
            return self.elements[position - 1]
        return None

    def label(self, position: int) -> str:
        """`BEG03`, the way a trading partner's implementation guide writes it."""
        return "%s%02d" % (self.tag, position)


@dataclass(frozen=True)
class Use:
    """A segment used at one place in a transaction set."""
    segment: Segment
    req: str = OPTIONAL
    max_use: int = 1

    @property
    def tag(self) -> str:
        return self.segment.tag


@dataclass(frozen=True)
class Loop:
    """A repeating group.  Its id is its first segment's tag, as in the standard."""
    id: str
    children: Tuple[Union[Use, "Loop"], ...]
    req: str = OPTIONAL
    repeat: int = 1

    @property
    def trigger(self) -> str:
        """The tag that starts a repetition - how a parser recognises the loop."""
        head = self.children[0]
        return head.tag if isinstance(head, Use) else head.trigger


@dataclass(frozen=True)
class TransactionSet:
    """A transaction set (X12) or message (EDIFACT).

    `code` is what goes in ST01 or in UNH02.1 - "850", "ORDERS".  `group` is
    the X12 functional identifier code that GS01 carries for this set, and is
    empty for EDIFACT, which has no equivalent in common use.
    """
    code: str
    name: str
    dialect: str
    children: Tuple[Union[Use, Loop], ...]
    group: str = ""
    version: str = ""
    purpose: str = ""
    # The segment and element that number a line, when the set has lines the
    # mock stores by that number. The standards do not require it to be
    # unique; nearly every implementation guide does, and so does the mock.
    line_number: Tuple[str, int] = ()

    def walk(self) -> Iterator[Tuple[Union[Use, Loop], Optional[Loop]]]:
        """Every use in the set, depth first, each with the loop containing it."""
        def visit(children, parent):
            for child in children:
                if isinstance(child, Loop):
                    yield child, parent
                    for item in visit(child.children, child):
                        yield item
                else:
                    yield child, parent
        return visit(self.children, None)

    def uses(self) -> Iterator[Tuple[Use, Optional[Loop]]]:
        for child, parent in self.walk():
            if isinstance(child, Use):
                yield child, parent

    def segment_for(self, tag: str) -> Optional[Segment]:
        for use, _ in self.uses():
            if use.tag == tag:
                return use.segment
        return None

    def loop_for(self, tag: str) -> Optional[Loop]:
        """The loop a tag starts, if it starts one."""
        for child, _ in self.walk():
            if isinstance(child, Loop) and child.trigger == tag:
                return child
        return None

    def known_tags(self) -> Tuple[str, ...]:
        return tuple(sorted({use.tag for use, _ in self.uses()}))


# ---------------------------------------------------------------------------
# X12 code lists
#
# Only the codes the mock recognises.  A code outside these lists is a 7
# ("invalid code value") in the 997, which is the point: a code list that
# accepted everything would acknowledge everything.
# ---------------------------------------------------------------------------

PURPOSE_CODES = {          # 353
    "00": "Original", "01": "Cancellation", "04": "Change", "05": "Replace",
    "06": "Confirmation", "07": "Duplicate", "22": "Information Copy",
}
PO_TYPE_CODES = {          # 92
    "SA": "Stand-alone Order", "NE": "New Order", "RL": "Release or Delivery Order",
    "DS": "Dropship", "BK": "Blanket Order", "KN": "Purchase Order",
}
ACK_TYPE_CODES = {         # 587
    "AC": "Acknowledge - With Detail and Change",
    "AD": "Acknowledge - With Detail, No Change",
    "AE": "Acknowledge - With Exception Detail Only",
    "AH": "Acknowledge - Hold Status",
    "AK": "Acknowledge - No Detail or Change",
    "RD": "Reject - With Detail",
    "RF": "Reject - With Exception Detail Only",
    "RJ": "Rejected - No Detail",
}
CHANGE_TYPE_CODES = {      # 670, the line-level verb in a POC
    "AI": "Add Item", "CA": "Changes to Line Items", "DI": "Delete Item",
    "NC": "No Change", "PC": "Price Change", "QD": "Quantity Decrease",
    "QI": "Quantity Increase", "RZ": "Reschedule", "SI": "Substitute Item",
}
LINE_STATUS_CODES = {      # 668
    "IA": "Item Accepted", "IB": "Item Backordered",
    "IC": "Item Accepted - Changes Made", "ID": "Item Deleted",
    "IP": "Item Accepted - Price Changed", "IQ": "Item Accepted - Quantity Changed",
    "IR": "Item Rejected", "IS": "Item Accepted - Substitution Made",
    "DR": "Item Accepted - Date Rescheduled",
}
UOM_CODES = {              # 355
    "EA": "Each", "CA": "Case", "CS": "Case", "BX": "Box", "CT": "Carton",
    "PC": "Piece", "DZ": "Dozen", "LB": "Pound", "KG": "Kilogram",
    "GA": "Gallon", "FT": "Foot", "M": "Metre", "PL": "Pallet",
}
# The names are the standard's, from four published copies of element 374
# that agree (#229). Two things here were once wrong and are worth knowing
# about: 068 carried 067's name, and 137 carried the meaning it has in
# EDIFACT's 2005 - in X12 it is a supplier rating, not a date of issue, and
# it is listed only so that a partner's document carrying it is named for
# what it says. The mock writes neither 068 nor 137.
DATE_QUALIFIER_CODES = {   # 374
    "002": "Delivery Requested", "003": "Invoice", "010": "Requested Ship",
    "011": "Shipped", "017": "Estimated Delivery", "035": "Delivered",
    "037": "Ship Not Before", "038": "Ship No Later",
    "067": "Current Schedule Delivery", "068": "Current Schedule Ship",
    "097": "Transaction Creation", "118": "Requested Pick-up",
    "137": "Delivery Rating",
}
ENTITY_CODES = {           # 98
    "BY": "Buying Party", "SE": "Selling Party", "ST": "Ship To",
    "SF": "Ship From", "BT": "Bill To", "RE": "Party to Receive Remittance",
    "VN": "Vendor", "SU": "Supplier", "MA": "Party for whom Item is Ultimately Intended",
    "PR": "Payer", "PE": "Payee",
}
ID_QUALIFIER_CODES = {     # 66
    "1": "D-U-N-S Number", "2": "Standard Carrier Alpha Code (SCAC)",
    "9": "D-U-N-S+4", "91": "Assigned by Seller",
    "92": "Assigned by Buyer", "ZZ": "Mutually Defined", "UL": "GLN",
}
PRODUCT_QUALIFIER_CODES = {  # 235
    "VP": "Vendor's Part Number", "BP": "Buyer's Part Number",
    "UP": "UPC Consumer Package Code", "EN": "EAN", "IN": "Buyer's Item Number",
    "SK": "Stock Keeping Unit", "MG": "Manufacturer's Part Number", "UI": "UPC/EAN",
}
REFERENCE_QUALIFIER_CODES = {  # 128
    "BM": "Bill of Lading Number", "CO": "Customer Order Number",
    "DP": "Department Number", "IA": "Internal Vendor Number",
    "PO": "Purchase Order Number", "VN": "Vendor Order Number",
    "CN": "Carrier's Reference Number", "SI": "Shipper's Identifying Number",
    "IV": "Seller's Invoice Number", "ZZ": "Mutually Defined",
}
HIERARCHY_CODES = {        # 1005 - which levels appear, in which order
    "0001": "Shipment, Order, Packaging, Item",
    "0002": "Shipment, Order, Item, Packaging",
    "0003": "Shipment, Order, Packaging",
    "0004": "Shipment, Order, Item",
    "0005": "Shipment, Order",
}
LEVEL_CODES = {"S": "Shipment", "O": "Order", "I": "Item", "P": "Pack", "T": "Tare"}
CHILD_CODES = {"0": "No subordinate segments", "1": "Additional subordinate segments"}

TS_ACK_CODES = {           # 717
    "A": "Accepted", "E": "Accepted, but errors were noted",
    "R": "Rejected", "M": "Rejected - message authentication failed",
    "W": "Rejected - assurance failed validity tests",
}
GROUP_ACK_CODES = {        # 715
    "A": "Accepted", "E": "Accepted, but errors were noted",
    "P": "Partially accepted - at least one transaction set was rejected",
    "R": "Rejected", "M": "Rejected - message authentication failed",
}
SEGMENT_ERROR_CODES = {    # 720
    "1": "Unrecognized segment ID", "2": "Unexpected segment",
    "3": "Mandatory segment missing", "4": "Loop occurs over maximum times",
    "5": "Segment exceeds maximum use",
    "6": "Segment not in defined transaction set",
    "7": "Segment not in proper sequence", "8": "Segment has data element errors",
}
ELEMENT_ERROR_CODES = {    # 723
    "1": "Mandatory data element missing",
    "2": "Conditional required data element missing",
    "3": "Too many data elements", "4": "Data element too short",
    "5": "Data element too long", "6": "Invalid character in data element",
    "7": "Invalid code value", "8": "Invalid date", "9": "Invalid time",
    "10": "Exclusion condition violated",
}
TS_ERROR_CODES = {         # 718
    "1": "Transaction set not supported",
    "2": "Transaction set trailer missing",
    "3": "Transaction set control number in header and trailer do not match",
    "4": "Number of included segments does not match actual count",
    "5": "One or more segments in error",
    "6": "Missing or invalid transaction set identifier",
    "7": "Missing or invalid transaction set control number",
}
GROUP_ERROR_CODES = {      # 716
    "1": "Functional group not supported",
    "2": "Functional group version not supported",
    "3": "Functional group trailer missing",
    "4": "Group control number in header and trailer do not agree",
    "5": "Number of included transaction sets does not match actual count",
    "6": "Group control number violates syntax",
}
FUNCTIONAL_GROUP_CODES = {  # 479
    "PO": "Purchase Order (850)", "PR": "Purchase Order Acknowledgment (855)",
    "SH": "Ship Notice/Manifest (856)", "IN": "Invoice (810)",
    "PC": "Purchase Order Change Request (860)",
    "CA": "Purchase Order Change Acknowledgment (865)",
    "RA": "Payment Order/Remittance Advice (820)",
    "FA": "Functional Acknowledgment (997)",
}
CURRENCY_CODES = {"USD": "US Dollar", "EUR": "Euro", "GBP": "Pound Sterling",
                  "CAD": "Canadian Dollar", "JPY": "Yen", "CHF": "Swiss Franc"}


def _e(ref, name, type="AN", min_len=1, max_len=80, req=OPTIONAL, codes=None,
       components=(), repeats=""):
    return Element(ref=ref, name=name, type=type, min_len=min_len,
                   max_len=max_len, req=req, codes=codes, components=components,
                   repeats=repeats)


def _c(ref, name, components, req=OPTIONAL, full_width=0):
    return Element(ref=ref, name=name, type="AN", req=req,
                   components=tuple(components), full_width=full_width)


def _product_ids(count: int, req_first: str = OPTIONAL) -> Tuple[Element, ...]:
    """The repeating qualifier/identifier pairs that end PO1, IT1 and LIN."""
    out: List[Element] = []
    for index in range(count):
        req = req_first if index == 0 else OPTIONAL
        out.append(_e("235", "Product/Service ID Qualifier", "ID", 2, 2, req,
                      PRODUCT_QUALIFIER_CODES))
        out.append(_e("234", "Product/Service ID", "AN", 1, 48, req))
    return tuple(out)


# ---------------------------------------------------------------------------
# X12 segments
#
# Defined once and shared: N1, DTM and REF appear in every set here, and a
# validation message should say the same thing about DTM02 wherever it is met.
# ---------------------------------------------------------------------------

ST = Segment("ST", "Transaction Set Header", (
    _e("143", "Transaction Set Identifier Code", "ID", 3, 3, MANDATORY),
    _e("329", "Transaction Set Control Number", "AN", 4, 9, MANDATORY),
), "Starts a transaction set and assigns it a control number.")

# ST03 names the implementation guide a set follows; it arrived in 005010.
ST_005010 = Segment("ST", ST.name, ST.elements + (
    _e("1705", "Implementation Convention Reference", "AN", 1, 35),
), ST.purpose)

SE = Segment("SE", "Transaction Set Trailer", (
    _e("96", "Number of Included Segments", "N0", 1, 10, MANDATORY),
    _e("329", "Transaction Set Control Number", "AN", 4, 9, MANDATORY,
       repeats="ST02"),
), "Ends a transaction set; the count includes ST and SE themselves.")

BEG = Segment("BEG", "Beginning Segment for Purchase Order", (
    _e("353", "Transaction Set Purpose Code", "ID", 2, 2, MANDATORY, PURPOSE_CODES),
    _e("92", "Purchase Order Type Code", "ID", 2, 2, MANDATORY, PO_TYPE_CODES),
    _e("324", "Purchase Order Number", "AN", 1, 22, MANDATORY),
    _e("328", "Release Number", "AN", 1, 30),
    _e("373", "Date", "DT", 8, 8, MANDATORY),
    _e("367", "Contract Number", "AN", 1, 30),
    _e("587", "Acknowledgment Type", "ID", 2, 2, OPTIONAL, ACK_TYPE_CODES),
), "Identifies the purchase order and why it was sent.", full_width=12)

BAK = Segment("BAK", "Beginning Segment for Purchase Order Acknowledgment", (
    _e("353", "Transaction Set Purpose Code", "ID", 2, 2, MANDATORY, PURPOSE_CODES),
    _e("587", "Acknowledgment Type", "ID", 2, 2, MANDATORY, ACK_TYPE_CODES),
    _e("324", "Purchase Order Number", "AN", 1, 22, MANDATORY),
    _e("373", "Date", "DT", 8, 8, MANDATORY),
    _e("328", "Release Number", "AN", 1, 30),
    _e("326", "Request Reference Number", "AN", 1, 45),
    _e("367", "Contract Number", "AN", 1, 30),
    # BAK08 is where the seller's own order number goes, and BAK09 the date
    # the seller acknowledged. Get 06-09 in the wrong order and a translator
    # reads the acknowledgment date as a contract number.
    _e("127", "Reference Identification", "AN", 1, 30),
    _e("373", "Date", "DT", 8, 8),
), "Identifies the order being acknowledged and the overall verdict on it. "
   "BAK04 is the date the purchaser gave the order and BAK09 the date the "
   "seller acknowledged it: 373 is Date wherever it appears, and the position "
   "says which date it is.", full_width=10)

BCH = Segment("BCH", "Beginning Segment for Purchase Order Change", (
    _e("353", "Transaction Set Purpose Code", "ID", 2, 2, MANDATORY, PURPOSE_CODES),
    _e("92", "Purchase Order Type Code", "ID", 2, 2, MANDATORY, PO_TYPE_CODES),
    _e("324", "Purchase Order Number", "AN", 1, 22, MANDATORY),
    _e("328", "Release Number", "AN", 1, 30),
    _e("327", "Change Order Sequence Number", "AN", 1, 8),
    _e("373", "Date", "DT", 8, 8, MANDATORY),
    _e("326", "Request Reference Number", "AN", 1, 45),
    _e("367", "Contract Number", "AN", 1, 30),
    _e("127", "Reference Identification", "AN", 1, 30),
    _e("373", "Date", "DT", 8, 8),
    _e("373", "Date", "DT", 8, 8),
), "Identifies the order being changed, and which change this is. The three "
   "dates are the standard's, and they read the same way as BCA's: BCH06 the "
   "date the purchaser gave the order, BCH10 the date the sender gave the "
   "acknowledgment, BCH11 the date of the change request.", full_width=16)

BCA = Segment("BCA", "Beginning Segment for Purchase Order Change Acknowledgment", (
    _e("353", "Transaction Set Purpose Code", "ID", 2, 2, MANDATORY, PURPOSE_CODES),
    _e("587", "Acknowledgment Type", "ID", 2, 2, MANDATORY, ACK_TYPE_CODES),
    _e("324", "Purchase Order Number", "AN", 1, 22, MANDATORY),
    _e("328", "Release Number", "AN", 1, 30),
    _e("327", "Change Order Sequence Number", "AN", 1, 8),
    _e("373", "Date", "DT", 8, 8, MANDATORY),
    _e("326", "Request Reference Number", "AN", 1, 45),
    _e("367", "Contract Number", "AN", 1, 30),
    _e("127", "Reference Identification", "AN", 1, 30),
    _e("373", "Date", "DT", 8, 8),
    _e("373", "Date", "DT", 8, 8),
), "The seller's verdict on a change request, and which request it answers. "
   "The three dates are the standard's: BCA06 the date the purchaser gave "
   "the order, BCA10 the date the sender gave the acknowledgment, BCA11 the "
   "date of the change request.", full_width=15)

POC = Segment("POC", "Line Item Change", (
    _e("350", "Assigned Identification", "AN", 1, 20),
    _e("670", "Change or Response Type Code", "ID", 2, 2, MANDATORY,
       CHANGE_TYPE_CODES),
    _e("330", "Quantity Ordered", "R", 1, 15),
    _e("671", "Quantity Left to Receive", "R", 1, 9),
    # A composite in X12, unlike PO103: C001 can state a unit as a product of
    # up to five, each with an exponent and a multiplier. Almost every POC
    # carries the one unit and nothing else, which reads the same either way;
    # it is declared as what it is so that a sender who does use the rest is
    # not told a simple element arrived in pieces (#288).
    _c("C001", "Composite Unit of Measure", (
        _e("355", "Unit or Basis for Measurement Code", "ID", 2, 2, MANDATORY,
           UOM_CODES),
        _e("1018", "Exponent", "R", 1, 15),
        _e("649", "Multiplier", "R", 1, 10),
    )),
    _e("212", "Unit Price", "R", 1, 17),
    _e("639", "Basis of Unit Price Code", "ID", 2, 2),
) + _product_ids(5), "One line of the change: which line, what to do to it, "
                     "and the quantity and price it should end up with.", full_width=27)

BSN = Segment("BSN", "Beginning Segment for Ship Notice", (
    _e("353", "Transaction Set Purpose Code", "ID", 2, 2, MANDATORY, PURPOSE_CODES),
    _e("396", "Shipment Identification", "AN", 2, 30, MANDATORY),
    _e("373", "Date", "DT", 8, 8, MANDATORY),
    _e("337", "Time", "TM", 4, 8, MANDATORY),
    _e("1005", "Hierarchical Structure Code", "ID", 4, 4, OPTIONAL, HIERARCHY_CODES),
), "Identifies the shipment and declares which HL levels the notice uses.", full_width=7)

BIG = Segment("BIG", "Beginning Segment for Invoice", (
    _e("373", "Date", "DT", 8, 8, MANDATORY),
    _e("76", "Invoice Number", "AN", 1, 22, MANDATORY),
    _e("373", "Date", "DT", 8, 8),
    _e("324", "Purchase Order Number", "AN", 1, 22),
    _e("328", "Release Number", "AN", 1, 30),
    _e("327", "Change Order Sequence Number", "AN", 1, 8),
    _e("640", "Transaction Type Code", "ID", 2, 2, OPTIONAL,
       {"DI": "Debit Invoice", "CR": "Credit Memo", "CI": "Consolidated Invoice",
        "FD": "Freight Invoice"}),
    _e("353", "Transaction Set Purpose Code", "ID", 2, 2, OPTIONAL, PURPOSE_CODES),
), "Identifies the invoice and the order it bills. BIG01 is the invoice's "
   "own date and BIG03 the date of the order it bills.", full_width=10)

CUR = Segment("CUR", "Currency", (
    _e("98", "Entity Identifier Code", "ID", 2, 3, MANDATORY, ENTITY_CODES),
    _e("100", "Currency Code", "ID", 3, 3, MANDATORY, CURRENCY_CODES),
    _e("280", "Exchange Rate", "R", 4, 10),
), "The currency every monetary amount in the document is expressed in.", full_width=21)

REF = Segment("REF", "Reference Identification", (
    _e("128", "Reference Identification Qualifier", "ID", 2, 3, MANDATORY,
       REFERENCE_QUALIFIER_CODES),
    _e("127", "Reference Identification", "AN", 1, 30),
    _e("352", "Description", "AN", 1, 80),
), "A secondary identifier, named by its qualifier.", full_width=4)

PER = Segment("PER", "Administrative Communications Contact", (
    _e("366", "Contact Function Code", "ID", 2, 2, MANDATORY,
       {"BD": "Buyer Name or Department", "IC": "Information Contact",
        "OC": "Order Contact", "AP": "Accounts Payable", "CN": "General Contact"}),
    _e("93", "Name", "AN", 1, 60),
    _e("365", "Communication Number Qualifier", "ID", 2, 2, OPTIONAL,
       {"TE": "Telephone", "EM": "Electronic Mail", "FX": "Facsimile",
        "UR": "Uniform Resource Locator"}),
    _e("364", "Communication Number", "AN", 1, 80),
), "Who to call about this document.", full_width=9)

FOB = Segment("FOB", "F.O.B. Related Instructions", (
    _e("146", "Shipment Method of Payment", "ID", 2, 2, MANDATORY,
       {"PP": "Prepaid", "CC": "Collect", "TP": "Third Party",
        "PC": "Prepaid and Charged", "DF": "Defined by Buyer and Seller"}),
    _e("309", "Location Qualifier", "ID", 1, 2),
    _e("352", "Description", "AN", 1, 80),
), "Who pays the freight, and the place that responsibility for it is "
   "counted from.", full_width=9)

DTM = Segment("DTM", "Date/Time Reference", (
    _e("374", "Date/Time Qualifier", "ID", 3, 3, MANDATORY, DATE_QUALIFIER_CODES),
    _e("373", "Date", "DT", 8, 8),
    _e("337", "Time", "TM", 4, 8),
    _e("623", "Time Code", "ID", 2, 2),
), "A date, named by what kind of date it is.", full_width=6)

N1 = Segment("N1", "Party Identification", (
    _e("98", "Entity Identifier Code", "ID", 2, 3, MANDATORY, ENTITY_CODES),
    _e("93", "Name", "AN", 1, 60),
    _e("66", "Identification Code Qualifier", "ID", 1, 2, OPTIONAL, ID_QUALIFIER_CODES),
    _e("67", "Identification Code", "AN", 2, 80),
), "A party to the transaction, by role.", full_width=6)

N2 = Segment("N2", "Additional Name Information", (
    _e("93", "Name", "AN", 1, 60, MANDATORY),
    _e("93", "Name", "AN", 1, 60),
), "A second and third line for a party's name, when N102 is not enough.")

N3 = Segment("N3", "Party Location", (
    _e("166", "Address Information", "AN", 1, 55, MANDATORY),
    _e("166", "Address Information", "AN", 1, 55),
), "A party's street address: one line, or two.")

N4 = Segment("N4", "Geographic Location", (
    _e("19", "City Name", "AN", 2, 30),
    _e("156", "State or Province Code", "ID", 2, 2),
    _e("116", "Postal Code", "ID", 3, 15),
    _e("26", "Country Code", "ID", 2, 3),
), "A party's city, state or province, postal code and country.", full_width=6)

PO1 = Segment("PO1", "Baseline Item Data", (
    _e("350", "Assigned Identification", "AN", 1, 20),
    _e("330", "Quantity Ordered", "R", 1, 15, MANDATORY),
    _e("355", "Unit or Basis for Measurement Code", "ID", 2, 2, MANDATORY, UOM_CODES),
    _e("212", "Unit Price", "R", 1, 17, MANDATORY),
    _e("639", "Basis of Unit Price Code", "ID", 2, 2),
) + _product_ids(5, MANDATORY), "One ordered line: how many, at what price, of what.", full_width=25)

PID = Segment("PID", "Product/Item Description", (
    _e("349", "Item Description Type", "ID", 1, 1, MANDATORY,
       {"F": "Free-form", "S": "Structured", "X": "Semi-structured"}),
    _e("750", "Product/Process Characteristic Code", "ID", 2, 3),
    _e("559", "Agency Qualifier Code", "ID", 2, 2),
    _e("751", "Product Description Code", "AN", 1, 12),
    _e("352", "Description", "AN", 1, 80),
), "A description of the item in words: free form in PID05 when PID01 is F.", full_width=9)

PO4 = Segment("PO4", "Item Physical Details", (
    _e("356", "Pack", "N0", 1, 6),
    _e("357", "Size", "R", 1, 8),
    _e("355", "Unit or Basis for Measurement Code", "ID", 2, 2, OPTIONAL, UOM_CODES),
), "How the item is packed: units to a pack, and the size of each.", full_width=18)

ACK = Segment("ACK", "Line Item Acknowledgment", (
    _e("668", "Line Item Status Code", "ID", 2, 2, MANDATORY, LINE_STATUS_CODES),
    _e("380", "Quantity", "R", 1, 15),
    _e("355", "Unit or Basis for Measurement Code", "ID", 2, 2, OPTIONAL, UOM_CODES),
    _e("374", "Date/Time Qualifier", "ID", 3, 3, OPTIONAL, DATE_QUALIFIER_CODES),
    _e("373", "Date", "DT", 8, 8),
    _e("326", "Request Reference Number", "AN", 1, 45),
) + _product_ids(5), "What the seller will actually do with the line above it.", full_width=29)

CTT = Segment("CTT", "Transaction Totals", (
    _e("354", "Number of Line Items", "N0", 1, 6, MANDATORY),
    _e("347", "Hash Total", "R", 1, 10),
), "A checksum: how many lines, and their quantities summed.", full_width=7)

HL = Segment("HL", "Hierarchical Level", (
    _e("628", "Hierarchical ID Number", "AN", 1, 12, MANDATORY),
    _e("734", "Hierarchical Parent ID Number", "AN", 1, 12),
    _e("735", "Hierarchical Level Code", "ID", 1, 2, MANDATORY, LEVEL_CODES),
    _e("736", "Hierarchical Child Code", "ID", 1, 1, OPTIONAL, CHILD_CODES),
), "One node of the shipment tree: its id, its parent, and what it is.")

TD1 = Segment("TD1", "Carrier Details - Quantity and Weight", (
    _e("103", "Packaging Code", "AN", 3, 5),
    _e("80", "Lading Quantity", "N0", 1, 7),
    _e("23", "Commodity Code Qualifier", "ID", 1, 1),
    _e("22", "Commodity Code", "AN", 1, 30),
    _e("79", "Lading Description", "AN", 1, 50),
    _e("187", "Weight Qualifier", "ID", 1, 2),
    _e("81", "Weight", "R", 1, 10),
    _e("355", "Unit or Basis for Measurement Code", "ID", 2, 2, OPTIONAL, UOM_CODES),
), "What the shipment is on the dock: its packaging, the number of packages and the weight.",
   full_width=10)

TD5 = Segment("TD5", "Carrier Details - Routing", (
    _e("133", "Routing Sequence Code", "ID", 1, 2),
    _e("66", "Identification Code Qualifier", "ID", 1, 2, OPTIONAL, ID_QUALIFIER_CODES),
    _e("67", "Identification Code", "AN", 2, 80),
    _e("91", "Transportation Method/Type Code", "ID", 1, 2, OPTIONAL,
       {"A": "Air", "M": "Motor (Common Carrier)", "U": "Private Parcel Service",
        "R": "Rail", "S": "Ocean", "LT": "Less Than Trailer Load"}),
    _e("387", "Routing", "AN", 1, 35),
), "Who carries the shipment and by what method: the SCAC, and the routing "
   "in words.", full_width=15)

TD3 = Segment("TD3", "Carrier Details - Equipment", (
    _e("40", "Equipment Description Code", "ID", 2, 2),
    _e("206", "Equipment Initial", "AN", 1, 4),
    _e("207", "Equipment Number", "AN", 1, 10),
), "The equipment the shipment travels in: the trailer or container's initial and number.",
   full_width=10)

PRF = Segment("PRF", "Purchase Order Reference", (
    _e("324", "Purchase Order Number", "AN", 1, 22, MANDATORY),
    _e("328", "Release Number", "AN", 1, 30),
    _e("327", "Change Order Sequence Number", "AN", 1, 8),
    _e("373", "Date", "DT", 8, 8),
), "Which purchase order this branch of the shipment tree belongs to.", full_width=7)

LIN = Segment("LIN", "Item Identification", (
    _e("350", "Assigned Identification", "AN", 1, 20),
) + _product_ids(5, MANDATORY), "What the item is, by one or more identifiers.", full_width=31)

SN1 = Segment("SN1", "Item Detail - Shipment", (
    _e("350", "Assigned Identification", "AN", 1, 20),
    _e("382", "Number of Units Shipped", "R", 1, 10, MANDATORY),
    _e("355", "Unit or Basis for Measurement Code", "ID", 2, 2, MANDATORY, UOM_CODES),
    _e("646", "Quantity Shipped to Date", "R", 1, 9),
    _e("330", "Quantity Ordered", "R", 1, 15),
    _e("355", "Unit or Basis for Measurement Code", "ID", 2, 2, OPTIONAL, UOM_CODES),
    # SN107 comes before the status: a line status in SN107 is one position
    # early, and a translator reads it as a container code.
    _e("728", "Returnable Container Load Make-Up Code", "ID", 1, 10),
    _e("668", "Line Item Status Code", "ID", 2, 2, OPTIONAL, LINE_STATUS_CODES),
), "How many of the item above it are in this shipment.")

IT1 = Segment("IT1", "Baseline Item Data - Invoice", (
    _e("350", "Assigned Identification", "AN", 1, 20),
    _e("358", "Quantity Invoiced", "R", 1, 10, MANDATORY),
    _e("355", "Unit or Basis for Measurement Code", "ID", 2, 2, MANDATORY, UOM_CODES),
    _e("212", "Unit Price", "R", 1, 17, MANDATORY),
    _e("639", "Basis of Unit Price Code", "ID", 2, 2),
) + _product_ids(5, MANDATORY), "One invoiced line.", full_width=25)

ITD = Segment("ITD", "Terms of Sale", (
    _e("336", "Terms Type Code", "ID", 2, 2, OPTIONAL,
       {"01": "Basic", "05": "Discount Not Applicable", "08": "Basic Discount Offered",
        "14": "Previously agreed upon", "22": "Cash Discount Terms Apply"}),
    _e("333", "Terms Basis Date Code", "ID", 1, 2, OPTIONAL,
       {"3": "Invoice Date", "2": "Delivery Date", "5": "Receipt of Goods"}),
    _e("338", "Terms Discount Percent", "R", 1, 6),
    _e("370", "Terms Discount Due Date", "DT", 8, 8),
    _e("351", "Terms Discount Days Due", "N0", 1, 3),
    _e("446", "Terms Net Due Date", "DT", 8, 8),
    _e("386", "Terms Net Days", "N0", 1, 3),
    _e("362", "Terms Discount Amount", "N2", 1, 10),
), "Payment terms: 2% 10 net 30 and its relatives.", full_width=15)

TXI = Segment("TXI", "Tax Information", (
    _e("963", "Tax Type Code", "ID", 2, 2, MANDATORY,
       {"ST": "State Sales Tax", "TX": "All Taxes", "VA": "Value Added Tax",
        "CT": "County Tax", "LS": "State and Local Sales Tax"}),
    _e("782", "Monetary Amount", "R", 1, 18),
    _e("954", "Percent", "R", 1, 10),
), "A tax on the invoice: which tax, and how much.", full_width=10)

SAC = Segment("SAC", "Service, Promotion, Allowance, or Charge Information", (
    _e("248", "Allowance or Charge Indicator", "ID", 1, 1, MANDATORY,
       {"A": "Allowance", "C": "Charge", "N": "No Allowance or Charge"}),
    _e("1300", "Service, Promotion, Allowance, or Charge Code", "ID", 4, 4),
    _e("559", "Agency Qualifier Code", "ID", 2, 2),
    _e("1301", "Agency Service, Promotion, Allowance, or Charge Code", "AN", 1, 10),
    _e("610", "Amount", "N2", 1, 15),
), "An allowance or a charge and its amount: SAC01 says which of the two.", full_width=16)

# 004010 carries element 610, Amount, in all four positions; what each one
# means is its position's. 361, 390, 391 and 362, which this used to declare,
# are the numbers of an earlier version (#163).
TDS = Segment("TDS", "Total Monetary Value Summary", (
    _e("610", "Amount", "N2", 1, 15, MANDATORY),
    _e("610", "Amount", "N2", 1, 15),
    _e("610", "Amount", "N2", 1, 15),
    _e("610", "Amount", "N2", 1, 15),
), "The invoice total (TDS01), the amount subject to terms discount (TDS02), "
   "the amount due if paid by the discount date (TDS03) and the discount "
   "(TDS04), each an integer with two implied decimals: 12500 is 125.00.")

CAD = Segment("CAD", "Carrier Detail", (
    _e("91", "Transportation Method/Type Code", "ID", 1, 2),
    _e("206", "Equipment Initial", "AN", 1, 4),
    _e("207", "Equipment Number", "AN", 1, 10),
    _e("140", "Standard Carrier Alpha Code", "ID", 2, 4),
    _e("387", "Routing", "AN", 1, 35),
), "How the goods on this invoice travelled: the method, the carrier's SCAC and the routing.",
   full_width=9)

# The 820's remittance-advice use. BPR01 says which use it is: I (remittance
# information only) or C (payment accompanies the advice) is a remittance a
# payee may be sent; D, P, U and X instruct a bank, and are refused by name -
# a bank's document, which mock-bank speaks as pain.001.
HANDLING_CODES = {         # 305
    "C": "Payment Accompanies Remittance Advice", "D": "Make Payment Only",
    "I": "Remittance Information Only", "P": "Prenotification of Future Transfers",
    "U": "Split Payment and Remittance", "X": "Handling Party's Option to Split",
}
REMITTANCE_HANDLING = ("I", "C")

BPR = Segment("BPR", "Beginning Segment for Payment Order/Remittance Advice", (
    _e("305", "Transaction Handling Code", "ID", 1, 2, MANDATORY, HANDLING_CODES),
    _e("782", "Monetary Amount", "R", 1, 18, MANDATORY),
    _e("478", "Credit/Debit Flag Code", "ID", 1, 1, MANDATORY,
       {"C": "Credit", "D": "Debit"}),
    _e("591", "Payment Method Code", "ID", 3, 3, MANDATORY,
       {"ACH": "Automated Clearing House", "BOP": "Financial Institution Option",
        "CHK": "Check", "FWT": "Federal Reserve Funds/Wire Transfer",
        "NON": "Non-Payment Data"}),
    _e("812", "Payment Format Code", "ID", 1, 10, OPTIONAL,
       {"CCD": "Cash Concentration/Disbursement", "CCP": "CCD Plus Addenda",
        "CTX": "Corporate Trade Exchange", "PPD": "Prearranged Payment and Deposit"}),
    _e("506", "(DFI) ID Number Qualifier", "ID", 2, 2),
    _e("507", "(DFI) Identification Number", "AN", 3, 12),
    _e("569", "Account Number Qualifier", "ID", 1, 3),
    _e("508", "Account Number", "AN", 1, 35),
    _e("509", "Originating Company Identifier", "AN", 10, 10),
    _e("510", "Originating Company Supplemental Code", "AN", 9, 9),
    _e("506", "(DFI) ID Number Qualifier", "ID", 2, 2),
    _e("507", "(DFI) Identification Number", "AN", 3, 12),
    _e("569", "Account Number Qualifier", "ID", 1, 3),
    _e("508", "Account Number", "AN", 1, 35),
    _e("373", "Date", "DT", 8, 8),
), "The payment: its total, credit or debit, method, and the date it takes "
   "effect. BPR01 says whether this is a remittance advice or a payment order.",
   full_width=21)

TRN = Segment("TRN", "Trace", (
    _e("481", "Trace Type Code", "ID", 1, 2, MANDATORY,
       {"1": "Current Transaction Trace Numbers"}),
    _e("127", "Reference Identification", "AN", 1, 30, MANDATORY),
    _e("509", "Originating Company Identifier", "AN", 10, 10),
    _e("127", "Reference Identification", "AN", 1, 30),
), "The trace number that ties the advice to the payment the bank carries.")

ENT = Segment("ENT", "Entity", (
    _e("554", "Assigned Number", "N0", 1, 6),
    _e("98", "Entity Identifier Code", "ID", 2, 3, OPTIONAL, ENTITY_CODES),
    _e("66", "Identification Code Qualifier", "ID", 1, 2, OPTIONAL,
       ID_QUALIFIER_CODES),
    _e("67", "Identification Code", "AN", 2, 80),
), "Groups the remittance detail by the entity it is for.", full_width=9)

RMR = Segment("RMR", "Remittance Advice Accounts Receivable Open Item Reference", (
    _e("128", "Reference Identification Qualifier", "ID", 2, 3, OPTIONAL,
       REFERENCE_QUALIFIER_CODES),
    _e("127", "Reference Identification", "AN", 1, 30),
    _e("482", "Payment Action Code", "ID", 2, 2),
    _e("782", "Monetary Amount", "R", 1, 18),
    _e("782", "Monetary Amount", "R", 1, 18),
    _e("782", "Monetary Amount", "R", 1, 18),
    _e("426", "Adjustment Reason Code", "ID", 2, 2),
    _e("782", "Monetary Amount", "R", 1, 18),
), "One invoice being paid: RMR02 the invoice (RMR01 IV), RMR04 the amount "
   "paid, RMR05 the invoice's gross amount, RMR06 any discount taken.")

ADX = Segment("ADX", "Adjustment", (
    _e("782", "Monetary Amount", "R", 1, 18, MANDATORY),
    _e("426", "Adjustment Reason Code", "ID", 2, 2, MANDATORY),
    _e("128", "Reference Identification Qualifier", "ID", 2, 3, OPTIONAL,
       REFERENCE_QUALIFIER_CODES),
    _e("127", "Reference Identification", "AN", 1, 30),
), "An adjustment to what is paid, with its reason code. The mock carries it; "
   "it does not judge whether the deduction was justified.")

AK1 = Segment("AK1", "Functional Group Response Header", (
    _e("479", "Functional Identifier Code", "ID", 2, 2, MANDATORY, FUNCTIONAL_GROUP_CODES),
    _e("28", "Group Control Number", "N0", 1, 9, MANDATORY),
), "Which functional group is being acknowledged.")

AK2 = Segment("AK2", "Transaction Set Response Header", (
    _e("143", "Transaction Set Identifier Code", "ID", 3, 3, MANDATORY),
    _e("329", "Transaction Set Control Number", "AN", 4, 9, MANDATORY),
), "Which transaction set within the group.")

# 005010 lets a 997 say which version the acknowledged group was (AK103) and
# which implementation guide the set followed (AK203).
AK1_005010 = Segment("AK1", AK1.name, AK1.elements + (
    _e("480", "Version / Release / Industry Identifier Code", "AN", 1, 12),
), AK1.purpose)
AK2_005010 = Segment("AK2", AK2.name, AK2.elements + (
    _e("1705", "Implementation Convention Reference", "AN", 1, 35),
), AK2.purpose)

AK3 = Segment("AK3", "Data Segment Note", (
    _e("721", "Segment ID Code", "ID", 2, 3, MANDATORY),
    _e("719", "Segment Position in Transaction Set", "N0", 1, 6, MANDATORY),
    _e("447", "Loop Identifier Code", "AN", 1, 6),
    _e("720", "Segment Syntax Error Code", "ID", 1, 3, OPTIONAL, SEGMENT_ERROR_CODES),
), "Which segment was wrong, counted from ST as segment 1.")

AK4 = Segment("AK4", "Data Element Note", (
    # C030: the element's position, and the component's within it when the
    # fault is inside a composite. 005010 adds a third, the repetition.
    _c("C030", "Position in Segment", (
        _e("722", "Element Position in Segment", "N0", 1, 2, MANDATORY),
        _e("1528", "Component Data Element Position in Composite", "N0", 1, 2),
    ), MANDATORY),
    _e("725", "Data Element Reference Number", "N0", 1, 4),
    _e("723", "Data Element Syntax Error Code", "ID", 1, 3, MANDATORY, ELEMENT_ERROR_CODES),
    _e("724", "Copy of Bad Data Element", "AN", 1, 99),
), "Which element of that segment, why, and what it said.")

AK5 = Segment("AK5", "Transaction Set Response Trailer", (
    _e("717", "Transaction Set Acknowledgment Code", "ID", 1, 1, MANDATORY, TS_ACK_CODES),
    _e("718", "Transaction Set Syntax Error Code", "ID", 1, 3, OPTIONAL, TS_ERROR_CODES),
    _e("718", "Transaction Set Syntax Error Code", "ID", 1, 3, OPTIONAL, TS_ERROR_CODES),
    _e("718", "Transaction Set Syntax Error Code", "ID", 1, 3, OPTIONAL, TS_ERROR_CODES),
), "The verdict on one transaction set.", full_width=6)

AK9 = Segment("AK9", "Functional Group Response Trailer", (
    _e("715", "Functional Group Acknowledge Code", "ID", 1, 1, MANDATORY, GROUP_ACK_CODES),
    _e("97", "Number of Transaction Sets Included", "N0", 1, 6, MANDATORY),
    _e("123", "Number of Received Transaction Sets", "N0", 1, 6, MANDATORY),
    _e("2", "Number of Accepted Transaction Sets", "N0", 1, 6, MANDATORY),
    # AK905-AK909: up to five reasons the group itself was refused.
    *(_e("716", "Functional Group Syntax Error Code", "ID", 1, 3, OPTIONAL,
         GROUP_ERROR_CODES) for _ in range(5)),
), "The verdict on the group, and the counts that prove it adds up.")


# ---------------------------------------------------------------------------
# The X12 interchange envelope
#
# ISA is the odd one out: every element is fixed width, so the segment is
# always exactly 106 characters and a receiver can read the delimiters out of
# it before it knows anything else.  That is why ISA16 declares the component
# separator and, from 00501, ISA11 declares the repetition separator.
# ---------------------------------------------------------------------------

INTERCHANGE_NOTE_CODES = {  # I18, in TA105
    "000": "No error",
    "001": "The Interchange Control Number in the Header and Trailer Do Not Match",
    "002": "This Standard as Noted in the Control Standards Identifier is Not Supported",
    "003": "This Version of the Controls is Not Supported",
    "004": "The Segment Terminator is Invalid",
    "005": "Invalid Interchange ID Qualifier for Sender",
    "006": "Invalid Interchange Sender ID",
    "007": "Invalid Interchange ID Qualifier for Receiver",
    "008": "Invalid Interchange Receiver ID",
    "009": "Unknown Interchange Receiver ID",
    "010": "Invalid Authorization Information Qualifier Value",
    "011": "Invalid Authorization Information Value",
    "012": "Invalid Security Information Qualifier Value",
    "013": "Invalid Security Information Value",
    "014": "Invalid Interchange Date Value",
    "015": "Invalid Interchange Time Value",
    "016": "Invalid Interchange Standards Identifier Value",
    "017": "Invalid Interchange Version ID Value",
    "018": "Invalid Interchange Control Number Value",
    "019": "Invalid Acknowledgment Requested Value",
    "020": "Invalid Test Indicator Value",
    "021": "Invalid Number of Included Groups Value",
    "022": "Invalid Control Structure",
    "023": "Improper (Premature) End-of-File (Transmission)",
    "024": "Invalid Interchange Content",
    "025": "Duplicate Interchange Control Number",
    "026": "Invalid Data Element Separator",
    "027": "Invalid Component Element Separator",
}

ISA = Segment("ISA", "Interchange Control Header", (
    _e("I01", "Authorization Information Qualifier", "ID", 2, 2, MANDATORY,
       {"00": "No Authorization Information Present", "03": "Additional Data Identification"}),
    _e("I02", "Authorization Information", "AN", 10, 10, MANDATORY),
    _e("I03", "Security Information Qualifier", "ID", 2, 2, MANDATORY,
       {"00": "No Security Information Present", "01": "Password"}),
    _e("I04", "Security Information", "AN", 10, 10, MANDATORY),
    _e("I05", "Interchange ID Qualifier", "ID", 2, 2, MANDATORY),
    _e("I06", "Interchange Sender ID", "AN", 15, 15, MANDATORY),
    _e("I05", "Interchange ID Qualifier", "ID", 2, 2, MANDATORY),
    _e("I07", "Interchange Receiver ID", "AN", 15, 15, MANDATORY),
    _e("I08", "Interchange Date", "DT", 6, 6, MANDATORY),
    _e("I09", "Interchange Time", "TM", 4, 4, MANDATORY),
    # ISA11 means two different things: in 00401 it is the standards
    # identifier and is always "U"; from 00501 it is the repetition separator.
    _e("I65", "Repetition Separator / Control Standards Identifier", "AN", 1, 1,
       MANDATORY),
    _e("I11", "Interchange Control Version Number", "ID", 5, 5, MANDATORY,
       {"00401": "Version 4 Release 1", "00501": "Version 5 Release 1"}),
    _e("I12", "Interchange Control Number", "N0", 9, 9, MANDATORY),
    _e("I13", "Acknowledgment Requested", "ID", 1, 1, MANDATORY,
       {"0": "No Interchange Acknowledgment Requested",
        "1": "Interchange Acknowledgment Requested (TA1)"}),
    _e("I14", "Usage Indicator", "ID", 1, 1, MANDATORY,
       {"P": "Production Data", "T": "Test Data", "I": "Information"}),
    _e("I15", "Component Element Separator", "AN", 1, 1, MANDATORY),
), "The outermost envelope, and the segment that declares the delimiters.")

GS = Segment("GS", "Functional Group Header", (
    _e("479", "Functional Identifier Code", "ID", 2, 2, MANDATORY, FUNCTIONAL_GROUP_CODES),
    _e("142", "Application Sender's Code", "AN", 2, 15, MANDATORY),
    _e("124", "Application Receiver's Code", "AN", 2, 15, MANDATORY),
    _e("373", "Date", "DT", 8, 8, MANDATORY),
    _e("337", "Time", "TM", 4, 8, MANDATORY),
    _e("28", "Group Control Number", "N0", 1, 9, MANDATORY),
    _e("455", "Responsible Agency Code", "ID", 1, 2, MANDATORY,
       {"X": "Accredited Standards Committee X12", "T": "Transportation Data Coordinating Committee"}),
    _e("480", "Version / Release / Industry Identifier Code", "AN", 1, 12, MANDATORY),
), "Groups transaction sets of one kind; what a 997 acknowledges.")

GE = Segment("GE", "Functional Group Trailer", (
    _e("97", "Number of Transaction Sets Included", "N0", 1, 6, MANDATORY),
    _e("28", "Group Control Number", "N0", 1, 9, MANDATORY, repeats="GS06"),
), "Ends a functional group: counts its transaction sets and repeats the control number "
   "GS06 gave.")

IEA = Segment("IEA", "Interchange Control Trailer", (
    _e("I16", "Number of Included Functional Groups", "N0", 1, 5, MANDATORY),
    _e("I12", "Interchange Control Number", "N0", 9, 9, MANDATORY,
       repeats="ISA13"),
), "Ends the interchange: counts its functional groups and repeats the control number "
   "ISA13 gave.")

TA1 = Segment("TA1", "Interchange Acknowledgment", (
    _e("I12", "Interchange Control Number", "N0", 9, 9, MANDATORY),
    _e("I08", "Interchange Date", "DT", 6, 6, MANDATORY),
    _e("I09", "Interchange Time", "TM", 4, 4, MANDATORY),
    _e("I17", "Interchange Acknowledgment Code", "ID", 1, 1, MANDATORY,
       {"A": "The Transmitted Interchange Control Structure Header and Trailer Have Been Received and Have No Errors",
        "E": "The Transmitted Interchange Control Structure Header and Trailer Have Been Received and Are Accepted But Errors Are Noted",
        "R": "The Transmitted Interchange Control Structure Header and Trailer are Rejected Because of Errors"}),
    _e("I18", "Interchange Note Code", "ID", 3, 3, MANDATORY,
       INTERCHANGE_NOTE_CODES),
), "Acknowledges the envelope itself, before anything inside it is read.")


def _address_loop(repeat: int = 200) -> Loop:
    return Loop("N1", (
        Use(N1, MANDATORY), Use(N2, max_use=2), Use(N3, max_use=2), Use(N4),
        Use(REF, max_use=12), Use(PER, max_use=3),
    ), OPTIONAL, repeat)


# ---------------------------------------------------------------------------
# X12 transaction sets
# ---------------------------------------------------------------------------

X12_850 = TransactionSet("850", "Purchase Order", "X12", (
    Use(ST, MANDATORY),
    Use(BEG, MANDATORY),
    Use(CUR),
    Use(REF, max_use=12),
    Use(PER, max_use=3),
    Use(FOB, max_use=5),
    Use(ITD, max_use=5),
    Use(DTM, max_use=10),
    _address_loop(),
    Loop("PO1", (
        Use(PO1, MANDATORY),
        Use(PID, max_use=200),
        Use(PO4),
        Use(REF, max_use=12),
        Use(DTM, max_use=10),
        Use(SAC, max_use=25),
        _address_loop(),
    ), MANDATORY, 100000),
    Use(CTT),
    Use(SE, MANDATORY),
), group="PO", version="004010", line_number=("PO1", 1),
   purpose="The buyer orders goods: what, how many, at what price, delivered when.")

X12_855 = TransactionSet("855", "Purchase Order Acknowledgment", "X12", (
    Use(ST, MANDATORY),
    Use(BAK, MANDATORY),
    Use(CUR),
    Use(REF, max_use=12),
    Use(PER, max_use=3),
    Use(DTM, max_use=10),
    _address_loop(),
    Loop("PO1", (
        Use(PO1, MANDATORY),
        Use(ACK, max_use=104),
        Use(PID, max_use=200),
        Use(REF, max_use=12),
        Use(DTM, max_use=10),
        _address_loop(),
    ), OPTIONAL, 100000),
    Use(CTT),
    Use(SE, MANDATORY),
), group="PR", version="004010",
   purpose="The seller answers the order, line by line: accepted, changed or rejected.")

X12_856 = TransactionSet("856", "Ship Notice/Manifest", "X12", (
    Use(ST, MANDATORY),
    Use(BSN, MANDATORY),
    Use(DTM, max_use=10),
    # One flat HL loop, as the standard has it: the tree is carried by the
    # parent pointers in HL02, not by nesting on the wire.
    Loop("HL", (
        Use(HL, MANDATORY),
        Use(LIN),
        Use(SN1),
        Use(PRF),
        Use(PO4),
        Use(PID, max_use=200),
        Use(TD1, max_use=20),
        Use(TD5, max_use=12),
        Use(TD3, max_use=12),
        Use(REF, max_use=200),
        Use(DTM, max_use=10),
        _address_loop(),
    ), MANDATORY, 200000),
    Use(CTT),
    Use(SE, MANDATORY),
), group="SH", version="004010",
   purpose="The seller says what is on the truck, as a tree of shipment, order and item.")

X12_810 = TransactionSet("810", "Invoice", "X12", (
    Use(ST, MANDATORY),
    Use(BIG, MANDATORY),
    Use(CUR),
    Use(REF, max_use=12),
    Use(PER, max_use=3),
    _address_loop(),
    Use(ITD, max_use=5),
    Use(DTM, max_use=10),
    Use(FOB, max_use=5),
    Loop("IT1", (
        Use(IT1, MANDATORY),
        Use(PID, max_use=200),
        Use(REF, max_use=12),
        Use(DTM, max_use=10),
        Use(SAC, max_use=25),
        Use(TXI, max_use=10),
    ), OPTIONAL, 200000),
    Use(TDS, MANDATORY),
    Use(TXI, max_use=10),
    Use(CAD),
    Use(SAC, max_use=25),
    Use(CTT),
    Use(SE, MANDATORY),
), group="IN", version="004010",
   purpose="The seller asks to be paid, referencing the order and the shipment.")

X12_860 = TransactionSet("860", "Purchase Order Change Request", "X12", (
    Use(ST, MANDATORY),
    Use(BCH, MANDATORY),
    Use(CUR),
    Use(REF, max_use=12),
    Use(PER, max_use=3),
    Use(FOB, max_use=5),
    Use(ITD, max_use=5),
    Use(DTM, max_use=10),
    _address_loop(),
    Loop("POC", (
        Use(POC, MANDATORY),
        Use(PID, max_use=200),
        Use(PO4),
        Use(REF, max_use=12),
        Use(DTM, max_use=10),
        Use(SAC, max_use=25),
        _address_loop(),
    ), OPTIONAL, 100000),
    Use(CTT),
    Use(SE, MANDATORY),
), group="PC", version="004010", line_number=("POC", 1),
   purpose="The buyer changes an order it has already placed: a quantity, a "
           "price, a line added or deleted, or the whole order cancelled.")

X12_865 = TransactionSet("865", "Purchase Order Change Acknowledgment", "X12", (
    Use(ST, MANDATORY),
    Use(BCA, MANDATORY),
    Use(CUR),
    Use(REF, max_use=12),
    Use(PER, max_use=3),
    Use(DTM, max_use=10),
    _address_loop(),
    Loop("POC", (
        Use(POC, MANDATORY),
        Use(ACK, max_use=104),
        Use(PID, max_use=200),
        Use(REF, max_use=12),
        Use(DTM, max_use=10),
        _address_loop(),
    ), OPTIONAL, 100000),
    Use(CTT),
    Use(SE, MANDATORY),
), group="CA", version="004010",
   purpose="The seller answers a change request, line by line, in the same "
           "vocabulary the 855 uses.")

X12_820 = TransactionSet("820", "Payment Order/Remittance Advice", "X12", (
    Use(ST, MANDATORY),
    Use(BPR, MANDATORY),
    Use(TRN),
    Use(CUR),
    Use(REF, max_use=99),
    Use(DTM, max_use=99),
    _address_loop(repeat=10),
    # As 004010 has it: the remittance detail sits in ENT loops, each holding
    # the RMR loops for the invoices it pays.
    Loop("ENT", (
        Use(ENT, MANDATORY),
        Loop("ADX", (Use(ADX, MANDATORY), Use(REF, max_use=5),
                     Use(DTM, max_use=5)), OPTIONAL, 200000),
        Loop("RMR", (
            Use(RMR, MANDATORY),
            Use(REF, max_use=99),
            Use(DTM, max_use=10),
            Loop("ADX", (Use(ADX, MANDATORY), Use(REF, max_use=5)),
                 OPTIONAL, 200000),
        ), OPTIONAL, 200000),
    ), OPTIONAL, 200000),
    Use(SE, MANDATORY),
), group="RA", version="004010",
   purpose="The payer says what it paid: the payment in BPR and TRN, and each "
           "invoice it covers in an RMR. Only the remittance-advice use; an "
           "820 that instructs a bank is refused by name.")

X12_997 = TransactionSet("997", "Functional Acknowledgment", "X12", (
    Use(ST, MANDATORY),
    Use(AK1, MANDATORY),
    Loop("AK2", (
        Use(AK2, MANDATORY),
        Loop("AK3", (
            Use(AK3, MANDATORY),
            Use(AK4, max_use=99),
        ), OPTIONAL, 999999),
        Use(AK5, MANDATORY),
    ), OPTIONAL, 999999),
    Use(AK9, MANDATORY),
    Use(SE, MANDATORY),
), group="FA", version="004010",
   purpose="Syntax only: the envelope arrived and parsed, or it did not. "
           "It says nothing about whether the business accepted the order.")


# ---------------------------------------------------------------------------
# EDIFACT
#
# The structural difference from X12 that matters: an EDIFACT element may be
# *composite*, several components packed into one position and separated by
# `:`.  BGM's first element is C002, and C002's first component is 1001, the
# document name code - which is why EDIFACT documentation says "BGM C002/1001"
# where X12 would say "BEG01".
#
# EDIFACT numbers its elements too (1225, 4343, 6063), and those numbers are
# what a CONTRL error names, so they are carried here for the same reason the
# X12 numbers are.
# ---------------------------------------------------------------------------

DOCUMENT_NAME_CODES = {    # 1001
    "220": "Order", "230": "Purchase order change request",
    "231": "Purchase order response", "351": "Despatch advice",
    "380": "Commercial invoice", "381": "Credit note", "83": "Credit note",
    "481": "Remittance advice",
}
MESSAGE_FUNCTION_CODES = {  # 1225
    "9": "Original", "1": "Cancellation", "4": "Change", "5": "Replace",
    "6": "Confirmation", "7": "Duplicate", "3": "Deletion",
}
RESPONSE_TYPE_CODES = {    # 4343 - the verdict an ORDRSP carries
    "AB": "Message acknowledgement",
    "AC": "Acknowledge - with detail and change",
    # D.96A's own names. AI is not X12's AD: "with detail, no change" is
    # 4343's AD too, and AI acknowledges only the changes (#181).
    "AD": "Acknowledge - with detail, no change",
    "AI": "Acknowledge only changes",
    "AP": "Accepted",
    "RE": "Rejected",
}
EDIFACT_DATE_QUALIFIERS = {  # 2005
    "137": "Document/message date/time", "2": "Delivery date/time, requested",
    "4": "Order date/time",
    # A REMADV's settlement date, the counterpart of an 820's BPR16: "Date
    # on which an amount due is made available to the creditor, in
    # accordance with the terms of payment." The EANCOM REMADV guide uses
    # 138 and not 209, and admits one settlement date per advice (#187).
    # Named as the directory names it: Stedi writes "Payment date/time",
    # edifactory and Stylus Studio "Payment date", and edifactory's 137
    # matches this table's existing string exactly.
    "138": "Payment date",
    "11": "Despatch date and/or time", "17": "Delivery date/time, estimated",
    "35": "Delivery date/time, actual",
    # What a seller's response dates a confirmed line with: the delivery
    # date its own schedule gives, not the one the buyer asked for, which is
    # 2 (#305). X12's counterpart is 374's 067.
    "67": "Delivery date/time, current schedule",
    "132": "Arrival date/time, estimated",
    "200": "Pick-up/collection date/time of cargo",
}
EDIFACT_DATE_FORMATS = {   # 2379
    "101": "YYMMDD", "102": "CCYYMMDD", "203": "CCYYMMDDHHMM", "204": "CCYYMMDDHHMMSS",
}
EDIFACT_REFERENCE_QUALIFIERS = {  # 1153
    "ON": "Order number (purchase)", "VN": "Order number (supplier)",
    "DQ": "Delivery note number", "AAK": "Despatch advice number",
    "BM": "Bill of lading number", "IV": "Invoice number",
    "CR": "Customer reference number", "CT": "Contract number",
    "CN": "Carrier's reference number",
    # What a REMADV replacing another names it by: BGM 1225 code 5 says a
    # replacement and "the previous message should be identified in the RFF
    # segment group 1" (#187).
    "RA": "Remittance advice number",
}
EDIFACT_PARTY_QUALIFIERS = {  # 3035
    "BY": "Buyer", "SU": "Supplier", "DP": "Delivery party", "IV": "Invoicee",
    "CN": "Consignee", "CZ": "Consignor", "SE": "Seller", "SF": "Ship from",
    "PR": "Payer", "PE": "Payee",
}
EDIFACT_ITEM_TYPES = {     # 7143
    "IN": "Buyer's item number", "SA": "Supplier's article number",
    "EN": "International Article Number (EAN)", "UP": "UPC",
    "MF": "Manufacturer's article number", "VP": "Vendor part number",
}
EDIFACT_QUANTITY_QUALIFIERS = {  # 6063
    "12": "Despatch quantity", "21": "Ordered quantity", "47": "Invoiced quantity",
    "83": "Backorder quantity", "113": "Quantity to be delivered",
}
EDIFACT_AMOUNT_QUALIFIERS = {  # 5025
    "203": "Line item amount", "79": "Total line items amount",
    "124": "Tax amount", "139": "Total payable amount", "77": "Invoice amount",
    "9": "Amount due/amount payable",
    # For REMADV. 12 carries what is being paid, per document and in total;
    # 9 and 52 describe the invoice it pays. Which of the remittance
    # qualifiers a guide uses varies, and 12 is the one the mock reads - said
    # so, not implied to be the only one.
    "12": "Amount remitted", "52": "Discount amount",
    # For an allowance or charge on an INVOIC (#158): 8 is the amount of the
    # one its ALC group describes, 131 the total of them all.
    "8": "Allowance or charge amount", "131": "Total charges/allowances",
}
EDIFACT_PRICE_QUALIFIERS = {  # 5125
    "AAA": "Calculation net", "AAB": "Calculation gross",
    "AAE": "Information price, excluding tax",
}
EDIFACT_TEXT_QUALIFIERS = {  # 4451
    "AAI": "General information", "AAO": "Error description",
    "ORI": "Order information", "ZZZ": "Mutually defined",
}
EDIFACT_LINE_ACTIONS = {   # 1229, the line-level verb in an ORDCHG
    "1": "Added", "2": "Deleted", "3": "Changed", "4": "No action",
    "5": "Accepted without amendment", "6": "Accepted with amendment",
    "7": "Not accepted",
}
EDIFACT_ACTION_CODES = {   # 0083, in CONTRL
    "4": "This level and all lower levels rejected",
    "7": "This level acknowledged, and all lower levels acknowledged",
    "8": "Interchange received",
}
EDIFACT_SYNTAX_ERRORS = {  # 0085, in CONTRL
    "12": "Invalid value", "13": "Missing",
    "14": "Value not supported in this position",
    "15": "Not supported in this position", "16": "Too many constituents",
    # 26, not 27: 27 is "Security function not supported". Checked against
    # the syntax 3 service code list for 0085.
    "26": "Duplicate detected",
    "28": "References do not match", "29": "Control count does not match "
    "number of instances received",
    "32": "Lower level empty",
    "35": "Too many data element or segment repetitions",
    "36": "Too many segment group repetitions",
    "37": "Invalid type of character(s)",
    "39": "Data element too long", "40": "Data element too short",
}

# UN/ECE Recommendation 20 codes for the X12 units the mock knows about.
# Translating a document between dialects has to translate these too, and
# getting it wrong is the classic way a converted order arrives in the wrong
# multiple.
UOM_TO_EDIFACT = {
    "EA": "PCE", "PC": "PCE", "CA": "CT", "CS": "CT", "CT": "CT", "BX": "BX",
    "DZ": "DZN", "LB": "LBR", "KG": "KGM", "GA": "GLL", "FT": "FOT",
    "M": "MTR", "PL": "PF",
}
UOM_FROM_EDIFACT = {"PCE": "EA", "CT": "CA", "BX": "BX", "DZN": "DZ",
                    "LBR": "LB", "KGM": "KG", "GLL": "GA", "FOT": "FT",
                    "MTR": "M", "PF": "PL"}
# The 6411 codes the mock knows, which are the ones it can translate: a
# document carrying a unit from the other side of UOM_FROM_EDIFACT and no
# further. X12's element 355 is declared with its own subset in all eight
# places it appears; 6411 had none in any of the three, which is the
# asymmetry #239 names. Recommendation 20 has hundreds more, so this refuses
# units D.96A admits - exactly as the X12 side already refuses `LT` - and the
# finding names what is accepted.
EDIFACT_UOM_CODES = {     # 6411
    "PCE": "Piece", "CT": "Carton", "BX": "Box", "DZN": "Dozen",
    "LBR": "Pound", "KGM": "Kilogram", "GLL": "Gallon", "FOT": "Foot",
    "MTR": "Metre", "PF": "Pallet",
}


# -- EDIFACT service segments

UNB = Segment("UNB", "Interchange Header", (
    _c("S001", "Syntax Identifier", (
        _e("0001", "Syntax identifier", "ID", 4, 4, MANDATORY,
           {"UNOA": "Level A character set", "UNOB": "Level B", "UNOC": "Level C (Latin-1)"}),
        _e("0002", "Syntax version number", "N0", 1, 1, MANDATORY),
    ), MANDATORY),
    _c("S002", "Interchange Sender", (
        _e("0004", "Sender identification", "AN", 1, 35, MANDATORY),
        _e("0007", "Partner identification code qualifier", "AN", 1, 4),
    ), MANDATORY),
    _c("S003", "Interchange Recipient", (
        _e("0010", "Recipient identification", "AN", 1, 35, MANDATORY),
        _e("0007", "Partner identification code qualifier", "AN", 1, 4),
    ), MANDATORY),
    _c("S004", "Date/Time of Preparation", (
        _e("0017", "Date", "DT", 6, 8, MANDATORY),
        _e("0019", "Time", "TM", 4, 4, MANDATORY),
    ), MANDATORY),
    _e("0020", "Interchange control reference", "AN", 1, 14, MANDATORY),
    _c("S005", "Recipient's Reference/Password", (
        _e("0022", "Recipient's reference/password", "AN", 1, 14),
        _e("0025", "Recipient's reference/password qualifier", "AN", 2, 2),
    )),
    _e("0026", "Application reference", "AN", 1, 14),
    _e("0029", "Processing priority code", "AN", 1, 1),
    _e("0031", "Acknowledgement request", "N0", 1, 1),
    _e("0032", "Interchange agreement identifier", "AN", 1, 35),
    _e("0035", "Test indicator", "N0", 1, 1),
), "The EDIFACT envelope, and where the test flag lives.")

UNH = Segment("UNH", "Message Header", (
    _e("0062", "Message reference number", "AN", 1, 14, MANDATORY),
    _c("S009", "Message Identifier", (
        _e("0065", "Message type", "AN", 1, 6, MANDATORY),
        _e("0052", "Message version number", "AN", 1, 3, MANDATORY),
        _e("0054", "Message release number", "AN", 1, 3, MANDATORY),
        _e("0051", "Controlling agency", "AN", 1, 2, MANDATORY),
        _e("0057", "Association assigned code", "AN", 1, 6),
    ), MANDATORY),
), "Starts a message and says which one it is: ORDERS:D:96A:UN.")

UNT = Segment("UNT", "Message Trailer", (
    _e("0074", "Number of segments in the message", "N0", 1, 10, MANDATORY),
    _e("0062", "Message reference number", "AN", 1, 14, MANDATORY,
       repeats="UNH01"),
), "Ends a message: counts its segments, UNH and UNT included, and repeats the reference "
   "UNH gave.")

UNZ = Segment("UNZ", "Interchange Trailer", (
    _e("0036", "Interchange control count", "N0", 1, 6, MANDATORY),
    _e("0020", "Interchange control reference", "AN", 1, 14, MANDATORY,
       repeats="UNB05"),
), "Ends the interchange: counts its messages, or its groups when it has them, and "
   "repeats the reference UNB gave.")

# UNG and UNE: ISO 9735 syntax version 3. The parser reads a functional
# group when a sender uses one; the mock never writes one, and neither does
# almost anybody else. Declared so the dictionary can describe a whole
# interchange (#210); the envelope checks do not go through these.
UNG = Segment("UNG", "Functional Group Header", (
    _e("0038", "Functional group identification", "AN", 1, 6, MANDATORY),
    _c("S006", "Application Sender's Identification", (
        _e("0040", "Sender identification", "AN", 1, 35, MANDATORY),
        _e("0007", "Partner identification code qualifier", "AN", 1, 4),
    ), MANDATORY),
    _c("S007", "Application Recipient's Identification", (
        _e("0044", "Recipient's identification", "AN", 1, 35, MANDATORY),
        _e("0007", "Partner identification code qualifier", "AN", 1, 4),
    ), MANDATORY),
    # S004 as UNB has it: syntax version 3 gives 0017 six digits, and the
    # mock reads the eight a version 4 sender writes as well.
    _c("S004", "Date/Time of Preparation", (
        _e("0017", "Date", "DT", 6, 8, MANDATORY),
        _e("0019", "Time", "TM", 4, 4, MANDATORY),
    ), MANDATORY),
    _e("0048", "Functional group reference number", "AN", 1, 14, MANDATORY),
    _e("0051", "Controlling agency", "AN", 1, 2, MANDATORY),
    _c("S008", "Message Version", (
        _e("0052", "Message version number", "AN", 1, 3, MANDATORY),
        _e("0054", "Message release number", "AN", 1, 3, MANDATORY),
        _e("0057", "Association assigned code", "AN", 1, 6),
    ), MANDATORY),
    _e("0058", "Application password", "AN", 1, 14),
), "Starts a functional group of messages of one type. Optional and rare: the "
   "mock reads one and never writes one.")

UNE = Segment("UNE", "Functional Group Trailer", (
    _e("0060", "Number of messages", "N0", 1, 6, MANDATORY),
    _e("0048", "Functional group reference number", "AN", 1, 14, MANDATORY,
       repeats="UNG05"),
), "Ends a functional group: counts its messages and repeats the reference UNG gave.")

# UNA is not a segment in the delimited sense: it is the three letters and
# then six characters in a fixed order, and it is how the delimiters are
# known before any of them can be used. Its six positions are declared as
# elements so the dictionary can name them; nothing splits it on them.
UNA = Segment("UNA", "Service String Advice", (
    _e("UNA1", "Component data element separator", "AN", 1, 1, MANDATORY),
    _e("UNA2", "Data element separator", "AN", 1, 1, MANDATORY),
    _e("UNA3", "Decimal notation", "AN", 1, 1, MANDATORY),
    _e("UNA4", "Release indicator", "AN", 1, 1, MANDATORY),
    _e("UNA5", "Reserved for future use", "AN", 1, 1, MANDATORY),
    _e("UNA6", "Segment terminator", "AN", 1, 1, MANDATORY),
), "Declares the punctuation the interchange uses, before any of it is used: "
   "nine characters in a fixed order, and optional when the defaults apply.")

UNS = Segment("UNS", "Section Control", (
    _e("0081", "Section identification", "ID", 1, 1, MANDATORY,
       {"D": "Header/detail section separation", "S": "Detail/summary section separation"}),
), "Separates the detail section from the summary; easy to forget, and mandatory.")

# -- EDIFACT business segments

BGM = Segment("BGM", "Beginning of Message", (
    _c("C002", "Document/Message Name", (
        _e("1001", "Document/message name, coded", "ID", 1, 3, OPTIONAL, DOCUMENT_NAME_CODES),
        _e("1131", "Code list qualifier", "AN", 1, 3),
        _e("3055", "Code list responsible agency, coded", "AN", 1, 3),
        _e("1000", "Document/message name", "AN", 1, 35),
    )),
    # Not a composite in D.96A: the number stands on its own as element 1004,
    # and C106 - a number, a version in 1056 and a revision in 1060 - belongs
    # to a later directory. The mock wrote an ORDCHG's change sequence in that
    # 1060 until #186; it now writes the change request's own number here and
    # names the order in RFF+ON, which is where D.96A puts it.
    _e("1004", "Document/message number", "AN", 1, 35),
    _e("1225", "Message function, coded", "ID", 1, 3, OPTIONAL, MESSAGE_FUNCTION_CODES),
    _e("4343", "Response type, coded", "ID", 1, 3, OPTIONAL, RESPONSE_TYPE_CODES),
), "What kind of document this is, its number, and - in a response - the verdict.")

E_DTM = Segment("DTM", "Date/Time/Period", (
    _c("C507", "Date/Time/Period", (
        _e("2005", "Date/time/period qualifier", "ID", 1, 3,
           MANDATORY, EDIFACT_DATE_QUALIFIERS),
        _e("2380", "Date/time/period", "AN", 1, 35),
        _e("2379", "Date/time/period format qualifier", "ID", 1, 3, OPTIONAL,
           EDIFACT_DATE_FORMATS),
    ), MANDATORY),
), "A date, its meaning and its format - EDIFACT states the format explicitly.")

RFF = Segment("RFF", "Reference", (
    _c("C506", "Reference", (
        _e("1153", "Reference qualifier", "ID", 1, 3, MANDATORY,
           EDIFACT_REFERENCE_QUALIFIERS),
        # an..35 in D.96A, which is the directory these messages declare.
        # 70 is D01B's, and accepting a 40-character reference here means a
        # translator that only knows D.96A rejects what the mock waved
        # through - the lie discovered in production.
        _e("1154", "Reference number", "AN", 1, 35),
        _e("1156", "Line number", "AN", 1, 6),
        _e("4000", "Reference version number", "AN", 1, 35),
    # Four components, and complete: 1060 is a later directory's, so a fifth
    # here is a reference the D.96A these messages declare cannot carry.
    ), MANDATORY, full_width=4),
), "A reference to something else, named by its qualifier: the order, the seller's "
   "order, a delivery note.")

NAD = Segment("NAD", "Name and Address", (
    _e("3035", "Party qualifier", "ID", 1, 3, MANDATORY,
       EDIFACT_PARTY_QUALIFIERS),
    _c("C082", "Party Identification Details", (
        _e("3039", "Party id. identification", "AN", 1, 35, MANDATORY),
        _e("1131", "Code list qualifier", "AN", 1, 3),
        _e("3055", "Code list responsible agency, coded", "AN", 1, 3),
    )),
    _c("C058", "Name and Address", (
        _e("3124", "Name and address line", "AN", 1, 35, MANDATORY),
    )),
    _c("C080", "Party Name", (
        _e("3036", "Party name", "AN", 1, 35, MANDATORY),
        _e("3036", "Party name", "AN", 1, 35),
        _e("3045", "Party name format, coded", "AN", 1, 3),
    )),
    _c("C059", "Street", (
        _e("3042", "Street and number/p.o. box", "AN", 1, 35, MANDATORY),
        _e("3042", "Street and number/p.o. box", "AN", 1, 35),
    )),
    _e("3164", "City name", "AN", 1, 35),
    _e("3229", "Country sub-entity identification", "AN", 1, 9),
    _e("3251", "Postcode identification", "AN", 1, 17),
    _e("3207", "Country, coded", "AN", 1, 3),
), "A party and its address, in one segment - where X12 uses N1/N3/N4.")

CUX = Segment("CUX", "Currencies", (
    _c("C504", "Currency Details", (
        _e("6347", "Currency details qualifier", "ID", 1, 3, MANDATORY,
           {"2": "Reference currency", "3": "Target currency", "4": "Invoicing currency"}),
        _e("6345", "Currency, coded", "ID", 3, 3, OPTIONAL, CURRENCY_CODES),
        _e("6343", "Currency qualifier", "ID", 1, 3),
        _e("6348", "Currency rate base", "N0", 1, 4),
    )),
    _c("C504", "Currency Details", (
        _e("6347", "Currency details qualifier", "ID", 1, 3, MANDATORY),
        _e("6345", "Currency, coded", "ID", 3, 3),
    )),
    _e("5402", "Rate of exchange", "R", 1, 12),
), "The currency the document's amounts are in.")

PAT = Segment("PAT", "Payment Terms Basis", (
    _e("4279", "Payment terms type qualifier", "ID", 1, 3, MANDATORY,
       {"1": "Basic", "3": "Fixed date", "20": "Penalty terms", "22": "Discount"}),
    _c("C110", "Payment Terms", (
        _e("4277", "Terms of payment identification", "AN", 1, 17, MANDATORY),
        _e("1131", "Code list qualifier", "AN", 1, 3),
        _e("3055", "Code list responsible agency, coded", "AN", 1, 3),
        _e("4276", "Terms of payment", "AN", 1, 35),
    )),
    _c("C112", "Terms/Time Information", (
        _e("2475", "Payment time reference, coded", "ID", 1, 3, MANDATORY),
        _e("2009", "Time relation, coded", "ID", 1, 3),
        _e("2151", "Type of period, coded", "ID", 1, 3),
        _e("2152", "Number of periods", "N0", 1, 3),
    )),
), "Payment terms: the kind of terms, and when payment falls due.")

LIN_E = Segment("LIN", "Line Item", (
    _e("1082", "Line item number", "AN", 1, 6),
    _e("1229", "Action request/notification, coded", "ID", 1, 3,
       OPTIONAL, EDIFACT_LINE_ACTIONS),
    _c("C212", "Item Number Identification", (
        _e("7140", "Item number", "AN", 1, 35),
        _e("7143", "Item number type, coded", "ID", 1, 3, OPTIONAL, EDIFACT_ITEM_TYPES),
        _e("1131", "Code list qualifier", "AN", 1, 3),
        _e("3055", "Code list responsible agency, coded", "AN", 1, 3),
    )),
), "One line, and the item number the parties agreed to identify it by.")

PIA = Segment("PIA", "Additional Product ID", (
    _e("4347", "Product id. function qualifier", "ID", 1, 3, MANDATORY,
       {"1": "Additional identification", "5": "Product identification"}),
    # C212 as LIN declares it, rather than the shorter version this segment
    # used to carry: a composite is one thing in the standard, and the two
    # definitions disagreeing meant PIA02's last two components went
    # unchecked while LIN03's were checked.
    _c("C212", "Item Number Identification", (
        _e("7140", "Item number", "AN", 1, 35, MANDATORY),
        _e("7143", "Item number type, coded", "ID", 1, 3, OPTIONAL, EDIFACT_ITEM_TYPES),
        _e("1131", "Code list qualifier", "AN", 1, 3),
        _e("3055", "Code list responsible agency, coded", "AN", 1, 3),
    ), MANDATORY),
# PIA carries up to five C212s; the one above is the one worth checking, and
# an article number in PIA03 is not an error for being the second.
), "Any further item numbers - a UPC beside the supplier's article number.",
   full_width=6)

IMD = Segment("IMD", "Item Description", (
    # D.96A has eight codes here. The mock listed five, and had A and E the
    # wrong way round: A is the LONG description and E the short one (#317).
    # A, D, E and F each carry free text in 7008; B and X pair a code with a
    # gloss; C and S are codes alone.
    _e("7077", "Item description type, coded", "ID", 1, 3, OPTIONAL,
       {"A": "Free-form long description", "B": "Code and text",
        "C": "Code (from industry code list)", "D": "Free-form price look up",
        "E": "Free-form short description", "F": "Free-form",
        "S": "Structured (from industry code list)",
        "X": "Semi-structured (code + text)"}),
    _e("7081", "Item characteristic, coded", "ID", 1, 3),
    _c("C273", "Item Description", (
        _e("7009", "Item description identification", "AN", 1, 17),
        _e("1131", "Code list qualifier", "AN", 1, 3),
        _e("3055", "Code list responsible agency, coded", "AN", 1, 3),
        _e("7008", "Item description", "AN", 1, 35),
        _e("7008", "Item description", "AN", 1, 35),
        _e("3453", "Language, coded", "ID", 1, 3),
    )),
), "A description of the item in words.")

QTY = Segment("QTY", "Quantity", (
    _c("C186", "Quantity Details", (
        _e("6063", "Quantity qualifier", "ID", 1, 3, MANDATORY,
           EDIFACT_QUANTITY_QUALIFIERS),
        _e("6060", "Quantity", "R", 1, 15, MANDATORY),
        _e("6411", "Measure unit qualifier", "AN", 1, 3, OPTIONAL,
           EDIFACT_UOM_CODES),
    ), MANDATORY),
), "A quantity, named by what kind it is - ordered, confirmed, despatched, invoiced.")

PRI = Segment("PRI", "Price Details", (
    _c("C509", "Price Information", (
        _e("5125", "Price qualifier", "ID", 1, 3, MANDATORY, EDIFACT_PRICE_QUALIFIERS),
        _e("5118", "Price", "R", 1, 15),
        _e("5375", "Price type, coded", "ID", 1, 3),
        _e("5387", "Price type qualifier", "ID", 1, 3),
        _e("5284", "Unit price basis", "R", 1, 9),
        _e("6411", "Measure unit qualifier", "AN", 1, 3, OPTIONAL,
           EDIFACT_UOM_CODES),
    )),
), "The unit price of the line.")

MOA = Segment("MOA", "Monetary Amount", (
    _c("C516", "Monetary Amount", (
        _e("5025", "Monetary amount type qualifier", "ID", 1, 3, MANDATORY,
           EDIFACT_AMOUNT_QUALIFIERS),
        _e("5004", "Monetary amount", "R", 1, 18),
        _e("6345", "Currency, coded", "ID", 3, 3),
        _e("6343", "Currency qualifier", "ID", 1, 3),
        _e("4405", "Status, coded", "ID", 1, 3),
    ), MANDATORY),
), "An amount, named by what it is an amount of - unlike X12's positional TDS.")

FTX = Segment("FTX", "Free Text", (
    _e("4451", "Text subject qualifier", "ID", 1, 3, MANDATORY, EDIFACT_TEXT_QUALIFIERS),
    _e("4453", "Text function, coded", "ID", 1, 3),
    _c("C107", "Text Reference", (
        _e("4441", "Free text, coded", "AN", 1, 17, MANDATORY),
    )),
    _c("C108", "Text Literal", (
        _e("4440", "Free text", "AN", 1, 70, MANDATORY),
        _e("4440", "Free text", "AN", 1, 70),
    )),
), "Prose. In a response it carries the reason a line was changed or refused.")

TDT = Segment("TDT", "Transport Information", (
    _e("8051", "Transport stage qualifier", "ID", 1, 3, MANDATORY,
       {"20": "Main carriage transport", "10": "Pre-carriage", "30": "On-carriage"}),
    _e("8028", "Conveyance reference number", "AN", 1, 17),
    _c("C220", "Mode of Transport", (
        _e("8067", "Mode of transport, coded", "ID", 1, 3),
        _e("8066", "Mode of transport", "AN", 1, 17),
    )),
    _c("C228", "Transport Means", (
        _e("8179", "Type of means of transport identification", "AN", 1, 8),
        _e("8178", "Type of means of transport", "AN", 1, 17),
    )),
    _c("C040", "Carrier", (
        _e("3127", "Carrier identification", "AN", 1, 17),
        _e("1131", "Code list qualifier", "AN", 1, 3),
        _e("3055", "Code list responsible agency, coded", "AN", 1, 3),
        _e("3128", "Carrier name", "AN", 1, 35),
    )),
), "Who carries the consignment, and by what means of transport.")

CPS = Segment("CPS", "Consignment Packing Sequence", (
    _e("7164", "Hierarchical id. number", "AN", 1, 12, MANDATORY),
    _e("7166", "Hierarchical parent id.", "AN", 1, 12),
    _e("7075", "Packaging level, coded", "ID", 1, 3),
), "The despatch advice's answer to HL: a packing hierarchy by parent pointer.")

PAC = Segment("PAC", "Package", (
    _e("7224", "Number of packages", "N0", 1, 8),
    _c("C531", "Packaging Details", (
        _e("7075", "Packaging level, coded", "ID", 1, 3),
    )),
    _c("C202", "Package Type", (
        _e("7065", "Type of packages identification", "AN", 1, 17),
        _e("1131", "Code list qualifier", "AN", 1, 3),
        _e("3055", "Code list responsible agency, coded", "AN", 1, 3),
        _e("7064", "Type of packages", "AN", 1, 35),
    )),
), "How many packages, and of what kind.")

CNT = Segment("CNT", "Control Total", (
    _c("C270", "Control", (
        _e("6069", "Control qualifier", "ID", 1, 3, MANDATORY,
           {"1": "Algebraic total of quantity values", "2": "Number of line items in message",
            "4": "Number of lines in message", "11": "Total quantity"}),
        _e("6066", "Control value", "R", 1, 18, MANDATORY),
        _e("6411", "Measure unit qualifier", "AN", 1, 3, OPTIONAL,
           EDIFACT_UOM_CODES),
    ), MANDATORY),
), "A control total: what is counted, and the count.")

# -- CONTRL

UCI = Segment("UCI", "Interchange Response", (
    _e("0020", "Interchange control reference", "AN", 1, 14, MANDATORY),
    _c("S002", "Interchange Sender", (
        _e("0004", "Sender identification", "AN", 1, 35, MANDATORY),
        _e("0007", "Partner identification code qualifier", "AN", 1, 4),
    ), MANDATORY),
    _c("S003", "Interchange Recipient", (
        _e("0010", "Recipient identification", "AN", 1, 35, MANDATORY),
        _e("0007", "Partner identification code qualifier", "AN", 1, 4),
    ), MANDATORY),
    _e("0083", "Action code", "ID", 1, 3, MANDATORY, EDIFACT_ACTION_CODES),
    _e("0085", "Syntax error code", "ID", 1, 3, OPTIONAL, EDIFACT_SYNTAX_ERRORS),
    _e("0013", "Service segment tag", "ID", 3, 3),
    _c("S011", "Data Element Identification", (
        _e("0098", "Erroneous data element position in segment", "N0", 1, 3,
           MANDATORY),
        _e("0104", "Erroneous component data element position", "N0", 1, 3),
    )),
), "The verdict on the interchange as a whole.")

UCM = Segment("UCM", "Message Response", (
    _e("0062", "Message reference number", "AN", 1, 14, MANDATORY),
    _c("S009", "Message Identifier", (
        _e("0065", "Message type", "AN", 1, 6, MANDATORY),
        _e("0052", "Message version number", "AN", 1, 3, MANDATORY),
        _e("0054", "Message release number", "AN", 1, 3, MANDATORY),
        _e("0051", "Controlling agency", "AN", 1, 2, MANDATORY),
    ), MANDATORY),
    _e("0083", "Action code", "ID", 1, 3, MANDATORY, EDIFACT_ACTION_CODES),
    _e("0085", "Syntax error code", "ID", 1, 3, OPTIONAL, EDIFACT_SYNTAX_ERRORS),
    # The service segment at fault, when it is the message's own UNH or UNT.
    _e("0013", "Service segment tag", "ID", 3, 3),
    _c("S011", "Data Element Identification", (
        _e("0098", "Erroneous data element position in segment", "N0", 1, 3,
           MANDATORY),
        _e("0104", "Erroneous component data element position", "N0", 1, 3),
    )),
), "The verdict on one message inside the interchange.")

UCS = Segment("UCS", "Segment Error Indication", (
    _e("0096", "Segment position in message body", "N0", 1, 6, MANDATORY),
    _e("0085", "Syntax error code", "ID", 1, 3, OPTIONAL, EDIFACT_SYNTAX_ERRORS),
), "Which segment was wrong, counted from UNH as segment 1.")

UCD = Segment("UCD", "Data Element Error Indication", (
    _e("0085", "Syntax error code", "ID", 1, 3, MANDATORY, EDIFACT_SYNTAX_ERRORS),
    _c("S011", "Data Element Identification", (
        _e("0098", "Erroneous data element position in segment", "N0", 1, 3, MANDATORY),
        _e("0104", "Erroneous component data element position", "N0", 1, 3),
        _e("0136", "Erroneous data element occurrence", "N0", 1, 6),
    ), MANDATORY),
), "Which element of that segment, and which component of it.")


# ---------------------------------------------------------------------------
# EDIFACT messages (D.96A, the release still most widely traded)
# ---------------------------------------------------------------------------

DOC = Segment("DOC", "Document/Message Details", (
    _c("C002", "Document/Message Name", (
        _e("1001", "Document/message name, coded", "ID", 1, 3, OPTIONAL, DOCUMENT_NAME_CODES),
        _e("1131", "Code list qualifier", "AN", 1, 3),
        _e("3055", "Code list responsible agency, coded", "AN", 1, 3),
        _e("1000", "Document/message name", "AN", 1, 35),
    ), MANDATORY),
    _c("C503", "Document/Message Details", (
        _e("1004", "Document/message number", "AN", 1, 35),
        _e("1373", "Document/message status, coded", "ID", 1, 3),
        _e("1366", "Document/message source", "AN", 1, 35),
        _e("3453", "Language, coded", "ID", 1, 3),
    )),
    _e("3153", "Communication channel identifier, coded", "ID", 1, 3),
    _e("1220", "Number of copies of document required", "N0", 1, 2),
    _e("1218", "Number of originals of document required", "N0", 1, 2),
), "One document the remittance covers - an invoice, 380, by its number.")

AJT = Segment("AJT", "Adjustment Details", (
    _e("4465", "Adjustment reason, coded", "ID", 1, 3, MANDATORY),
    _e("1082", "Line item number", "AN", 1, 6),
), "Why what is paid differs from what was invoiced. Carried, not judged.")


ALC = Segment("ALC", "Allowance or Charge", (
    _e("5463", "Allowance or charge qualifier", "ID", 1, 3, MANDATORY,
       {"A": "Allowance", "C": "Charge", "N": "No allowance or charge"}),
    _c("C552", "Allowance/Charge Information", (
        _e("1230", "Allowance or charge number", "AN", 1, 35),
        _e("5189", "Charge/allowance description, coded", "ID", 1, 3),
    )),
    _e("4471", "Settlement, coded", "ID", 1, 3),
    _e("1227", "Calculation sequence indicator, coded", "ID", 1, 3),
    _c("C214", "Special Services Identification", (
        _e("7161", "Special services, coded", "ID", 1, 3),
        _e("1131", "Code list qualifier", "AN", 1, 3),
        _e("3055", "Code list responsible agency, coded", "AN", 1, 3),
        _e("7160", "Special service", "AN", 1, 35),
        _e("7160", "Special service", "AN", 1, 35),
    )),
), "An allowance (A) or a charge (C): freight, a promotion, a handling fee. "
   "Its amount is the MOA+8 in its group.")


def _alc_group(repeat: int = 99) -> Loop:
    """An allowance or charge, and its amount (#158).

    D.96A's ALC groups hold more - ALI, RFF, QTY, PCD, RTE, TAX - of which
    the mock reads only the amount, so only the MOA is declared.
    """
    return Loop("ALC", (Use(ALC, MANDATORY), Use(MOA, max_use=2)), OPTIONAL,
                repeat)


def _edifact_party_group(repeat: int = 99) -> Loop:
    return Loop("NAD", (
        Use(NAD, MANDATORY),
        Loop("RFF", (Use(RFF, MANDATORY),), OPTIONAL, 9),
    ), OPTIONAL, repeat)


EDIFACT_ORDERS = TransactionSet("ORDERS", "Purchase Order Message", "EDIFACT", (
    Use(UNH, MANDATORY),
    Use(BGM, MANDATORY),
    Use(E_DTM, max_use=35),
    Use(FTX, max_use=99),
    Loop("RFF", (Use(RFF, MANDATORY), Use(E_DTM)), OPTIONAL, 99),
    _edifact_party_group(),
    Loop("CUX", (Use(CUX, MANDATORY), Use(E_DTM, max_use=5)), OPTIONAL, 99),
    Loop("PAT", (Use(PAT, MANDATORY), Use(E_DTM, max_use=5)), OPTIONAL, 10),
    Loop("LIN", (
        Use(LIN_E, MANDATORY),
        Use(PIA, max_use=25),
        Use(IMD, max_use=99),
        Use(QTY, max_use=99),
        Use(E_DTM, max_use=35),
        Use(MOA, max_use=30),
        Use(FTX, max_use=99),
        Loop("PRI", (Use(PRI, MANDATORY),), OPTIONAL, 25),
        Loop("RFF", (Use(RFF, MANDATORY), Use(E_DTM)), OPTIONAL, 99),
        _edifact_party_group(),
    ), OPTIONAL, 200000),
    Use(UNS, MANDATORY),
    Use(CNT, max_use=10),
    Use(UNT, MANDATORY),
), version="D:96A:UN", line_number=("LIN", 1),
   purpose="The EDIFACT order. Same intent as an 850; almost nothing in common at the surface.")

EDIFACT_ORDRSP = TransactionSet("ORDRSP", "Purchase Order Response Message", "EDIFACT", (
    Use(UNH, MANDATORY),
    Use(BGM, MANDATORY),
    Use(E_DTM, max_use=35),
    Use(FTX, max_use=99),
    Loop("RFF", (Use(RFF, MANDATORY), Use(E_DTM)), OPTIONAL, 99),
    _edifact_party_group(),
    Loop("CUX", (Use(CUX, MANDATORY),), OPTIONAL, 99),
    Loop("LIN", (
        Use(LIN_E, MANDATORY),
        Use(PIA, max_use=25),
        Use(IMD, max_use=99),
        Use(QTY, max_use=99),
        Use(E_DTM, max_use=35),
        Use(MOA, max_use=30),
        Use(FTX, max_use=99),
        Loop("PRI", (Use(PRI, MANDATORY),), OPTIONAL, 25),
        Loop("RFF", (Use(RFF, MANDATORY),), OPTIONAL, 99),
    ), OPTIONAL, 200000),
    Use(UNS, MANDATORY),
    Use(CNT, max_use=10),
    Use(UNT, MANDATORY),
), version="D:96A:UN",
   purpose="The seller's answer. The verdict is in BGM's response type code and, "
           "line by line, in the confirmed quantity.")

# ORDCHG has the same shape as ORDERS - it is the same message with a
# different document code in BGM and a verb on each line - so it is built from
# the same parts rather than written out again.
EDIFACT_ORDCHG = TransactionSet("ORDCHG", "Purchase Order Change Request Message",
                                "EDIFACT", EDIFACT_ORDERS.children,
   version="D:96A:UN", line_number=("LIN", 1),
   purpose="The EDIFACT change request. BGM carries document code 230 and "
           "each LIN carries an action code; there is no separate change "
           "acknowledgment message, so an ORDRSP answers it.")

EDIFACT_DESADV = TransactionSet("DESADV", "Despatch Advice Message", "EDIFACT", (
    Use(UNH, MANDATORY),
    Use(BGM, MANDATORY),
    Use(E_DTM, max_use=10),
    Loop("RFF", (Use(RFF, MANDATORY), Use(E_DTM)), OPTIONAL, 10),
    _edifact_party_group(),
    Loop("TDT", (Use(TDT, MANDATORY), Use(E_DTM, max_use=5)), OPTIONAL, 10),
    Loop("CPS", (
        Use(CPS, MANDATORY),
        Loop("PAC", (Use(PAC, MANDATORY),), OPTIONAL, 1000),
        Loop("LIN", (
            Use(LIN_E, MANDATORY),
            Use(PIA, max_use=10),
            Use(IMD, max_use=25),
            Use(QTY, max_use=10),
            Use(E_DTM, max_use=5),
            Use(FTX, max_use=5),
            Loop("RFF", (Use(RFF, MANDATORY),), OPTIONAL, 10),
        ), OPTIONAL, 9999),
    ), MANDATORY, 9999),
    Use(UNT, MANDATORY),
), version="D:96A:UN",
   purpose="What is on the truck. The CPS packing hierarchy plays the part X12 gives to HL.")

EDIFACT_INVOIC = TransactionSet("INVOIC", "Invoice Message", "EDIFACT", (
    Use(UNH, MANDATORY),
    Use(BGM, MANDATORY),
    Use(E_DTM, max_use=35),
    Use(FTX, max_use=99),
    Loop("RFF", (Use(RFF, MANDATORY), Use(E_DTM)), OPTIONAL, 99),
    _edifact_party_group(),
    Loop("CUX", (Use(CUX, MANDATORY), Use(E_DTM, max_use=5)), OPTIONAL, 99),
    Loop("PAT", (Use(PAT, MANDATORY), Use(E_DTM, max_use=5)), OPTIONAL, 10),
    _alc_group(),
    Loop("LIN", (
        Use(LIN_E, MANDATORY),
        Use(PIA, max_use=25),
        Use(IMD, max_use=99),
        Use(QTY, max_use=99),
        Use(E_DTM, max_use=35),
        Use(MOA, max_use=30),
        Use(FTX, max_use=99),
        Loop("PRI", (Use(PRI, MANDATORY),), OPTIONAL, 25),
        Loop("RFF", (Use(RFF, MANDATORY),), OPTIONAL, 99),
        _alc_group(),
    ), OPTIONAL, 200000),
    Use(UNS, MANDATORY),
    Use(MOA, max_use=100),
    Use(CNT, max_use=10),
    _alc_group(15),
    Use(UNT, MANDATORY),
), version="D:96A:UN",
   purpose="The EDIFACT invoice. Every total is a named MOA, where X12 puts them "
           "in fixed positions of TDS.")

EDIFACT_REMADV = TransactionSet("REMADV", "Remittance Advice Message", "EDIFACT", (
    Use(UNH, MANDATORY),
    Use(BGM, MANDATORY),
    Use(E_DTM, max_use=5),
    Loop("RFF", (Use(RFF, MANDATORY), Use(E_DTM, max_use=5)), OPTIONAL, 5),
    _edifact_party_group(),
    # D.96A's SG3: five, not the nine declared here until #298. The number
    # was this file's own and I had repeated it as the standard's.
    Loop("CUX", (Use(CUX, MANDATORY), Use(E_DTM, max_use=5)), OPTIONAL, 5),
    Loop("DOC", (
        Use(DOC, MANDATORY),
        Use(MOA, MANDATORY, max_use=5),
        Use(E_DTM, max_use=5),
        Use(RFF, max_use=5),
        # SG5: a currency for this document, where the header's is for the
        # advice. An advice paying invoices in more than one currency says so
        # here, and before #298 the segment was reported as unexpected.
        #
        # D.96A has a third, SG9, inside the line group SG8. This message
        # declares no line group, so that one has nowhere to go and is not
        # declared: a CUX inside a line is still an unexpected segment here,
        # which is honest while LIN is absent.
        Loop("CUX5", (Use(CUX, MANDATORY), Use(E_DTM, max_use=5)), OPTIONAL, 5),
        Loop("AJT", (Use(AJT, MANDATORY), Use(MOA, max_use=5),
                     Use(FTX, max_use=5)), OPTIONAL, 100),
    ), MANDATORY, 9999),
    Use(UNS, MANDATORY),
    # Optional here: whether D.96A makes the summary MOA mandatory is not
    # certain enough to refuse a remittance over.
    Use(MOA, max_use=5),
    Use(UNT, MANDATORY),
), version="D:96A:UN",
   purpose="The EDIFACT remittance advice: a DOC group per invoice paid, each "
           "with its MOA+12 amount remitted, and the total in the MOA+12 "
           "after UNS.")

EDIFACT_CONTRL = TransactionSet("CONTRL", "Syntax and Service Report Message", "EDIFACT", (
    Use(UNH, MANDATORY),
    Use(UCI, MANDATORY),
    Loop("UCM", (
        Use(UCM, MANDATORY),
        Loop("UCS", (Use(UCS, MANDATORY), Use(UCD, max_use=99)), OPTIONAL, 999),
    ), OPTIONAL, 999999),
    Use(UNT, MANDATORY),
), version="D:3:UN",
   purpose="EDIFACT's 997: syntax only, and no opinion about the business.")


# ---------------------------------------------------------------------------
# Registries
#
# `KIND` is how the rest of the package stays dialect-agnostic.  The pipeline
# reasons about an order, a response, a despatch and an invoice; only the
# reader and writer care that an order is called 850 here and ORDERS there.
# ---------------------------------------------------------------------------

ORDER = "order"
CHANGE = "change"
CHANGE_RESPONSE = "change-response"
RESPONSE = "response"
DESPATCH = "despatch"
INVOICE = "invoice"
REMITTANCE = "remittance"
ACKNOWLEDGMENT = "acknowledgment"
# Not a transaction set: X12's TA1 sits between ISA and IEA on its own and
# answers for the envelope. It has no counterpart in EDIFACT, where UCI in the
# CONTRL does the same job. Which is why it is not one of the KINDS.
INTERCHANGE_ACKNOWLEDGMENT = "interchange-acknowledgment"

KINDS = (ORDER, CHANGE, CHANGE_RESPONSE, RESPONSE, DESPATCH, INVOICE,
         REMITTANCE, ACKNOWLEDGMENT)

# Which way each kind travels. A buyer sends orders and changes and receives
# the answers; a seller the reverse. Acknowledgments go both ways. The mock
# sells today, but the table is keyed on the role, not on "the seller", so a
# partner the mock buys from is a change to the role rather than to this.
SELLER = "seller"
BUYER = "buyer"
RECEIVED_BY = {
    # A seller is told what it has been paid; a buyer pays, and is never sent
    # a remittance by the supplier it pays.
    SELLER: frozenset({ORDER, CHANGE, REMITTANCE, ACKNOWLEDGMENT}),
    BUYER: frozenset({RESPONSE, CHANGE_RESPONSE, DESPATCH, INVOICE,
                      ACKNOWLEDGMENT}),
}

X12_SETS = {s.code: s for s in (X12_850, X12_855, X12_856, X12_810, X12_860,
                                X12_865, X12_820, X12_997)}
EDIFACT_SETS = {s.code: s for s in (EDIFACT_ORDERS, EDIFACT_ORDRSP,
                                    EDIFACT_ORDCHG, EDIFACT_DESADV,
                                    EDIFACT_INVOIC, EDIFACT_REMADV,
                                    EDIFACT_CONTRL)}
SETS = {("X12", code): s for code, s in X12_SETS.items()}
SETS.update({("EDIFACT", code): s for code, s in EDIFACT_SETS.items()})

DIALECTS = ("X12", "EDIFACT")

SET_FOR_KIND = {
    "X12": {ORDER: "850", CHANGE: "860", CHANGE_RESPONSE: "865",
            RESPONSE: "855", DESPATCH: "856", INVOICE: "810",
            REMITTANCE: "820", ACKNOWLEDGMENT: "997"},
    # EDIFACT has no separate change acknowledgment: ORDRSP answers both an
    # ORDERS and an ORDCHG, which is the difference most likely to catch out
    # somebody porting a mapping from X12.
    "EDIFACT": {ORDER: "ORDERS", CHANGE: "ORDCHG", CHANGE_RESPONSE: "ORDRSP",
                RESPONSE: "ORDRSP", DESPATCH: "DESADV", INVOICE: "INVOIC",
                REMITTANCE: "REMADV", ACKNOWLEDGMENT: "CONTRL"},
}
# Inverting the map is ambiguous where one code serves two kinds - EDIFACT's
# ORDRSP is both a response and a change response - so the plain `response` is
# declared to win, and the change path decides for itself from what the
# document says.
KIND_OF = {}
for _dialect, _map in SET_FOR_KIND.items():
    for _kind, _code in _map.items():
        if (_dialect, _code) in KIND_OF and _kind == CHANGE_RESPONSE:
            continue
        KIND_OF[(_dialect, _code)] = _kind


# ---------------------------------------------------------------------------
# Versions
#
# Every set is declared once, at the first version listed for its dialect.
# A later version is described by the segments that differ in it and nothing
# else: the set at that version is the declared one with those segments
# swapped in. Only differences the mock is sure of are recorded; a segment not
# listed is taken to be the same in both, which for the segments these sets
# use is very nearly true.
# ---------------------------------------------------------------------------

VERSIONS = {"X12": ("004010", "005010"), "EDIFACT": ("D:96A:UN",)}

REVISIONS: Dict[Tuple[str, str], Dict[str, Segment]] = {
    ("X12", "005010"): {
        "ST": ST_005010, "AK1": AK1_005010, "AK2": AK2_005010,
        # The two segments the mock uses that 005010 made one element wider:
        # BIG11 is a second Action Code and N407 the Country Subdivision
        # Code (#202).
        "BIG": dataclasses.replace(BIG, full_width=11),
        "N4": dataclasses.replace(N4, full_width=7),
    },
}

# Where a version changes a data element itself rather than one segment's
# use of it. The length belongs to the element, so it changes everywhere the
# element is used: 005010 widened 127 Reference Identification from 1/30 to
# 1/50 in REF02, BAK08, TRN02, RMR02 and every other position that carries it
# - not only in REF, which is all a hand-written revision once widened (#173).
ELEMENT_WIDTHS: Dict[Tuple[str, str], Dict[str, int]] = {
    ("X12", "005010"): {"127": 50},
}


def _widened(segment: Segment, widths: Dict[str, int]) -> Segment:
    """`segment` with the named elements' maximum lengths changed, composites too."""
    def widen(elements: Tuple[Element, ...]) -> Tuple[Element, ...]:
        out = []
        for element in elements:
            if element.composite:
                out.append(dataclasses.replace(
                    element, components=widen(element.components)))
            elif element.ref in widths:
                out.append(dataclasses.replace(element, max_len=widths[element.ref]))
            else:
                out.append(element)
        return tuple(out)
    return dataclasses.replace(segment, elements=widen(segment.elements))


def _carries(segment: Segment, refs) -> bool:
    return any(element.ref in refs or any(c.ref in refs for c in element.components)
               for element in segment.elements)


# Derived, not written out: every segment the dialect's sets use that carries
# a widened element gets a revision, applied over any revision it already has.
for (_dialect, _version), _widths in ELEMENT_WIDTHS.items():
    _overrides = REVISIONS.setdefault((_dialect, _version), {})
    for (_set_dialect, _code), _definition in SETS.items():
        if _set_dialect != _dialect:
            continue
        for _use, _loop in _definition.uses():
            if _carries(_use.segment, _widths):
                _base = _overrides.get(_use.tag, _use.segment)
                _overrides[_use.tag] = _widened(_base, _widths)

# The 005010 REF, by the name it has always had.
REF_005010 = REVISIONS[("X12", "005010")]["REF"]

_REVISED: Dict[Tuple[str, str, str], TransactionSet] = {}


def base_version(dialect: str, version: str) -> str:
    """The version a GS08 or UNH names, as the dictionary keys it.

    GS08 carries an industry suffix after the six-digit version -
    `004010VICS`, `005010X222A1` - which names an implementation guide, not
    a different standard, so only the first six characters count.
    """
    if dialect == "X12":
        return (version or "")[:6]
    parts = (version or "").split(":")
    return ":".join((parts + ["", "", "UN"])[:3]) if version else ""


def supports(dialect: str, version: str) -> bool:
    return base_version(dialect, version) in VERSIONS.get(dialect, ())


@dataclass(frozen=True)
class Repeat:
    """A trailer's element and the header's element it has to say again."""
    position: int           # in the trailer: IEA02 is 2
    label: str              # "IEA02"
    header_tag: str         # "ISA"
    header_position: int    # 13
    header_label: str       # "ISA13"


def repeat(segment: Segment) -> Optional[Repeat]:
    """What a trailer repeats from its header, as its definition declares it.

    The one statement of "IEA02 is ISA13": the validator compares the two
    positions this names and the dictionary publishes them, so neither can
    say something the other does not (#210).
    """
    for position, element in enumerate(segment.elements, start=1):
        if element.repeats:
            return Repeat(position, segment.label(position),
                          element.repeats[:-2], int(element.repeats[-2:]),
                          element.repeats)
    return None


INTERCHANGE = "interchange"
GROUP = "group"
# "As many as there are", in the number the standards print for it.
MANY = 999999
# What an envelope calls its own version, which is not the version of the
# sets inside it: ISA12 for the X12 version asked for, and for EDIFACT the
# syntax version in UNB's S001, which the message directory does not change.
ENVELOPE_VERSIONS = {"X12": {"004010": "00401", "005010": "00501"},
                     "EDIFACT": {}}
EDIFACT_SYNTAX_VERSION = "3"
HEADER = "header"
TRAILER = "trailer"
ADVICE = "advice"


@dataclass(frozen=True)
class EnvelopeUse:
    """One segment of the envelope: what it wraps, and which end of it."""
    segment: Segment
    level: str
    role: str
    req: str = MANDATORY
    # The whole of it, in characters, when it is not split on delimiters.
    fixed_length: int = 0
    # An interchange has one header and one trailer; it may hold any number
    # of functional groups, each with its own.
    max_use: int = 1

    @property
    def tag(self) -> str:
        return self.segment.tag


# What goes round the transaction sets, in the order it is on the wire. It
# belongs to no set - TA1 already sits outside one - so it is declared once
# for each dialect and every set shares it (#210).
ENVELOPES: Dict[str, Tuple[EnvelopeUse, ...]] = {
    "X12": (
        EnvelopeUse(ISA, INTERCHANGE, HEADER, fixed_length=106),
        EnvelopeUse(GS, GROUP, HEADER, max_use=MANY),
        EnvelopeUse(GE, GROUP, TRAILER, max_use=MANY),
        EnvelopeUse(IEA, INTERCHANGE, TRAILER),
    ),
    "EDIFACT": (
        EnvelopeUse(UNA, INTERCHANGE, ADVICE, OPTIONAL, fixed_length=9),
        EnvelopeUse(UNB, INTERCHANGE, HEADER),
        EnvelopeUse(UNG, GROUP, HEADER, OPTIONAL, max_use=MANY),
        EnvelopeUse(UNE, GROUP, TRAILER, OPTIONAL, max_use=MANY),
        EnvelopeUse(UNZ, INTERCHANGE, TRAILER),
    ),
}


def lookup(dialect: str, code: str, version: str = "") -> Optional[TransactionSet]:
    """The definition of a transaction set at a version, or None if the mock
    does not know the set.

    With no version, or one the dictionary does not have, the set as declared
    is returned: whether a version is supported is a separate question, asked
    of `supports`, so that a document in an unknown version can still be
    checked and its findings reported.
    """
    declared = SETS.get((dialect, code))
    if declared is None or not version:
        return declared
    wanted = base_version(dialect, version)
    overrides = REVISIONS.get((dialect, wanted))
    if not overrides or wanted == declared.version:
        return declared
    key = (dialect, code, wanted)
    if key not in _REVISED:
        _REVISED[key] = dataclasses.replace(
            declared, version=wanted,
            children=_revise(declared.children, overrides))
    return _REVISED[key]


def _revise(children, overrides: Dict[str, Segment]):
    out = []
    for child in children:
        if isinstance(child, Loop):
            out.append(dataclasses.replace(
                child, children=_revise(child.children, overrides)))
        elif child.tag in overrides:
            out.append(dataclasses.replace(child, segment=overrides[child.tag]))
        else:
            out.append(child)
    return tuple(out)


def kind_of(dialect: str, code: str) -> str:
    """Which business document a set code stands for, in either dialect."""
    return KIND_OF.get((dialect, code), "")


def set_code(dialect: str, kind: str) -> str:
    """The set code a dialect uses for a business document - 850, or ORDERS."""
    return SET_FOR_KIND[dialect][kind]
