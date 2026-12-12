from agentic_text2sql.adapters.mysql import MySQLRows, parse_mysql_xml
from agentic_text2sql.contracts.catalog import CatalogSnapshot, ColumnInfo, TableInfo
from agentic_text2sql.contracts.validation import ErrorClass
from agentic_text2sql.layer4_validation.error_normalizer import normalize_error
from agentic_text2sql.layer4_validation.executor import QueryTimeoutError
from agentic_text2sql.layer4_validation.mysql_policy import MySQLSafetyPolicy
from agentic_text2sql_eval.mysql_results import result_digest, result_outcome


def test_native_sql_remains_unmodified_across_alias_scopes():
    sql = (
        "WITH summary AS (SELECT a.code FROM `REPORTS` a) "
        "SELECT s.code FROM summary s JOIN (SELECT a.code FROM reports a) b ON s.code=b.code"
    )
    decision = MySQLSafetyPolicy().evaluate(sql, catalog())
    assert decision.allowed and decision.normalized_sql == sql and not decision.limit_injected


def catalog():
    return CatalogSnapshot(
        db_id="warehouse",
        dialect="mysql",
        catalog_hash="test-catalog",
        tables=(TableInfo(name="Reports", columns=(ColumnInfo(name="code", data_type="int"),)),),
    )


def test_mysql_scope_and_read_boundary():
    policy = MySQLSafetyPolicy()
    for sql in (
        "select 1; delete from reports",
        "select 1 from elsewhere.reports",
        "with reports as (select 1) select * from elsewhere.reports",
        "select 1 from reports for update",
        "select @n:=1 from reports",
        "select sleep(1) from reports",
        "select code from reports # comment",
        "select code from reports /*! into outfile 'test' */",
        "select code from reports;\n delimiter //",
    ):
        assert not policy.evaluate(sql, catalog()).allowed, sql
    assert policy.evaluate("select 'a--b' from reports", catalog()).allowed
    assert (
        policy.evaluate("select 1 from missing", catalog()).error_class == ErrorClass.UNKNOWN_TABLE
    )


def test_no_answer_from_constant_or_unused_cte():
    policy = MySQLSafetyPolicy()
    for sql in ("SELECT 'unavailable'", "WITH unused AS (SELECT code FROM reports) SELECT 1"):
        assert policy.evaluate(sql, catalog()).error_class == ErrorClass.MISSING_EVIDENCE
    assert policy.evaluate("SELECT (SELECT COUNT(*) FROM reports)", catalog()).allowed


def test_xml_preserves_values_and_multiset_order():
    result = parse_mysql_xml(
        b'<resultset xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
        b'<row><field name="x" xsi:nil="true"/></row>'
        b'<row><field name="x">NULL</field></row>'
        b'<row><field name="x">a\r\n\x01</field></row>'
        b'<row><field name="x"></field></row>'
        b'<row><field name="x">1.00</field></row>'
        b"</resultset>"
    )
    assert result.rows == [[None], ["NULL"], ["a\r\n\x01"], [""], ["1.00"]]
    backward = MySQLRows(result.columns, list(reversed(result.rows)))
    assert result_digest(result, ordered=False) == result_digest(backward, ordered=False)
    assert result_digest(result, ordered=True) != result_digest(backward, ordered=True)
    duplicated = MySQLRows(result.columns, [*result.rows, result.rows[0]])
    assert result_digest(result, ordered=False) != result_digest(duplicated, ordered=False)
    empty = result_digest(MySQLRows([], []), ordered=False)
    assert result_outcome(empty, empty) == "empty_agreement"


def test_timeout_uses_exception_type():
    report = normalize_error(QueryTimeoutError("Query execution exceeded its deadline"))
    assert report.error_class == ErrorClass.TIMEOUT
