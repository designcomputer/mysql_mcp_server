import re

import pytest
from unittest.mock import patch, MagicMock
from mysql_mcp_server.server import app, list_tools, list_prompts, get_prompt, list_resources, read_resource, call_tool, validate_identifier, parse_table_arg, get_db_config
from pydantic import AnyUrl
from mysql_mcp_server import server


def test_server_initialization():
    """Test that the server initializes correctly."""
    assert app.name == "mysql_mcp_server"


@pytest.mark.asyncio
async def test_list_tools(monkeypatch):
    """Test that list_tools returns expected tools."""
    monkeypatch.setattr(server, "TOOL_NAME_PREFIX", "")
    tools = await list_tools()
    assert len(tools) == 3
    assert any(t.name == "execute_sql" for t in tools)
    assert any(t.name == "get_schema_info" for t in tools)
    assert any(t.name == "get_table_sample" for t in tools)


@pytest.mark.asyncio
async def test_list_tools_applies_global_prefix(monkeypatch):
    """A configured prefix namespaces all protocol-facing tool names."""
    monkeypatch.setattr(server, "TOOL_NAME_PREFIX", "prod_")

    tools = await list_tools()

    assert {tool.name for tool in tools} == {
        "prod_execute_sql",
        "prod_get_schema_info",
        "prod_get_table_sample",
    }


@pytest.mark.asyncio
async def test_call_tool_resolves_prefixed_name(monkeypatch):
    """Prefixed names dispatch while legacy names are rejected when enabled."""
    monkeypatch.setattr(server, "TOOL_NAME_PREFIX", "prod_")

    response = await call_tool("prod_execute_sql", {})
    assert "Query is required" in response[0].text

    legacy_response = await call_tool("execute_sql", {})
    assert "Unknown tool" in legacy_response[0].text


@pytest.mark.asyncio
async def test_prefixed_names_are_used_in_workflow_prompt(monkeypatch):
    """Workflow prompts refer to the names exposed by the configured instance."""
    monkeypatch.setattr(server, "TOOL_NAME_PREFIX", "prod_")

    result = await get_prompt("explore_database", None)
    text = result.messages[0].content.text

    assert "prod_get_schema_info" in text
    assert "prod_get_table_sample" in text
    assert "Call get_schema_info" not in text


@pytest.mark.asyncio
async def test_handlers_do_not_reread_prefix_from_environment(monkeypatch):
    """The prefix is read once at startup, not on every request."""
    monkeypatch.setattr(server, "TOOL_NAME_PREFIX", "prod_")
    monkeypatch.setenv("TOOL_NAME_PREFIX", "not valid!")

    tools = await list_tools()

    assert "prod_execute_sql" in {tool.name for tool in tools}


@pytest.mark.parametrize("value", ["", "prod_", "a-B_9", "p" * 48])
def test_load_tool_name_prefix_accepts_valid_values(monkeypatch, value):
    monkeypatch.setenv("TOOL_NAME_PREFIX", value)
    assert server.load_tool_name_prefix() == value


def test_load_tool_name_prefix_defaults_to_empty(monkeypatch):
    monkeypatch.delenv("TOOL_NAME_PREFIX", raising=False)
    assert server.load_tool_name_prefix() == ""


@pytest.mark.parametrize("value", ["prod prefix", "prod.", "p" * 49])
def test_load_tool_name_prefix_rejects_invalid_values(monkeypatch, value):
    """Prefixes must keep every tool name within ^[a-zA-Z0-9_-]{1,64}$."""
    monkeypatch.setenv("TOOL_NAME_PREFIX", value)
    with pytest.raises(ValueError, match="TOOL_NAME_PREFIX"):
        server.load_tool_name_prefix()


@pytest.mark.asyncio
async def test_max_prefix_keeps_all_tool_names_client_compatible(monkeypatch):
    monkeypatch.setattr(server, "TOOL_NAME_PREFIX", "p" * 48)
    tools = await list_tools()
    for tool in tools:
        assert re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", tool.name), tool.name


@pytest.mark.asyncio
async def test_main_fails_fast_on_invalid_prefix(monkeypatch):
    """A bad prefix stops startup before any transport is started."""
    monkeypatch.setattr(server, "TOOL_NAME_PREFIX", "")
    monkeypatch.setenv("TOOL_NAME_PREFIX", "bad prefix")
    started = MagicMock()
    monkeypatch.setattr(server, "_run_stdio_server", started)
    monkeypatch.setattr(server, "_run_sse_server", started)

    with pytest.raises(ValueError, match="TOOL_NAME_PREFIX"):
        await server.main()
    started.assert_not_called()


@pytest.mark.asyncio
async def test_main_applies_prefix_from_environment(monkeypatch):
    monkeypatch.setattr(server, "TOOL_NAME_PREFIX", "")
    monkeypatch.setenv("TOOL_NAME_PREFIX", "staging_")
    monkeypatch.setenv("MCP_TRANSPORT", "stdio")

    async def fake_run():
        return None

    monkeypatch.setattr(server, "_run_stdio_server", fake_run)
    await server.main()
    assert server.TOOL_NAME_PREFIX == "staging_"


@pytest.mark.asyncio
async def test_call_tool_invalid_name():
    """Test calling a tool with an invalid name."""
    response = await call_tool("invalid_tool", {})
    assert len(response) == 1
    assert "Error calling tool" in response[0].text
    assert "Unknown tool" in response[0].text


@pytest.mark.asyncio
async def test_call_tool_missing_query():
    """Test calling execute_sql without a query."""
    response = await call_tool("execute_sql", {})
    assert len(response) == 1
    assert "Error calling tool" in response[0].text
    assert "Query is required" in response[0].text


def test_validate_identifier_valid():
    """Test validate_identifier with valid names."""
    assert validate_identifier("users") == "users"
    assert validate_identifier("user_table") == "user_table"
    assert validate_identifier("Table123") == "Table123"
    assert validate_identifier("my$table") == "my$table"


def test_validate_identifier_invalid():
    """Test validate_identifier rejects dangerous input."""
    with pytest.raises(ValueError, match="Invalid identifier"):
        validate_identifier("users; DROP TABLE users")
    with pytest.raises(ValueError, match="Invalid identifier"):
        validate_identifier("user table")
    with pytest.raises(ValueError, match="Invalid identifier"):
        validate_identifier("users'--")
    with pytest.raises(ValueError, match="Invalid identifier"):
        validate_identifier("users`inject")


def test_get_db_config_optional_database(monkeypatch):
    """Test that MYSQL_DATABASE is optional."""
    monkeypatch.setenv("MYSQL_USER", "testuser")
    monkeypatch.setenv("MYSQL_PASSWORD", "testpass")
    monkeypatch.delenv("MYSQL_DATABASE", raising=False)

    config = get_db_config()
    assert "database" not in config
    assert config["user"] == "testuser"


def test_get_db_config_with_database(monkeypatch):
    """Test that MYSQL_DATABASE is included when set."""
    monkeypatch.setenv("MYSQL_USER", "testuser")
    monkeypatch.setenv("MYSQL_PASSWORD", "testpass")
    monkeypatch.setenv("MYSQL_DATABASE", "mydb")

    config = get_db_config()
    assert config["database"] == "mydb"


def test_get_db_config_missing_user(monkeypatch):
    """Test that missing MYSQL_USER raises ValueError."""
    monkeypatch.delenv("MYSQL_USER", raising=False)
    monkeypatch.setenv("MYSQL_PASSWORD", "testpass")

    with pytest.raises(ValueError, match="Missing required database configuration"):
        get_db_config()


def test_get_db_config_missing_password(monkeypatch):
    """Test that missing MYSQL_PASSWORD raises ValueError."""
    monkeypatch.setenv("MYSQL_USER", "testuser")
    monkeypatch.delenv("MYSQL_PASSWORD", raising=False)

    with pytest.raises(ValueError, match="Missing required database configuration"):
        get_db_config()


@pytest.mark.asyncio
async def test_list_prompts():
    prompts = await list_prompts()
    assert len(prompts) == 2
    names = {p.name for p in prompts}
    assert "explore_database" in names
    assert "analyze_table" in names


@pytest.mark.asyncio
async def test_get_prompt_explore_database():
    result = await get_prompt("explore_database", None)
    assert len(result.messages) == 1
    assert "list_resources" in result.messages[0].content.text
    assert "get_schema_info" in result.messages[0].content.text
    assert "get_table_sample" in result.messages[0].content.text


@pytest.mark.asyncio
async def test_get_prompt_analyze_table():
    result = await get_prompt("analyze_table", {"table_name": "orders"})
    text = result.messages[0].content.text
    assert "orders" in text
    assert "get_schema_info" in text
    assert "get_table_sample" in text


@pytest.mark.asyncio
async def test_get_prompt_unknown():
    response = await call_tool.__wrapped__("unknown_prompt", {}) if hasattr(call_tool, "__wrapped__") else None
    with pytest.raises(ValueError, match="Unknown prompt"):
        await get_prompt("no_such_prompt", {})


def test_validate_identifier_rejects_trailing_newline():
    """A trailing newline must not slip past the end-of-string anchor."""
    with pytest.raises(ValueError, match="Invalid identifier"):
        validate_identifier("users\n")


def test_validate_identifier_does_not_echo_input():
    """The rejected value is not reflected in the error message (Issue #102)."""
    with pytest.raises(ValueError) as exc_info:
        validate_identifier("<img src=x onerror=alert(1)>")
    assert "<img" not in str(exc_info.value)


@pytest.mark.asyncio
async def test_call_tool_does_not_echo_rejected_table_name():
    """Tool errors for a rejected table_name don't carry the raw value (Issue #102)."""
    for tool in ("get_schema_info", "get_table_sample"):
        response = await call_tool(tool, {"table_name": "<b>{{7*7}}</b>"})
        assert "Invalid identifier" in response[0].text
        assert "<b>" not in response[0].text
        assert "{{7*7}}" not in response[0].text


def test_parse_table_arg_bare():
    """Bare table name returns (None, name)."""
    assert parse_table_arg("users") == (None, "users")


def test_parse_table_arg_qualified():
    """database.table format returns (db, table)."""
    assert parse_table_arg("mydb.users") == ("mydb", "users")


def test_parse_table_arg_invalid():
    """Invalid characters in either part raise ValueError."""
    with pytest.raises(ValueError, match="Invalid identifier"):
        parse_table_arg("bad db.users")
    with pytest.raises(ValueError, match="Invalid identifier"):
        parse_table_arg("mydb.bad-table")


@pytest.mark.asyncio
async def test_execute_sql_multi_statement():
    """Multi-statement queries return a helpful error instead of MySQL's cryptic message."""
    response = await call_tool("execute_sql", {"query": "SELECT 1; SELECT 2"})
    assert len(response) == 1
    assert "single statements" in response[0].text
    assert "database.table" in response[0].text


@pytest.mark.asyncio
@pytest.mark.parametrize("query", [
    "INSERT INTO notes VALUES (1, 'first; second')",
    "INSERT INTO notes VALUES (1, 'it''s; fine');",
    'SELECT "a;b" AS v',
    "SELECT `a;b` FROM notes",
    "SELECT id FROM notes -- newest; first",
    "SELECT id FROM notes # newest; first",
    "SELECT id /* a; b\n c; d */ FROM notes",
])
async def test_execute_sql_semicolon_in_literal_or_comment(monkeypatch, query):
    """A semicolon inside a string, quoted identifier or comment does not end the statement."""
    executed = []

    async def fake_run_query(q):
        executed.append(q)
        return []

    monkeypatch.setattr(server, "run_query", fake_run_query)
    await call_tool("execute_sql", {"query": query})
    assert executed == [query]


@pytest.mark.asyncio
@pytest.mark.parametrize("query", [
    "SELECT 'a'; DROP TABLE notes",
    "SELECT 'a;b'; DROP TABLE notes",
    "SELECT 1 -- '\n; DROP TABLE notes -- '",
    "SELECT 1 # '\n; DROP TABLE notes # '",
    "SELECT 1 /* ' */; DROP TABLE notes -- '",
    "SELECT 1--'; DROP TABLE notes",
    "SELECT 'unterminated; DROP TABLE notes",
    # Read differently depending on NO_BACKSLASH_ESCAPES or the server version.
    "SELECT 'a\\'; DROP TABLE notes -- '",
    "SELECT 'a\\'b'; DROP TABLE notes -- '",
    "SELECT 1 /*!99999 ' */; DROP TABLE notes -- '",
    "SELECT 1 /*M!999999 ' */; DROP TABLE notes -- '",
    "SELECT /*+ ' */ 1; DROP TABLE notes -- '",
])
async def test_execute_sql_rejects_hidden_second_statement(monkeypatch, query):
    """Quotes and comments cannot be used to hide a second statement."""
    async def fail_run_query(q):
        raise AssertionError(f"query was executed: {q}")

    monkeypatch.setattr(server, "run_query", fail_run_query)
    response = await call_tool("execute_sql", {"query": query})
    assert "single statements" in response[0].text


@pytest.mark.asyncio
async def test_get_schema_info_cross_database(monkeypatch):
    """get_schema_info with database.table uses explicit TABLE_SCHEMA filter."""
    monkeypatch.setenv("MYSQL_USER", "u")
    monkeypatch.setenv("MYSQL_PASSWORD", "p")

    captured = {}

    async def fake_run_query(query):
        captured["query"] = query
        return []

    with patch("mysql_mcp_server.server.run_query", side_effect=fake_run_query):
        await call_tool("get_schema_info", {"table_name": "otherdb.mytable"})

    assert "TABLE_SCHEMA = 'otherdb'" in captured["query"]
    assert "TABLE_NAME = 'mytable'" in captured["query"]


@pytest.mark.asyncio
async def test_get_table_sample_cross_database(monkeypatch):
    """get_table_sample with database.table uses backtick-quoted db.table reference."""
    monkeypatch.setenv("MYSQL_USER", "u")
    monkeypatch.setenv("MYSQL_PASSWORD", "p")

    captured = {}

    async def fake_run_query(query):
        captured["query"] = query
        return []

    with patch("mysql_mcp_server.server.run_query", side_effect=fake_run_query):
        await call_tool("get_table_sample", {"table_name": "otherdb.mytable"})

    assert "`otherdb`.`mytable`" in captured["query"]


@pytest.mark.asyncio
@pytest.mark.skipif(
    not all([
        pytest.importorskip("mysql.connector"),
        pytest.importorskip("mysql_mcp_server")
    ]),
    reason="MySQL connection not available"
)
async def test_list_resources():
    """Test listing resources (requires database connection)."""
    try:
        resources = await list_resources()
        assert isinstance(resources, list)
    except ValueError as e:
        if "Missing required database configuration" in str(e):
            pytest.skip("Database configuration not available")
        raise

def _mock_connect(mock_connect, rows):
    cursor = MagicMock()
    cursor.fetchall.return_value = rows
    cursor.description = [("id",)]
    conn = MagicMock()
    conn.__enter__.return_value = conn
    conn.cursor.return_value.__enter__.return_value = cursor
    mock_connect.return_value = conn
    return cursor

# Names that are legal in MySQL when quoted but not as-is in a URI.
URI_NAMES = [
    ("order items", "order%20items"),
    ("100%", "100%25"),
    ("a%20b", "a%2520b"),
    ("a/b", "a%2Fb"),
    ("a?b", "a%3Fb"),
    ("a#b", "a%23b"),
    ("café", "caf%C3%A9"),
    ("it's \"x\"", "it%27s%20%22x%22"),
    ("Users_$1", "Users_$1"),
]

@pytest.mark.asyncio
@patch("mysql_mcp_server.server.connect")
@patch("mysql_mcp_server.server.get_db_config")
async def test_list_resources_encodes_names(mock_get_config, mock_connect):
    """One unusual name must not break the whole resource list."""
    _mock_connect(mock_connect, [(name,) for name, _ in URI_NAMES])

    mock_get_config.return_value = {"database": "test_db"}
    tables = await list_resources()
    assert [str(r.uri) for r in tables] == [f"mysql://{enc}/data" for _, enc in URI_NAMES]

    mock_get_config.return_value = {}
    databases = await list_resources()
    assert [str(r.uri) for r in databases] == [f"mysql://database/{enc}" for _, enc in URI_NAMES]
