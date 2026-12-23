import csv
import io
from datetime import date
from decimal import Decimal
import pytest
from unittest.mock import MagicMock, patch
from mysql_mcp_server.server import call_tool, read_resource
from mcp.types import TextContent
from pydantic import AnyUrl

@pytest.mark.asyncio
@patch("mysql_mcp_server.server.connect")
@patch("mysql_mcp_server.server.get_db_config")
async def test_call_tool_describe_formatting(mock_get_config, mock_connect):
    """Test that DESCRIBE queries are formatted correctly with NULL handling."""
    mock_get_config.return_value = {"database": "test_db"}
    
    # Mock cursor behavior
    mock_cursor = MagicMock()
    mock_cursor.description = [("Field",), ("Type",), ("Null",)]
    # Simulate DESCRIBE output: (Field, Type, Null)
    mock_cursor.fetchall.return_value = [
        ("id", "int", "NO"),
        ("name", "varchar", "YES"),
        ("extra", "text", None) # Test NULL handling
    ]
    
    mock_conn = MagicMock()
    mock_conn.__enter__.return_value = mock_conn
    mock_conn.cursor.return_value.__enter__.return_value = mock_cursor
    mock_connect.return_value = mock_conn
    
    response = await call_tool("execute_sql", {"query": "DESCRIBE users"})
    
    assert len(response) == 1
    assert isinstance(response[0], TextContent)
    
    lines = response[0].text.split("\n")
    assert lines[0] == "Field,Type,Null"
    assert lines[1] == "id,int,NO"
    assert lines[2] == "name,varchar,YES"
    assert lines[3] == "extra,text,NULL" # NULL should be converted to string "NULL"

@pytest.mark.asyncio
@patch("mysql_mcp_server.server.connect")
@patch("mysql_mcp_server.server.get_db_config")
async def test_call_tool_empty_results(mock_get_config, mock_connect):
    """Test handling of queries that return no results."""
    mock_get_config.return_value = {"database": "test_db"}
    
    mock_cursor = MagicMock()
    mock_cursor.description = [("id",)]
    mock_cursor.fetchall.return_value = []
    
    mock_conn = MagicMock()
    mock_conn.__enter__.return_value = mock_conn
    mock_conn.cursor.return_value.__enter__.return_value = mock_cursor
    mock_connect.return_value = mock_conn
    
    response = await call_tool("execute_sql", {"query": "SELECT * FROM empty_table"})
    
    assert len(response) == 1
    assert "No results returned" in response[0].text

@pytest.mark.asyncio
@patch("mysql_mcp_server.server.connect")
@patch("mysql_mcp_server.server.get_db_config")
async def test_call_tool_show_tables(mock_get_config, mock_connect):
    """Test SHOW TABLES formatting."""
    mock_get_config.return_value = {"database": "test_db"}
    
    mock_cursor = MagicMock()
    mock_cursor.fetchall.return_value = [("users",), ("orders",)]
    
    mock_conn = MagicMock()
    mock_conn.__enter__.return_value = mock_conn
    mock_conn.cursor.return_value.__enter__.return_value = mock_cursor
    mock_connect.return_value = mock_conn
    
    response = await call_tool("execute_sql", {"query": "SHOW TABLES"})
    
    assert len(response) == 1
    assert "Tables_in_test_db" in response[0].text
    assert "users" in response[0].text
    assert "orders" in response[0].text

@pytest.mark.asyncio
@patch("mysql_mcp_server.server.connect")
@patch("mysql_mcp_server.server.get_db_config")
async def test_list_resources_identifier_safe(mock_get_config, mock_connect):
    """Test that resources have identifier-safe names for strict LLMs (Issue #39)."""
    from mysql_mcp_server.server import list_resources
    
    # Mock for single-database mode
    mock_get_config.return_value = {"database": "test_db", "user": "u", "password": "p"}
    mock_cursor = MagicMock()
    mock_cursor.fetchall.return_value = [("users",), ("products",)]
    
    mock_conn = MagicMock()
    mock_conn.__enter__.return_value = mock_conn
    mock_conn.cursor.return_value.__enter__.return_value = mock_cursor
    mock_connect.return_value = mock_conn
    
    resources = await list_resources()
    
    assert len(resources) == 2
    # Should be table_name, not "Table: name"
    assert resources[0].name == "table_users"
    assert resources[1].name == "table_products"
    assert str(resources[0].uri) == "mysql://users/data"

@pytest.mark.asyncio
@patch("mysql_mcp_server.server.connect")
@patch("mysql_mcp_server.server.get_db_config")
async def test_list_resources_multi_db_safe(mock_get_config, mock_connect):
    """Test that database resources have identifier-safe names."""
    from mysql_mcp_server.server import list_resources
    
    # Mock for multi-database mode (no "database" in config)
    mock_get_config.return_value = {"user": "u", "password": "p"}
    mock_cursor = MagicMock()
    mock_cursor.fetchall.return_value = [("db1",), ("db2",), ("information_schema",)]
    
    mock_conn = MagicMock()
    mock_conn.__enter__.return_value = mock_conn
    mock_conn.cursor.return_value.__enter__.return_value = mock_cursor
    mock_connect.return_value = mock_conn
    
    resources = await list_resources()
    
    # information_schema should be filtered out
    assert len(resources) == 2
    # Should be database_name
    assert resources[0].name == "database_db1"
    assert resources[1].name == "database_db2"
    assert str(resources[0].uri) == "mysql://database/db1"

def _mock_result(mock_connect, columns, rows):
    cursor = MagicMock()
    cursor.description = [(column,) for column in columns]
    cursor.fetchall.return_value = rows
    conn = MagicMock()
    conn.__enter__.return_value = conn
    conn.cursor.return_value.__enter__.return_value = cursor
    mock_connect.return_value = conn

AWKWARD_ROW = (1, "Smith, John", "line1\nline2", 'say "hi"', None, "")

@pytest.mark.asyncio
@patch("mysql_mcp_server.server.connect")
@patch("mysql_mcp_server.server.get_db_config")
async def test_results_are_valid_csv(mock_get_config, mock_connect):
    """Commas, quotes and line breaks stay inside their own field."""
    mock_get_config.return_value = {"database": "test_db"}
    columns = ["id", "name", "note", "quote", "CONCAT(a, b)", "empty"]
    _mock_result(mock_connect, columns, [AWKWARD_ROW])

    tool = (await call_tool("execute_sql", {"query": "SELECT * FROM users"}))[0].text
    resource = await read_resource(AnyUrl("mysql://users/data"))

    for text in (tool, resource):
        assert list(csv.reader(io.StringIO(text, newline=""))) == [
            columns,
            ["1", "Smith, John", "line1\nline2", 'say "hi"', "", ""],
        ]

@pytest.mark.asyncio
@patch("mysql_mcp_server.server.connect")
@patch("mysql_mcp_server.server.get_db_config")
async def test_plain_values_are_not_quoted(mock_get_config, mock_connect):
    """Ordinary values, including a lone NULL or empty string, look as they are."""
    mock_get_config.return_value = {"database": "test_db"}
    row = (7, "two words", None, Decimal("1.50"), date(2026, 1, 2), b"ab", 0.1)
    _mock_result(mock_connect, ["a", "b", "c", "d", "e", "f", "g"], [row])
    text = (await call_tool("execute_sql", {"query": "SELECT 1"}))[0].text
    assert text == "a,b,c,d,e,f,g\n7,two words,,1.50,2026-01-02,b'ab',0.1"

    _mock_result(mock_connect, ["a"], [(None,), ("",), ("x",)])
    text = (await call_tool("execute_sql", {"query": "SELECT a FROM t"}))[0].text
    assert text == "a\n\n\nx"

@pytest.mark.asyncio
@patch("mysql_mcp_server.server.connect")
@patch("mysql_mcp_server.server.get_db_config")
async def test_single_column_results_are_not_quoted(mock_get_config, mock_connect):
    """EXPLAIN FORMAT=JSON stays readable JSON."""
    mock_get_config.return_value = {"database": "test_db"}
    plan = '{\n  "query_block": {"select_id": 1}\n}'
    _mock_result(mock_connect, ["EXPLAIN"], [(plan,)])
    text = (await call_tool("execute_sql", {"query": "EXPLAIN FORMAT=JSON SELECT 1"}))[0].text
    assert text == "EXPLAIN\n" + plan

@pytest.mark.asyncio
@patch("mysql_mcp_server.server.connect")
@patch("mysql_mcp_server.server.get_db_config")
async def test_describe_is_valid_csv(mock_get_config, mock_connect):
    """DESCRIBE column types such as decimal(10,2) contain commas."""
    mock_get_config.return_value = {"database": "test_db"}

    _mock_result(mock_connect, ["Field", "Type", "Default"], [("price", "decimal(10,2)", None)])
    text = (await call_tool("execute_sql", {"query": "DESCRIBE items"}))[0].text
    assert text == 'Field,Type,Default\nprice,"decimal(10,2)",NULL'
