"""
Regression test: normalize() form argument must be a SQL keyword, not a bind parameter.

This test catches the bug where func.normalize(col, 'NFKC') compiled to
normalize(col, $1::VARCHAR) — which PostgreSQL rejects with a syntax error
because the form argument must be an unquoted keyword (NFKC), not a placeholder.

The fix uses literal_column("NFKC") to inject the keyword directly.
"""
import re

from sqlalchemy import column, func, literal_column
from sqlalchemy.dialects import postgresql


def test_normalize_form_is_sql_keyword_not_bind_param():
    """
    Verify that normalize(col, literal_column("NFKC")) renders as:
        normalize(col, NFKC)
    and NOT as:
        normalize(col, %(normalize_1)s::VARCHAR)  # -> psycopg sends as $1 -> syntax error
    """
    pg = postgresql.dialect()
    col = column("display_name")

    # The fixed form (what the code now uses)
    fixed = func.normalize(col, literal_column("NFKC")).compile(dialect=pg)
    sql = str(fixed)

    # Assert: no bind parameter inside normalize(...)
    assert not re.search(r"normalize\([^)]*%\(", sql), \
        f"normalize() has bind param (would cause syntax error): {sql}"

    # Assert: NFKC appears as unquoted SQL keyword
    assert ", NFKC)" in sql, \
        f"NFKC not rendered as unquoted keyword: {sql}"

    # Sanity check: the old broken form would fail the above assertions
    broken = func.normalize(col, "NFKC").compile(dialect=pg)
    broken_sql = str(broken)
    assert re.search(r"normalize\([^)]*%\(", broken_sql), \
        f"Expected broken form to have bind param: {broken_sql}"


if __name__ == "__main__":
    test_normalize_form_is_sql_keyword_not_bind_param()
    print("✓ Regression test passed: normalize() form is SQL keyword, not bind param")