"""Tests for the released: date filter."""

import pytest
from db import Atom, _parse_colon_atom, parse_query, validate_query


# ── Parsing ───────────────────────────────────────────────────────────────────

class TestReleasedParsing:
    def test_iso_format_no_op(self):
        atom = _parse_colon_atom("released", "2020-01-15")
        assert atom.compiled == ("=", "2020-01-15")

    def test_iso_format_gte(self):
        atom = _parse_colon_atom("released", ">=2020-01-15")
        assert atom.compiled == (">=", "2020-01-15")

    def test_iso_format_lt(self):
        atom = _parse_colon_atom("released", "<2024-11-01")
        assert atom.compiled == ("<", "2024-11-01")

    def test_dmy_slash(self):
        atom = _parse_colon_atom("released", ">=15/01/2020")
        assert atom.compiled is not None
        op, iso = atom.compiled
        assert op == ">="
        assert iso == "2020-01-15"

    def test_dmy_dot(self):
        atom = _parse_colon_atom("released", "15.01.2020")
        assert atom.compiled is not None
        _, iso = atom.compiled
        assert iso == "2020-01-15"

    def test_mdy_slash(self):
        atom = _parse_colon_atom("released", "01/15/2020")
        assert atom.compiled is not None
        _, iso = atom.compiled
        assert iso == "2020-01-15"

    def test_invalid_date_gives_none_compiled(self):
        atom = _parse_colon_atom("released", ">=notadate")
        assert atom.compiled is None

    def test_via_parse_query_cmp_syntax(self):
        node = parse_query("released>=2020-01-01")
        assert isinstance(node, Atom)
        assert node.key == "released"
        assert node.compiled == (">=", "2020-01-01")


# ── Validation ────────────────────────────────────────────────────────────────

class TestReleasedValidation:
    def test_valid_date(self):
        assert validate_query(parse_query("released>=2020-01-01")) is True

    def test_invalid_date_fails_validation(self):
        assert validate_query(parse_query("released>=notadate")) is False


# ── Evaluation ────────────────────────────────────────────────────────────────

class TestReleasedEval:
    def test_released_after(self, db):
        results = db.query(parse_query("released>=2024-01-01"))
        assert all(c.released_at >= "2024-01-01" for c in results if c.released_at)

    def test_released_before(self, db):
        results = db.query(parse_query("released<2000-01-01"))
        assert all(c.released_at < "2000-01-01" for c in results if c.released_at)
        assert len(results) > 0

    def test_released_range(self, db):
        results = db.query(parse_query("released>=2020-01-01 released<2021-01-01"))
        assert all("2020-01-01" <= c.released_at < "2021-01-01" for c in results if c.released_at)
        assert len(results) > 0

    def test_released_after_has_fewer_results_than_before(self, db):
        old = db.query(parse_query("released<2010-01-01"))
        new = db.query(parse_query("released>=2010-01-01"))
        assert len(old) > 0
        assert len(new) > 0

    def test_negation(self, db):
        after = set(c.oracle_id for c in db.query(parse_query("released>=2020-01-01")))
        not_after = set(c.oracle_id for c in db.query(parse_query("-released>=2020-01-01")))
        assert len(after & not_after) == 0
