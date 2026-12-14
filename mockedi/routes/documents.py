"""What has crossed the wire: transaction sets, whole interchanges, and receipts.

Each listing is one route and each row another, `/_mock/documents/<id>`.
"""
from __future__ import annotations

import json
from typing import Dict, List, Tuple

from .. import claims, db
from . import first, flag, limit, route, yes_or_no


@route("GET", "/_mock/documents")
@route("GET", "/_mock/documents/<id>")
def documents(h, *rest: str) -> Tuple[int, int]:
    conn = h.mock.conn
    if rest:
        row = db.one(conn, "SELECT * FROM transaction_set WHERE id = ?",
                     (rest[0],))
        if row is None:
            return h.json(404, {"error": "no document %r" % rest[0]})
        interchange = db.one(conn, "SELECT * FROM interchange WHERE id = ?",
                             (row["interchange_id"],))
        row["findings"] = json.loads(row["findings"] or "[]")
        row["payload"] = interchange["payload"] if interchange else ""
        return h.json(200, db.public(row))
    return h.json(200, [
        db.public(dict(row, findings=json.loads(row["findings"] or "[]")))
        for row in db.rows(conn, _document_query(h.query),
                           _document_params(h.query))])


@route("GET", "/_mock/interchanges")
@route("GET", "/_mock/interchanges/<id>")
def interchanges(h, *rest: str) -> Tuple[int, int]:
    conn = h.mock.conn
    if rest:
        row = db.one(conn, "SELECT * FROM interchange WHERE id = ?", (rest[0],))
        if row is None:
            return h.json(404, {"error": "no interchange %r" % rest[0]})
        if flag(h.query, "raw"):
            # The bytes as they arrived or left; a row from before
            # they were kept has only its text.
            raw = row["raw"] if row["raw"] is not None \
                else row["payload"].encode("utf-8")
            content_type = edi_type(row["dialect"])
            if row["charset"]:
                content_type += "; charset=%s" % row["charset"]
            return h.raw(200, bytes(raw), {"Content-Type": content_type})
        row = dict(row)
        row.pop("raw", None)
        return h.json(200, row)
    return h.json(200, db.rows(
        conn, "SELECT id, direction, dialect, partner, control, transport,"
              " message_id, mic, at, length(payload) AS bytes FROM interchange"
              " ORDER BY id DESC LIMIT ?", (limit(h.query),)))


@route("GET", "/_mock/mdns")
def mdns(h) -> Tuple[int, int]:
    return h.json(200, db.rows(
        h.mock.conn, "SELECT id, partner, direction, original_id, message_id,"
                     " disposition, mic, mode, url, status, at FROM mdn"
                     " ORDER BY id DESC LIMIT ?", (limit(h.query),)))


def edi_type(dialect: str) -> str:
    return "application/edi-x12" if dialect == "X12" else "application/edifact"


def _document_query(query: Dict[str, List[str]]) -> str:
    clauses = []
    if "acknowledged" in query:
        # `?acknowledged=false` is the useful one: what have we sent that
        # nobody has answered for?
        clauses.append("ack_status %s ''"
                       % ("!=" if yes_or_no(query, "acknowledged") else "="))
    if first(query, "direction"):
        clauses.append("direction = ?")
    if first(query, "partner"):
        clauses.append("partner = ?")
    if first(query, "kind"):
        clauses.append("kind = ?")
    if first(query, "code"):
        clauses.append("code = ?")
    if first(query, "reference"):
        clauses.append("(reference = ? OR %s)" % claims.ALSO_ABOUT)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    return ("SELECT * FROM transaction_set t%s ORDER BY id DESC LIMIT %d"
            % (where, limit(query)))


def _document_params(query: Dict[str, List[str]]) -> List[str]:
    # The reference is asked twice: see the clause it fills.
    return [first(query, name) for name in
            ("direction", "partner", "kind", "code", "reference", "reference")
            if first(query, name)]
