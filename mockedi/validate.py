"""Checking a document against the dictionary.

Everything here is derived from `schema.py`.  There is no list of rules: the
rules *are* the dictionary, and a check is a loop over it.  Add a segment to a
transaction set and it is validated; give an element a code list and codes
outside it are reported.

What comes out is a structured report, not prose, because it has to be
rendered twice - as an X12 997 and as an EDIFACT CONTRL - and those two say
the same things with different numbers.  `ack.py` does the rendering.

**Severity.**  The standards say what is wrong, not what to do about it, and
translators differ.  The mock's policy:

* *fatal* rejects the transaction set - an unknown set, a missing mandatory
  segment or element, a control number that does not match its trailer, a
  segment count that does not add up, a line number used twice.  These make the document unreliable to
  interpret at all.
* *error* accepts it and says so - an invalid code value, a length violation,
  a malformed date, a segment the set does not define.  These are real
  findings that a receiver can usually work around.

A partner configured `strict` rejects on either.  That is the second most
useful failure to be able to reproduce on demand, after no acknowledgment at
all - and both are things real trading partners do.

**Limits, stated plainly.**  Loop *membership* and repetition counts are
checked; loop *sequence* is not, so a DTM that belongs after the REF and
arrives before it passes.  Conditional requirements ("if PO104 is present then
PO103 must be") are not modelled: the dictionary records M/O, and C is treated
as O.  Both are real parts of X12 that would need a rule language to express,
and the mock would rather leave them out than pretend.
"""
from __future__ import annotations

import dataclasses
import datetime
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from . import schema
from .envelope import (EDIFACT_DATE_LAYOUTS, EDIFACT_DATE_PICTURES, Interchange,
                       Message, Seg, parse_date, parse_edifact_date)

FATAL = "fatal"
ERROR = "error"

_DIGITS = re.compile(r"^-?\d+$")
_DECIMAL = re.compile(r"^-?\d*\.?\d+$")


@dataclass
class ElementFinding:
    """One element of one segment, and what is wrong with it."""
    position: int             # 1-based position in the segment
    component: int            # 1-based component, or 0 when not composite
    ref: str                  # the standard's own number for the element
    code: str                 # X12 723 code
    value: str
    note: str
    severity: str = ERROR
    # The 0085 code, where the fault has a word of its own in EDIFACT that
    # the mapping below would not arrive at from the 723 code.
    edifact: str = ""

    @property
    def edifact_code(self) -> str:
        """The EDIFACT 0085 code for the same fault, for a CONTRL.

        0085 has its own words for most of what 723 says: too short is 40,
        too long 39, a character of the wrong type 37. An invalid code, date
        or time is 12, Invalid value.
        """
        return self.edifact or {
            "1": "13", "2": "13", "3": "16", "4": "40", "5": "39",
            "6": "37", "7": "12", "8": "12", "9": "12"}.get(self.code, "12")


@dataclass
class SegmentFinding:
    """One segment, and what is wrong with it."""
    tag: str
    position: int             # 1-based position in the message, header is 1
    loop: str = ""
    code: str = ""            # X12 720 code
    note: str = ""
    severity: str = ERROR
    elements: List[ElementFinding] = field(default_factory=list)

    @property
    def edifact_code(self) -> str:
        return {"1": "15", "2": "15", "3": "13", "4": "36", "5": "35",
                "6": "15", "7": "15", "8": "12"}.get(self.code, "12")


@dataclass
class EnvelopeFinding:
    """Something wrong with the interchange envelope rather than a message.

    `code` is the dialect's own: a TA1 note code (I18) for X12, a syntax
    error code (0085) for EDIFACT. The envelope segments differ too much
    between the two for one code to translate into the other.
    """
    code: str
    note: str
    tag: str = ""             # the envelope segment at fault: IEA, UNZ, ISA...
    position: int = 0         # its element, when one element is at fault
    severity: str = FATAL


@dataclass
class BusinessFinding:
    """What a supplier's document says that disagrees with the order (#126).

    Not a syntax finding, and never treated as one: it never enters a 997 or a
    CONTRL and never changes whether a set is accepted. A buyer who receives a
    well-formed 856 shipping 100 against a confirmed 90 acknowledges it and
    takes the dispute elsewhere; a mock that bounced it at the syntax layer
    would teach a supplier's integration something false.
    """
    rule: str                 # e.g. "confirmed-more", stable for a test to match
    kind: str                 # the document's kind: response, despatch, invoice
    code: str                 # 855, DESADV...
    control: str              # the set's own control number, ST02 or UNH 0062
    po_number: str
    line: str = ""            # the order line, or "" for the document as a whole
    expected: str = ""        # what the order (or an earlier document) says
    found: str = ""           # what this document says
    note: str = ""            # the sentence, naming both
    interchange: str = ""     # the envelope's control number


# 718 (AK5) set-level codes, as 0085 says them in a UCM, with the service
# segment at fault: 1 an unknown message type is 14, Value not supported in
# this position; 2 a missing UNT is 13, Missing; 3 a UNT that quotes another
# reference is 28, References do not match; 4 a UNT that miscounts is 29,
# Control count does not match number of instances received.
SET_ERRORS_AS_0085 = {"1": ("14", "UNH"), "2": ("13", "UNT"),
                      "3": ("28", "UNT"), "4": ("29", "UNT")}


@dataclass
class MessageReport:
    """The verdict on one transaction set."""
    code: str
    control: str
    kind: str = ""
    version: str = ""
    group_control: str = ""
    group_id: str = ""
    group_version: str = ""
    known: bool = True
    segments: List[SegmentFinding] = field(default_factory=list)
    set_errors: List[Tuple[str, str]] = field(default_factory=list)  # (718 code, note)
    accepted: bool = True
    # Refused because the group or interchange around it was, not because of
    # anything in the set itself; its own findings may be clean.
    envelope_rejected: bool = False
    # A set the mock knows, travelling the wrong way: an 855 sent to the
    # seller. Refused whole, and not filed under the document it names.
    misdirected: bool = False
    # Refused by the partner's translator for no reason in the document: the
    # `reject-ack` behaviour.
    refused: bool = False
    # Where a supplier's document disagrees with the order. Kept apart from
    # every list above, which the 997 and CONTRL writers read; nothing that
    # decides `accepted` or `clean` looks at this one.
    disagreements: List[BusinessFinding] = field(default_factory=list)

    @property
    def findings(self) -> List[SegmentFinding]:
        return self.segments

    def count(self, severity: str) -> int:
        total = 0
        for finding in self.segments:
            if finding.code and finding.severity == severity:
                total += 1
            total += sum(1 for e in finding.elements if e.severity == severity)
        return total

    @property
    def clean(self) -> bool:
        return not self.segments and not self.set_errors

    def summary(self) -> str:
        if self.clean:
            return "accepted"
        parts = []
        for finding in self.segments:
            for element in finding.elements:
                parts.append("%s%02d: %s" % (finding.tag, element.position, element.note))
            if finding.code and not finding.elements:
                parts.append("%s: %s" % (finding.tag, finding.note))
        for _, note in self.set_errors:
            parts.append(note)
        return "; ".join(parts[:10])


@dataclass
class InterchangeReport:
    """The verdict on a whole interchange."""
    dialect: str
    control: str
    sender: str = ""
    receiver: str = ""
    messages: List[MessageReport] = field(default_factory=list)
    envelope_errors: List[Tuple[str, str]] = field(default_factory=list)
    # (functional id, group control) -> [(716 code, note)], for AK905-AK909.
    group_errors: Dict[Tuple[str, str], List[Tuple[str, str]]] = field(
        default_factory=dict)
    interchange_findings: List[EnvelopeFinding] = field(default_factory=list)

    @property
    def accepted(self) -> int:
        return sum(1 for m in self.messages if m.accepted)

    @property
    def received(self) -> int:
        return len(self.messages)

    @property
    def interchange_rejected(self) -> bool:
        return any(f.severity == FATAL for f in self.interchange_findings)

    @property
    def clean(self) -> bool:
        return (not self.envelope_errors and not self.group_errors
                and not self.interchange_findings
                and all(m.clean for m in self.messages))

    @property
    def group_code(self) -> str:
        """The 997's AK901: accepted, partially accepted, rejected."""
        if self.envelope_errors or self.group_errors or self.interchange_rejected:
            return "R"
        if not self.messages:
            return "R"
        if all(m.clean for m in self.messages):
            return "A"
        if self.accepted == 0:
            return "R"
        if self.accepted < self.received:
            return "P"
        return "E"


def validate(interchange: Interchange, strict: bool = False,
             envelope_faults: Sequence[EnvelopeFinding] = (),
             role: str = "", profile=None) -> InterchangeReport:
    """Check every message in an interchange against the dictionary.

    `envelope_faults` are findings the *caller* knows and the document cannot
    show. A duplicate control number is the case this exists for: an
    interchange is only a duplicate relative to what has arrived before, which
    is a question for the database rather than for the bytes in hand. They are
    merged before the verdict is passed down to the messages, so a refusal
    reaches them however it was arrived at.

    `role` is the mock's side of the relationship when it is *receiving*
    the interchange, which decides the sets it may be sent: a seller refuses
    an 855, and a buyer would refuse an 850. Empty reads the document on its
    own - checking what the mock itself wrote, or `/_mock/validate` - where
    it has no direction to be wrong about.
    """
    report = InterchangeReport(dialect=interchange.dialect,
                               control=interchange.control,
                               sender=interchange.sender,
                               receiver=interchange.receiver)
    groups = []
    for group, message in interchange.messages():
        item = validate_message(message, interchange.dialect, strict,
                                role=role, profile=profile)
        item.group_control = group.control
        item.group_id = group.functional_id
        item.group_version = group.version
        report.messages.append(item)
        groups.append(group)
    _check_envelope(interchange, report)
    report.interchange_findings.extend(envelope_faults)
    if (not report.messages and not report.interchange_rejected
            and not _is_acknowledgment_only(interchange)):
        # An empty *group* is a group's fault, and is answered by the 997 that
        # group gets. An interchange with no group at all has been refused
        # above, in terms of its own envelope, which says it better than this.
        report.envelope_errors.append(
            ("5", "the interchange holds no transaction sets"))
    for group, item in zip(groups, report.messages):
        if (report.interchange_rejected
                or (group.functional_id, group.control) in report.group_errors):
            item.accepted = False
            item.envelope_rejected = True
    return report


def validate_message(message: Message, dialect: str,
                     strict: bool = False, role: str = "",
                     profile=None) -> MessageReport:
    # An X12 set is read against the version its group's GS08 names. EDIFACT
    # has one directory, and a UNH naming another is a finding of its own.
    definition = schema.lookup(dialect, message.code,
                               message.version if dialect == "X12" else "")
    report = MessageReport(code=message.code, control=message.control,
                           version=message.version,
                           kind=schema.kind_of(dialect, message.code))
    if definition is None:
        report.known = False
        report.accepted = False
        report.set_errors.append(
            ("1", "transaction set %s is not one this mock implements" % message.code))
        return report
    if role and report.kind not in schema.RECEIVED_BY[role]:
        # Known, but from the wrong side: a real translator rejects a set its
        # relationship with the partner does not process, in the same words
        # as a set it has never heard of - 718 code 1, 0085 14 - and a
        # supplier-side integration pointed here by mistake must not be told
        # its ASN went through.
        report.misdirected = True
        report.accepted = False
        report.set_errors.append(
            ("1", "%s %s is a document the %s sends, not one it receives"
             % (_article(message.code), message.code, role)))
        return report

    _check_trailer(message, dialect, report)
    _check_version(message, dialect, definition, report)
    _walk(message, definition, report)
    _check_line_numbers(message, definition, report)
    if report.kind == schema.REMITTANCE:
        _check_remittance(message, dialect, definition, report)
    if profile is not None:
        _check_profile(message, definition, profile, report)

    fatal = report.count(FATAL) or any(code in ("1", "3", "4")
                                       for code, _ in report.set_errors)
    report.accepted = not fatal and (report.clean or not strict)
    if report.segments and not any(code == "5" for code, _ in report.set_errors):
        report.set_errors.append(("5", "one or more segments in error"))
    return report


# ---------------------------------------------------------------------------
# The envelope - what a truncated file or a renumbering batch tool gets wrong
# ---------------------------------------------------------------------------

# The ISA elements whose value is checked, not only their width (#359): the
# date, the time, the version, whether a TA1 is asked for, and the usage.
_ISA_VALUES = (9, 10, 12, 14, 15)

# TA105 for an ISA element of the wrong width, by position. ISA16 is left out:
# it *is* the component separator, and one character by construction.
_ISA_NOTE = {1: "010", 2: "011", 3: "012", 4: "013", 5: "005", 6: "006",
             7: "007", 8: "008", 9: "014", 10: "015", 11: "016", 12: "017",
             13: "018", 14: "019", 15: "020"}


def _check_envelope(interchange: Interchange, report: InterchangeReport) -> None:
    """Trailers against headers, and counts against what actually arrived.

    Only a parsed interchange carries its header; one built in memory to be
    written has nothing to check, because the writer derives its trailers.
    """
    if interchange.header is None:
        return
    if interchange.dialect == "X12":
        _check_x12_envelope(interchange, report)
    else:
        _check_edifact_envelope(interchange, report)


def _is_acknowledgment_only(interchange: Interchange) -> bool:
    """Whether the interchange's whole content is a TA1.

    A TA1 is not a transaction set and does not sit in a functional group: it
    travels between ISA and IEA on its own.  So an interchange carrying one is
    complete while holding no group and no message, and the two checks that
    would otherwise call that empty have to know it - or the mock would refuse
    the very shape it writes.
    """
    return (not interchange.groups
            and any(item.tag == "TA1" for item in interchange.preamble))


def _from_header(header: Optional[Seg], said: "schema.Repeat",
                 otherwise: str) -> str:
    """The header's value at the position a trailer is declared to repeat.

    From the header segment itself, at the position `schema.py` names. The
    parser's own reading of it stands in when there is no such header to
    read - a group or a message built in code rather than parsed.
    """
    if header is None or header.tag != said.header_tag:
        return otherwise
    return header.get(said.header_position) or otherwise


def _same_number(left: str, right: str) -> bool:
    """Control numbers compared as numbers when both are: 000000077 is 77."""
    left, right = (left or "").strip(), (right or "").strip()
    if left.isdigit() and right.isdigit():
        return int(left) == int(right)
    return left == right


def _check_x12_envelope(interchange: Interchange, report: InterchangeReport) -> None:
    header = interchange.header
    findings = report.interchange_findings

    # Fixed widths. The parser splits on the element separator so that a
    # sloppy ISA can still be read; this is where it is held to the standard.
    # The receiver may well cope, so the mock notes it rather than refusing.
    for position, code in _ISA_NOTE.items():
        element = schema.ISA.element(position)
        value = header.get(position)
        if element is not None and len(value) != element.max_len:
            findings.append(EnvelopeFinding(
                code=code, tag="ISA", position=position, severity=ERROR,
                note="ISA%02d is %d characters, it is fixed at %d"
                     % (position, len(value), element.max_len)))
        elif element is not None and position in _ISA_VALUES:
            wrong = _isa_value(element, value)
            if wrong:
                findings.append(EnvelopeFinding(
                    code=code, tag="ISA", position=position, severity=ERROR,
                    note="ISA%02d is %r, %s" % (position, value, wrong)))

    explicit = [g for g in interchange.groups if not g.implicit]
    if not explicit and not _is_acknowledgment_only(interchange):
        # A 997 acknowledges a functional group, so an interchange holding no
        # group cannot be answered at group level at all. Answered here, by a
        # TA1, rather than with silence - or with a 997 for a group that was
        # never sent, which is what a transaction set outside any GS used to
        # get.
        #
        # A TA1 is the exception, and the reason this is not simply "no group
        # means no content": it travels in an interchange of its own with no
        # GS at all, so the mock would refuse the very shape it writes.
        findings.append(EnvelopeFinding(
            code="024", tag="ISA",
            note="a transaction set arrived outside any functional group"
                 if interchange.groups else
                 "the interchange holds no functional group"))
    for group in explicit:
        errors: List[Tuple[str, str]] = []
        if not schema.supports("X12", group.version):
            # The standard's own words for it: 716 code 2. Read against a
            # version it does not name, a group would be judged by rules its
            # sender never followed.
            errors.append(("2", "GS08 names version %s; this mock speaks %s"
                                % (group.version or "(empty)",
                                   " and ".join(schema.VERSIONS["X12"]))))
        trailer = group.trailer
        if trailer is None:
            errors.append(("3", "group %s has no GE trailer" % group.control))
        else:
            if not _same_number(trailer.get(1), str(len(group.messages))):
                errors.append(("5", "GE01 counts %s transaction sets, the group "
                                    "holds %d" % (trailer.get(1) or "(empty)",
                                                  len(group.messages))))
            said = schema.repeat(schema.GE)
            given = _from_header(group.header, said, group.control)
            if not _same_number(trailer.get(said.position), given):
                errors.append(("4", "%s says group control number %s, %s "
                                    "says %s" % (said.label,
                                                 trailer.get(said.position)
                                                 or "(empty)",
                                                 said.header_label, given)))
        if errors:
            report.group_errors[(group.functional_id, group.control)] = errors

    trailer = interchange.trailer
    if trailer is None:
        findings.append(EnvelopeFinding(
            code="023", tag="IEA",
            note="the interchange ends without an IEA: the file was cut short"))
        return
    if not _same_number(trailer.get(1), str(len(explicit))):
        findings.append(EnvelopeFinding(
            code="021", tag="IEA", position=1,
            note="IEA01 counts %s functional groups, the interchange holds %d"
                 % (trailer.get(1) or "(empty)", len(explicit))))
    said = schema.repeat(schema.IEA)
    given = header.get(said.header_position)
    if not _same_number(trailer.get(said.position), given):
        findings.append(EnvelopeFinding(
            code="001", tag="IEA", position=said.position,
            note="%s says interchange control number %s, %s says %s"
                 % (said.label, trailer.get(said.position) or "(empty)",
                    said.header_label, given)))


def _isa_value(element: "schema.Element", value: str) -> str:
    """Why an ISA value of the right width is still not one, or "".

    Read off the dictionary's declaration of the element: its codes, or its
    type. The note code is the width check's, which is the standard's code for
    an invalid value of that element (TA105, I18).

    The version, ISA12, is held to its shape and not to the dictionary's two
    codes: those are what the mock writes, and the standard's list is much
    longer. `00400` with a 004010 group is a legal envelope real senders write.
    """
    if element.ref == "I11":
        if not (value.isascii() and value.isdigit()):
            return "which is not a version number: five digits, as 00401"
    elif element.codes:
        if value not in element.codes:
            return "which is not one of %s" % ", ".join(sorted(element.codes))
    elif element.type == "DT":
        if not _calendar_day(value):
            return "which is not a date as YYMMDD"
    elif element.type == "TM":
        if not (value.isascii() and value.isdigit()
                and int(value[:2]) < 24 and int(value[2:]) < 60):
            return "which is not a time as HHMM"
    return ""


def _calendar_day(value: str) -> bool:
    if not (value.isascii() and value.isdigit()):
        return False
    try:
        datetime.datetime.strptime(value, "%y%m%d")
    except ValueError:
        return False
    return True


def _check_edifact_envelope(interchange: Interchange,
                            report: InterchangeReport) -> None:
    findings = report.interchange_findings
    explicit = [g for g in interchange.groups if not g.implicit]
    for group in explicit:
        trailer = group.trailer
        if trailer is None:
            findings.append(EnvelopeFinding(
                code="13", tag="UNE",
                note="group %s has no UNE trailer" % group.control))
            continue
        if not _same_number(trailer.get(1), str(len(group.messages))):
            findings.append(EnvelopeFinding(
                code="29", tag="UNE", position=1,
                note="UNE counts %s messages, the group holds %d"
                     % (trailer.get(1) or "(empty)", len(group.messages))))
        said = schema.repeat(schema.UNE)
        given = _from_header(group.header, said, group.control)
        if not _same_number(trailer.get(said.position), given):
            findings.append(EnvelopeFinding(
                code="28", tag="UNE", position=said.position,
                note="UNE says group reference %s, UNG says %s"
                     % (trailer.get(said.position) or "(empty)", given)))

    trailer = interchange.trailer
    if trailer is None:
        findings.append(EnvelopeFinding(
            code="13", tag="UNZ",
            note="the interchange ends without a UNZ: the file was cut short"))
        return
    # UNZ 0036 counts groups when there are any, and messages when there
    # are not.
    counted, what = ((len(explicit), "groups") if explicit
                     else (interchange.message_count, "messages"))
    if not _same_number(trailer.get(1), str(counted)):
        findings.append(EnvelopeFinding(
            code="29", tag="UNZ", position=1,
            note="UNZ counts %s %s, the interchange holds %d"
                 % (trailer.get(1) or "(empty)", what, counted)))
    said = schema.repeat(schema.UNZ)
    given = _from_header(interchange.header, said, interchange.control)
    if (trailer.get(said.position) or "").strip() != (given or "").strip():
        findings.append(EnvelopeFinding(
            code="28", tag="UNZ", position=said.position,
            note="UNZ says interchange reference %s, UNB says %s"
                 % (trailer.get(said.position) or "(empty)", given)))


# ---------------------------------------------------------------------------
# Trailer arithmetic - the checks that catch a generator, not a sender
# ---------------------------------------------------------------------------

def _check_trailer(message: Message, dialect: str, report: MessageReport) -> None:
    trailer_tag = "SE" if dialect == "X12" else "UNT"
    trailer = message.find(trailer_tag)
    if trailer is None:
        report.set_errors.append(("2", "the %s trailer is missing" % trailer_tag))
        return
    said = schema.repeat(schema.SE if dialect == "X12" else schema.UNT)
    head = message.segments[0] if message.segments else None
    given = _from_header(head, said, message.control)
    declared_control = trailer.get(said.position)
    if declared_control != given:
        report.set_errors.append((
            "3", "%s says control number %s, the header says %s"
            % (said.label, declared_control or "(empty)", given)))
    declared = trailer.get(1)
    actual = len(message.segments)
    if declared and declared.isdigit() and int(declared) != actual:
        report.set_errors.append((
            "4", "%s01 counts %s segments, the message holds %d"
            % (trailer_tag, declared, actual)))


def _check_version(message: Message, dialect: str,
                   definition: schema.TransactionSet, report: MessageReport) -> None:
    """Compare UNH S009 0052/0054 with the directory the set is declared in.

    The dictionary is one directory - D.96A for business messages, syntax 3
    for CONTRL - so a message that names another is being read against
    definitions it does not claim. That is an error, not fatal: most
    directories agree on most segments, and a real translator configured for
    one release will often read another. X12 is left out until the dictionary
    is version-aware, since every 005010 set is read against 004010 today.
    """
    if dialect != "EDIFACT" or not definition.version or not message.version:
        return
    declared = definition.version.split(":")
    actual = message.version.split(":")
    header = message.segments[0] if message.segments else None
    findings = []
    for index in (1, 2):
        want = declared[index - 1] if index - 1 < len(declared) else ""
        got = actual[index - 1] if index - 1 < len(actual) else ""
        if got and want and got != want:
            findings.append(ElementFinding(
                position=2, component=index + 1,
                ref="0052" if index == 1 else "0054", code="7", value=got,
                note="UNH02 names %s:%s, the dictionary defines %s:%s"
                     % (message.code, message.version, message.code,
                        definition.version)))
    if findings and header is not None:
        report.segments.append(SegmentFinding(
            tag=header.tag, position=header.position, code="8",
            note="%s names a directory this mock does not define" % header.tag,
            elements=findings))


def _check_line_numbers(message: Message, definition: schema.TransactionSet,
                        report: MessageReport) -> None:
    """A line number used twice in one set is fatal.

    The standards leave PO101 and LIN's 1082 free to repeat; almost every
    implementation guide forbids it, because a line is what an 855, an 856
    and an 810 each refer back to by that number. An empty number is read as
    the line's position, as the reader does, so an empty one can collide too.
    """
    if not definition.line_number:
        return
    tag, position = definition.line_number
    segment = definition.segment_for(tag)
    element = segment.element(position) if segment is not None else None
    seen: Dict[str, int] = {}
    lines = [item for item in message.segments if item.tag == tag]
    for index, item in enumerate(lines, start=1):
        number = item.get(position).strip() or str(index)
        if number not in seen:
            seen[number] = item.position
            continue
        report.segments.append(SegmentFinding(
            tag=tag, position=item.position, loop=tag, code="8", severity=FATAL,
            note="%s has data element errors" % tag,
            elements=[ElementFinding(
                position=position, component=0,
                ref=element.ref if element is not None else "", code="7",
                value=number, severity=FATAL,
                note="line number %s is already used by the %s at segment %d; "
                     "the standard allows a repeat, but nearly every "
                     "implementation guide does not, and the mock stores "
                     "lines by number" % (number, tag, seen[number]))]))


def _check_remittance(message: Message, dialect: str,
                      definition: schema.TransactionSet,
                      report: MessageReport) -> None:
    """Refuse an 820 that is not a remittance advice at all.

    An 820 whose BPR01 instructs a bank to pay is a payment order: a bank's
    document, which the mock - the payee - is the wrong party to receive. That
    is refused by name, as a misdirected set is, rather than half-read.

    Whether the advice's total is the sum of its parts is deliberately *not*
    checked here. A remittance that disagrees with itself can still be read,
    and a readable document is acknowledged; the disagreement is a business
    finding, reported beside the 997 rather than in it (#116), and waits for
    the class that carries those.
    """
    if dialect != "X12":
        return
    bpr = message.find("BPR")
    if bpr is None:
        return                      # missing, and already reported as such
    handling = bpr.get(1)
    if handling and handling not in schema.REMITTANCE_HANDLING:
        _refuse(report, definition, bpr, "BPR", 1,
                "BPR01 %s (%s) makes this 820 a payment order, which "
                "instructs a bank to pay; the mock is the payee and takes "
                "a remittance advice, BPR01 %s. Send a payment order to "
                "the bank - mock-bank takes it as pain.001"
                % (handling, schema.HANDLING_CODES.get(handling, "unknown"),
                   " or ".join(schema.REMITTANCE_HANDLING)))


def _refuse(report: MessageReport, definition: schema.TransactionSet, item,
            tag: str, position: int, note: str) -> None:
    segment = definition.segment_for(tag)
    element = segment.element(position) if segment is not None else None
    report.segments.append(SegmentFinding(
        tag=tag, position=item.position, loop="", code="8", severity=FATAL,
        note="%s has data element errors" % tag,
        elements=[ElementFinding(
            position=position, component=0,
            ref=element.ref if element is not None else "", code="7",
            value=item.get(position), severity=FATAL, note=note)]))


def _check_profile(message: Message, definition: schema.TransactionSet,
                   profile, report: MessageReport) -> None:
    """Walk again against the partner's guide, and keep what only it finds.

    The guide is the dictionary narrowed, so anything the plain walk found
    the narrowed one finds too; what is left over is the guide's. Those are
    fatal, as they are to the partner, and say whose rule they are. Codes are
    the standard's - a segment the guide forbids is unexpected (2), a code it
    does not allow an invalid code (7) - and the note carries the rest.
    """
    narrowed = profile.narrow(definition)
    if narrowed is None:
        return
    guide = MessageReport(code=report.code, control=report.control)
    _walk(message, narrowed, guide)

    seen_segments = {(f.tag, f.position, f.code) for f in report.segments
                     if not f.elements}
    seen_elements = {(f.tag, f.position, e.position, e.component, e.code)
                     for f in report.segments for e in f.elements}
    by_position = {(f.tag, f.position): f for f in report.segments}
    declared = set(definition.known_tags())
    for finding in guide.segments:
        if not finding.elements:
            if (finding.tag, finding.position, finding.code) in seen_segments:
                continue
            if finding.code == "1" and finding.tag in declared:
                code, note = "2", "%s is not used" % finding.tag
            else:
                code, note = finding.code, finding.note
            report.segments.append(SegmentFinding(
                tag=finding.tag, position=finding.position, loop=finding.loop,
                code=code, severity=FATAL,
                note="%s: %s" % (profile.label, note)))
            continue
        fresh = [dataclasses.replace(e, severity=FATAL,
                                     note="%s: %s" % (profile.label, e.note))
                 for e in finding.elements
                 if (finding.tag, finding.position, e.position, e.component,
                     e.code) not in seen_elements]
        if not fresh:
            continue
        existing = by_position.get((finding.tag, finding.position))
        if existing is not None and existing.elements:
            existing.elements.extend(fresh)
            existing.severity = FATAL
        else:
            report.segments.append(SegmentFinding(
                tag=finding.tag, position=finding.position, loop=finding.loop,
                code="8", severity=FATAL, elements=fresh,
                note="%s has data element errors" % finding.tag))


# ---------------------------------------------------------------------------
# Walking the message against the definition
# ---------------------------------------------------------------------------

class _Context:
    """One open loop - or the top level - while walking a message."""

    def __init__(self, loop: Optional[schema.Loop], definition):
        self.loop = loop
        self.children = definition.children if loop is None else loop.children
        self.uses = {child.tag: child for child in self.children
                     if isinstance(child, schema.Use)}
        self.loops = {child.trigger: child for child in self.children
                      if isinstance(child, schema.Loop)}
        self.seen: Dict[str, int] = {}
        # How many times each loop *inside* this context has started. Counting
        # per context rather than per transaction set matters: the 850 has an
        # N1 loop at the top level and another inside every PO1 loop, and they
        # are different loops that happen to share a name.
        self.repeats: Dict[str, int] = {}

    @property
    def id(self) -> str:
        return self.loop.id if self.loop else ""


def _walk(message: Message, definition: schema.TransactionSet,
          report: MessageReport) -> None:
    """Walk the segments, opening and closing loops as their triggers arrive.

    The subtlety is that a loop's trigger segment is also a *use* inside that
    loop - N1 both starts the N1 loop and is its first segment - so meeting
    the trigger again means the previous repetition ended, not that the
    segment was used twice.  Resolving outward and checking for that case
    first is what keeps a second N1 from being reported as an over-use.
    """
    stack: List[_Context] = [_Context(None, definition)]
    known_tags = set(definition.known_tags())

    for item in message.segments:
        target = _resolve(stack, item.tag, report, message, definition)
        if target is None:
            report.segments.append(SegmentFinding(
                tag=item.tag, position=item.position, loop=stack[-1].id,
                code="1" if item.tag not in known_tags else "2",
                note=("%s is not a segment this transaction set defines" % item.tag
                      if item.tag not in known_tags
                      else "%s is defined by %s but not at this point"
                           % (item.tag, definition.code)),
                severity=ERROR))
            continue

        context, loop = target
        if loop is not None:
            context.repeats[loop.id] = context.repeats.get(loop.id, 0) + 1
            if context.repeats[loop.id] > loop.repeat:
                report.segments.append(SegmentFinding(
                    tag=item.tag, position=item.position, loop=loop.id, code="4",
                    note="the %s loop repeats more than %d times"
                         % (loop.id, loop.repeat), severity=ERROR))
            stack.append(_Context(loop, definition))
            context = stack[-1]

        use = context.uses.get(item.tag)
        if use is None:
            continue
        context.seen[item.tag] = context.seen.get(item.tag, 0) + 1
        if context.seen[item.tag] > use.max_use:
            report.segments.append(SegmentFinding(
                tag=item.tag, position=item.position, loop=context.id, code="5",
                note="%s may be used %d time(s) here, this is use %d"
                     % (item.tag, use.max_use, context.seen[item.tag]),
                severity=ERROR))
        _check_elements(item, use.segment, context.id, report)

    while stack:
        _finish(stack.pop(), report, message)


def _resolve(stack: List[_Context], tag: str, report: MessageReport,
             message: Message, definition: schema.TransactionSet):
    """Find where this tag belongs, closing every loop it has moved past.

    Returns `(context, loop)`: the context the segment belongs to, and the
    loop it starts, if it starts one.  Contexts the segment has left are
    finished on the way out, which is when a loop's missing mandatory segments
    are reported.
    """
    for depth in range(len(stack) - 1, -1, -1):
        context = stack[depth]

        # A loop's own trigger, met again: the repetition ended and the next
        # one begins, in the *parent* context.
        if context.loop is not None and context.loop.trigger == tag and depth > 0:
            for index in range(len(stack) - 1, depth - 1, -1):
                _finish(stack[index], report, message)
            del stack[depth:]
            return stack[depth - 1], context.loop

        if tag in context.loops:
            for index in range(len(stack) - 1, depth, -1):
                _finish(stack[index], report, message)
            del stack[depth + 1:]
            return context, context.loops[tag]

        if tag in context.uses:
            for index in range(len(stack) - 1, depth, -1):
                _finish(stack[index], report, message)
            del stack[depth + 1:]
            return context, None
    return None


def _finish(context: _Context, report: MessageReport, message: Message) -> None:
    """Report the mandatory segments and loops a closing context never received.

    AK302 wants a position, and a segment that never arrived has none.  The
    trailer's position is the honest answer: by the end of the transaction
    set, it had not been seen.

    A mandatory *loop* counts too, and used not to: the declaration was
    carried in the dictionary and read by nobody, so an 850 with no PO1 loop -
    an order for nothing - passed, and an 856 with no HL hierarchy passed with
    it.
    """
    for child in context.children:
        if isinstance(child, schema.Loop) and child.req == schema.MANDATORY:
            if not context.repeats.get(child.id):
                report.segments.append(SegmentFinding(
                    tag=child.trigger, position=len(message.segments),
                    loop=child.id, code="3",
                    note="the %s loop is mandatory and is missing" % child.id,
                    severity=FATAL))
            continue
        if isinstance(child, schema.Use) and child.req == schema.MANDATORY:
            if not context.seen.get(child.tag):
                report.segments.append(SegmentFinding(
                    tag=child.tag, position=len(message.segments), loop=context.id,
                    code="3",
                    note="%s is mandatory %s and is missing"
                         % (child.tag,
                            "in the %s loop" % context.id if context.id
                            else "in this transaction set"),
                    severity=FATAL))


# ---------------------------------------------------------------------------
# Elements
# ---------------------------------------------------------------------------

def _check_elements(item: Seg, definition: schema.Segment, loop: str,
                    report: MessageReport) -> None:
    findings: List[ElementFinding] = []
    for position in range(1, max(len(definition.elements), item.width) + 1):
        element = definition.element(position)
        raw = item.raw(position)
        if element is None:
            present = any(raw) if isinstance(raw, list) else bool(raw)
            if present and position > definition.width:
                findings.append(ElementFinding(
                    position=position, component=0, ref="", code="3", value=str(raw),
                    note="%s has no element at position %d" % (definition.tag, position),
                    severity=ERROR))
            # Inside the standard's width but past what this dictionary
            # declares: the mock does not check it and does not pretend it is
            # wrong. Saying a correct SAC15 is an error sends someone looking
            # for a bug in a document that has none.
            continue
        if element.composite:
            components = raw if isinstance(raw, list) else ([raw] if raw else [])
            # A mandatory component is only mandatory when the composite it
            # belongs to is present. NAD's C058 is optional; 3124 inside it is
            # mandatory; an absent C058 breaks nothing. Reading that the other
            # way makes almost every real EDIFACT document invalid.
            if not any(components):
                if element.req == schema.MANDATORY:
                    findings.append(ElementFinding(
                        position=position, component=0, ref=element.ref, code="1",
                        value="", severity=FATAL,
                        note="%s (%s) is mandatory and empty"
                             % (definition.label(position), element.name)))
                continue
            for index, sub in enumerate(element.components, start=1):
                value = components[index - 1] if index <= len(components) else ""
                findings.extend(_check_value(value, sub, position, index, definition))
            if element.ref == "C507":
                findings.extend(_check_edifact_date(components, position,
                                                    definition))
            # A component past the definition is reported only by a composite
            # that says how wide the standard makes it, the way a segment
            # does. Without that the list is not known to be complete - most
            # composites here are deliberately short, and the same composite
            # is declared at two different widths in two places in this file -
            # so reporting against it would be the false positive #54 removed
            # for segments. A composite that declares its width is claiming to
            # be complete, and there code 3 is the truth (#186).
            if element.full_width:
                for index in range(element.component_width + 1,
                                   len(components) + 1):
                    value = components[index - 1]
                    # A trailing separator is how a sender writes "nothing
                    # here", not a claim about the component past the end.
                    if not value:
                        continue
                    findings.append(ElementFinding(
                        position=position, component=index, ref=element.ref,
                        code="3", value=value, severity=ERROR,
                        note="%s (%s) has no component at position %d"
                             % (definition.label(position), element.ref,
                                index)))
        else:
            value = raw[0] if isinstance(raw, list) and raw else (
                "" if isinstance(raw, list) else raw)
            sent = [part for part in raw if part] if isinstance(raw, list) else []
            if len(sent) > 1:
                # The parser splits on the component separator wherever it
                # finds one; it does not know which elements are composites.
                # This one is not, so the sender put a separator in a simple
                # element, and what follows reads only the first piece of it.
                # Said rather than done in silence: the mock would otherwise
                # read a document differently from how it was sent (#288).
                #
                # Only here, for a position the dictionary declares. One past
                # the declaration and inside the segment's width was passed
                # over above and is not judged - REF04 really is a composite.
                findings.append(ElementFinding(
                    position=position, component=0, ref=element.ref, code="6",
                    value=str(raw), severity=ERROR, edifact="16",
                    note="%s is a simple element and arrived with %d "
                         "components (%s); read as %r"
                         % (definition.label(position), len(sent),
                            ", ".join(repr(part) for part in sent), value)))
            findings.extend(_check_value(value, element, position, 0, definition))

    if findings:
        report.segments.append(SegmentFinding(
            tag=item.tag, position=item.position, loop=loop, code="8",
            note="%s has data element errors" % item.tag,
            severity=FATAL if any(f.severity == FATAL for f in findings) else ERROR,
            elements=findings))


def _check_value(value: str, element: schema.Element, position: int,
                 component: int, definition: schema.Segment) -> List[ElementFinding]:
    label = definition.label(position)
    if component:
        label += "/%s" % element.ref

    def finding(code: str, note: str, severity: str = ERROR) -> ElementFinding:
        return ElementFinding(position=position, component=component, ref=element.ref,
                              code=code, value=value, note=note, severity=severity)

    if not value:
        if element.req == schema.MANDATORY:
            return [finding("1", "%s (%s) is mandatory and empty"
                            % (label, element.name), FATAL)]
        return []

    out: List[ElementFinding] = []
    if len(value) < element.min_len:
        out.append(finding("4", "%s is %d characters, the minimum is %d"
                           % (label, len(value), element.min_len)))
    if len(value) > element.max_len:
        out.append(finding("5", "%s is %d characters, the maximum is %d"
                           % (label, len(value), element.max_len)))
    if element.codes and value not in element.codes:
        out.append(finding("7", "%s is not a code %s accepts (%s)"
                           % (value, label, _some(element.codes))))
    # A numeric element holding something that is not a number is fatal, not a
    # note: there is no reading of it to carry forward. Accepting it means the
    # reader falls back to zero, and a quantity of zero is indistinguishable
    # from an order for nothing - which is how `PO1*1*lots*EA` became a
    # backorder with a stock reason that was not true.
    if element.type in ("N0", "N1", "N2") and not _DIGITS.match(value):
        out.append(finding("6", "%s must be numeric, got %r" % (label, value),
                           FATAL))
    if element.type == "R" and not _DECIMAL.match(value):
        out.append(finding("6", "%s must be a number, got %r" % (label, value),
                           FATAL))
    if element.type == "DT" and parse_date(value) is None:
        out.append(finding("8", "%s is not a valid date: %r" % (label, value)))
    if element.type == "TM" and not _is_time(value):
        out.append(finding("9", "%s is not a valid time: %r" % (label, value)))
    return out


def _check_edifact_date(components: Sequence[str], position: int,
                        definition: schema.Segment) -> List[ElementFinding]:
    """A DTM whose value is not what its format qualifier says it is.

    2380 is plain text in the directory, so nothing else looks at it: a date
    that could not be read was dropped without a word, and the order went on
    with no date at all (#209). Only a format the mock reads is judged - an
    unknown qualifier is already reported against 2379's code list - and a
    DTM that states no format is left alone, as the directory allows.
    """
    value = components[1] if len(components) > 1 else ""
    form = components[2] if len(components) > 2 else ""
    if not value or form not in EDIFACT_DATE_LAYOUTS:
        return []
    if parse_edifact_date(value, form) is not None:
        return []
    return [ElementFinding(
        position=position, component=2, ref="2380", code="8", value=value,
        note="%s/2380 is not a valid date in format %s (%s): %r"
             % (definition.label(position), form, EDIFACT_DATE_PICTURES[form],
                value))]


def _is_time(value: str) -> bool:
    if not value.isdigit() or len(value) not in (4, 6, 8):
        return False
    hour, minute = int(value[0:2]), int(value[2:4])
    second = int(value[4:6]) if len(value) >= 6 else 0
    return hour <= 23 and minute <= 59 and second <= 59


def _some(codes: Dict[str, str], limit: int = 6) -> str:
    keys = sorted(codes)
    shown = ", ".join(keys[:limit])
    return shown + ", ..." if len(keys) > limit else shown


def _article(code: str) -> str:
    """"an 855", "an 810", "a 997", "a DESADV" - said the way it is read aloud."""
    return "an" if code[:1] in "8AEIO" or code[:2] in ("11", "18") else "a"
