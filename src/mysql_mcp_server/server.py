import asyncio
import csv
import io
import logging
import os
import sys
import re
import socket
import time
import subprocess
import traceback
from contextlib import contextmanager
from typing import List, Optional, Tuple, Any
from urllib.parse import quote

import anyio
from mysql.connector import connect, Error
from mcp.server import Server
from mcp.types import (
    Resource, Tool, TextContent, ToolAnnotations, ResourceTemplate,
    Prompt, PromptArgument, PromptMessage, GetPromptResult,
)
from pydantic import AnyUrl
from dotenv import load_dotenv

# Load environment variables from .env file if it exists.
# This allows for easy local configuration of database and SSH credentials.
load_dotenv()

# Configure logging to provide visibility into server operations.
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger("mysql_mcp_server")

# System databases that are typically filtered out from resource listings.
SYSTEM_DATABASES = {'information_schema', 'mysql', 'performance_schema', 'sys'}

# Keep the default names stable while allowing multiple server instances to be
# registered by the same MCP client without tool-name collisions.  The prefix
# is read and validated once at startup (see ``main``); request handlers only
# use the module-level value.
_BASE_TOOL_NAMES = frozenset({"execute_sql", "get_schema_info", "get_table_sample"})
_TOOL_NAME_PREFIX_ENV = "TOOL_NAME_PREFIX"
# Clients such as Claude require tool names to match ^[a-zA-Z0-9_-]{1,64}$.
# The longest base name is get_table_sample (16 chars), leaving 48 for the prefix.
_TOOL_NAME_PREFIX_MAX_LENGTH = 48
TOOL_NAME_PREFIX = ""


def load_tool_name_prefix() -> str:
    """Read and validate the optional tool-name prefix from the environment."""
    prefix = os.getenv(_TOOL_NAME_PREFIX_ENV, "")
    if prefix and not re.fullmatch(
            rf"[A-Za-z0-9_-]{{1,{_TOOL_NAME_PREFIX_MAX_LENGTH}}}", prefix):
        raise ValueError(
            f"{_TOOL_NAME_PREFIX_ENV} must be at most {_TOOL_NAME_PREFIX_MAX_LENGTH} "
            "characters and contain only letters, numbers, '_' or '-'")
    return prefix


def _tool_name(base_name: str) -> str:
    """Return the protocol-facing name for an internal tool name."""
    if base_name not in _BASE_TOOL_NAMES:
        raise ValueError(f"Unknown base tool name: {base_name}")
    return f"{TOOL_NAME_PREFIX}{base_name}"


def _resolve_tool_name(exposed_name: str) -> Optional[str]:
    """Map a protocol-facing name back to its internal dispatch name."""
    if TOOL_NAME_PREFIX:
        names = {_tool_name(base_name): base_name for base_name in _BASE_TOOL_NAMES}
        return names.get(exposed_name)
    return exposed_name if exposed_name in _BASE_TOOL_NAMES else None

def validate_identifier(name: str) -> str:
    """
    Validate a MySQL identifier (table or database name) to prevent SQL injection.
    Only allows alphanumeric characters, underscores, and dollar signs.
    """
    # fullmatch, not match with '$': '$' also matches before a trailing newline.
    # The rejected value is not echoed back, so it can't inject markup into
    # the tool result (Issue #102).
    if not re.fullmatch(r'[a-zA-Z0-9_$]+', name):
        raise ValueError("Invalid identifier: only alphanumeric, underscore, and $ are allowed")
    return name

def parse_table_arg(name: str) -> Tuple[Optional[str], str]:
    """Split an optional 'database.table' argument into (db, table) parts, validating each."""
    if "." in name:
        db, tbl = name.split(".", 1)
        return validate_identifier(db), validate_identifier(tbl)
    return None, validate_identifier(name)

@contextmanager
def maybe_ssh_tunnel():
    """
    Context manager that creates an SSH tunnel if MYSQL_SSH_ENABLE is set to true.
    Yields the (host, port) to use for the database connection.
    Contributed by GeorgeLeex (PR #64).
    """
    use_ssh = os.getenv("MYSQL_SSH_ENABLE", "false").lower() == "true"
    if not use_ssh:
        # Default connection parameters if SSH is disabled.
        yield os.getenv("MYSQL_HOST", "localhost"), int(os.getenv("MYSQL_PORT", "3306"))
        return

    # Load SSH configuration from environment variables.
    ssh_host = os.getenv("MYSQL_SSH_HOST")
    ssh_port = int(os.getenv("MYSQL_SSH_PORT", "22"))
    ssh_user = os.getenv("MYSQL_SSH_USER")
    ssh_key = os.getenv("MYSQL_SSH_KEY_PATH")
    remote_host = os.getenv("MYSQL_SSH_REMOTE_HOST", "localhost")
    remote_port = int(os.getenv("MYSQL_SSH_REMOTE_PORT", "3306"))
    local_port = int(os.getenv("MYSQL_LOCAL_PORT", "3330"))

    # Mask SSH key path in logs for security.
    safe_ssh_key = os.path.basename(ssh_key) if ssh_key else None
    logger.info(f"Starting SSH tunnel: {ssh_user}@{ssh_host}:{ssh_port} -> {local_port}:{remote_host}:{remote_port} (key: {safe_ssh_key})")

    # Build the system SSH command for tunneling.
    ssh_cmd = [
        'ssh',
        '-i', ssh_key,
        '-N', # Do not execute a remote command.
        '-o', 'ExitOnForwardFailure=yes', # Exit if tunnel cannot be established.
        '-o', 'BatchMode=yes',            # Non-interactive mode.
        '-L', f'{local_port}:{remote_host}:{remote_port}', # Local port forwarding.
        f'{ssh_user}@{ssh_host}',
        '-p', str(ssh_port)
    ]
    
    try:
        # Start the SSH process in the background.
        ssh_proc = subprocess.Popen(ssh_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        time.sleep(2)  # Give the tunnel a moment to establish.
        
        # Check if process died early.
        if ssh_proc.poll() is not None:
            stderr = ssh_proc.stderr.read().decode()
            raise RuntimeError(f"SSH tunnel process exited prematurely: {stderr}")
            
        yield "127.0.0.1", local_port
    except Exception as e:
        logger.error(f"Error starting SSH tunnel: {e}")
        raise
    finally:
        # Ensure the SSH process is terminated when the context is exited.
        logger.info("Terminating SSH tunnel process.")
        try:
            ssh_proc.terminate()
            ssh_proc.wait(timeout=5)
        except Exception as e:
            logger.error(f"Error terminating SSH tunnel: {e}")

def get_db_config(host=None, port=None):
    """
    Constructs the database connection configuration dictionary from environment variables.
    Validates that required credentials (USER and PASSWORD) are present.
    """
    user = os.getenv("MYSQL_USER")
    password = os.getenv("MYSQL_PASSWORD")
    database = os.getenv("MYSQL_DATABASE")

    if not user:
        logger.error("Missing required database configuration: MYSQL_USER is required")
        raise ValueError("Missing required database configuration")

    if password is None:
        logger.error("MYSQL_PASSWORD environment variable must be set (can be empty string for no password)")
        raise ValueError("Missing required database configuration")

    config = {
        "host": host or os.getenv("MYSQL_HOST", "localhost"),
        "port": port or int(os.getenv("MYSQL_PORT", "3306")),
        "user": user,
        "password": password,
        "charset": os.getenv("MYSQL_CHARSET", "utf8mb4"),
        "collation": os.getenv("MYSQL_COLLATION", "utf8mb4_unicode_ci"),
        "autocommit": True, # Ensure changes are committed immediately if supported.
        "sql_mode": os.getenv("MYSQL_SQL_MODE", "TRADITIONAL"),
        "connect_timeout": int(os.getenv("MYSQL_CONNECT_TIMEOUT", "10")),
        # Compatibility parameters for older MySQL versions (Issue #31)
        "auth_plugin": os.getenv("MYSQL_AUTH_PLUGIN"),
        "raise_on_warnings": os.getenv("MYSQL_RAISE_ON_WARNINGS", "false").lower() == "true",
    }

    # Remove None values
    config = {k: v for k, v in config.items() if v is not None}

    # Only set use_pure when explicitly requested. Passing use_pure=False
    # explicitly makes the connector raise ImportError if the C extension
    # is unavailable (e.g. built against a newer OpenSSL than the host has);
    # omitting the key lets it fall back to the pure-Python implementation.
    use_pure_env = os.getenv("MYSQL_USE_PURE")
    if use_pure_env is not None:
        config["use_pure"] = use_pure_env.lower() == "true"
    
    # Allow overriding collation/charset to be empty if needed for older versions.
    if config["charset"] == "": del config["charset"]
    if config["collation"] == "": del config["collation"]

    if database:
        config["database"] = database
        logger.info(f"Using default database: {database}")
    else:
        logger.info("No default database specified (multi-database mode).")

    # Configure SSL parameters based on the MYSQL_SSL_MODE environment variable.
    ssl_mode = os.getenv("MYSQL_SSL_MODE", "").upper()
    if ssl_mode == "DISABLED":
        config["ssl_disabled"] = True
    elif ssl_mode == "REQUIRED":
        config["ssl_verify_cert"] = True
    elif ssl_mode == "VERIFY_CA":
        config["ssl_verify_cert"] = True
        ssl_ca = os.getenv("MYSQL_SSL_CA")
        if ssl_ca:
            config["ssl_ca"] = ssl_ca
    elif ssl_mode == "VERIFY_IDENTITY":
        config["ssl_verify_cert"] = True
        config["ssl_verify_identity"] = True
        ssl_ca = os.getenv("MYSQL_SSL_CA")
        if ssl_ca:
            config["ssl_ca"] = ssl_ca

    return config

def format_csv(columns, rows, null="") -> str:
    """Formats a result set as CSV text, quoting only the values that need it."""
    table = [[null if v is None else str(v) for v in row] for row in [columns, *rows]]
    if len(columns) == 1:
        # Nothing to separate; keeps output such as EXPLAIN FORMAT=JSON readable.
        return "\n".join(row[0] for row in table)
    out = io.StringIO()
    csv.writer(out, lineterminator="\n").writerows(table)
    return out.getvalue()[:-1]

# Create the MCP Server instance.
app = Server("mysql_mcp_server")

@app.list_resources()
async def list_resources() -> list[Resource]:
    """
    Lists available MySQL tables (or databases if no default database is configured) as resources.
    This allows AI agents to discover what data is available.
    """
    def _sync_list():
        with maybe_ssh_tunnel() as (host, port):
            config = get_db_config(host, port)
            try:
                with connect(**config) as conn:
                    with conn.cursor() as cursor:
                        if "database" not in config:
                            # Multi-database mode: list available databases.
                            cursor.execute("SHOW DATABASES")
                            databases = cursor.fetchall()
                            return [
                                Resource(
                                    uri=f"mysql://database/{quote(db[0], safe='$')}",
                                    name=f"database_{db[0]}",
                                    mimeType="text/plain",
                                    description=f"MySQL database: {db[0]}"
                                )
                                for db in databases if db[0] not in SYSTEM_DATABASES
                            ]
                        else:
                            # Single-database mode: list tables in the configured database.
                            cursor.execute("SHOW TABLES")
                            tables = cursor.fetchall()
                            resources = []
                            for table in tables:
                                resources.append(
                                    Resource(
                                        uri=f"mysql://{quote(table[0], safe='$')}/data",
                                        name=f"table_{table[0]}",
                                        mimeType="text/plain",
                                        description=f"Data in table: {table[0]}"
                                    )
                                )
                            return resources
            except Error as e:
                error_msg = getattr(e, 'msg', None) or str(e) or 'Unknown MySQL error'
                logger.error(f"Failed to list resources: {error_msg}")
                return []
                
    return await anyio.to_thread.run_sync(_sync_list)

@app.list_resource_templates()
async def list_resource_templates() -> list[ResourceTemplate]:
    """
    Returns available resource templates. Currently returns an empty list,
    but implemented for better compatibility with tools like Visual Studio Code.
    """
    return []

@app.read_resource()
async def read_resource(uri: AnyUrl) -> str:
    """
    Reads the content of a specific table or lists tables within a database based on the provided URI.
    """
    def _sync_read():
        with maybe_ssh_tunnel() as (host, port):
            config = get_db_config(host, port)
            uri_str = str(uri)
            if not uri_str.startswith("mysql://"):
                raise ValueError(f"Invalid URI scheme: {uri_str}")

            parts = uri_str[8:].split('/')

            # Handle requests to list tables in a specific database.
            if len(parts) >= 2 and parts[0] == "database":
                db_name = validate_identifier(parts[1])
                try:
                    with connect(**config) as conn:
                        with conn.cursor() as cursor:
                            cursor.execute(f"USE `{db_name}`")
                            cursor.execute("SHOW TABLES")
                            tables = cursor.fetchall()
                            result = [f"Tables in database '{db_name}':"]
                            result.extend([table[0] for table in tables])
                            return "\n".join(result)
                except Error as e:
                    error_msg = getattr(e, 'msg', None) or str(e) or 'Unknown MySQL error'
                    raise RuntimeError(f"Database error: {error_msg}")

            # Handle requests to read data from a specific table.
            table = validate_identifier(parts[0])
            try:
                with connect(**config) as conn:
                    with conn.cursor() as cursor:
                        cursor.execute(f"SELECT * FROM `{table}` LIMIT 100")
                        columns = [desc[0] for desc in cursor.description]
                        rows = cursor.fetchall()
                        return format_csv(columns, rows)
            except Error as e:
                error_msg = getattr(e, 'msg', None) or str(e) or 'Unknown MySQL error'
                raise RuntimeError(f"Database error: {error_msg}")

    return await anyio.to_thread.run_sync(_sync_read)

@app.list_tools()
async def list_tools() -> list[Tool]:
    """
    Defines the tools available to AI agents via this MCP server.
    """
    execute_name = _tool_name("execute_sql")
    schema_name = _tool_name("get_schema_info")
    sample_name = _tool_name("get_table_sample")
    return [
        Tool(
            name=execute_name,
            description=(
                "Execute a SQL statement against the MySQL server. "
                "Use for SELECT, DML (INSERT/UPDATE/DELETE), SHOW, DESCRIBE, and ad-hoc queries. "
                "Supports cross-database queries using database.table notation. "
                "Single statements only — use fully qualified names instead of USE statements."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "The SQL statement to execute. Single statements only."
                    }
                },
                "required": ["query"]
            },
            annotations=ToolAnnotations(
                title="Execute SQL",
                readOnlyHint=False,
                destructiveHint=True
            )
        ),
        Tool(
            name=schema_name,
            description=(
                "Get column metadata for a table or all tables in the configured database: "
                "column names, data types, nullability, default values, and comments. "
                "Call this before querying an unfamiliar table. "
                "Omit table_name to see all tables at once. "
                "Accepts bare table names (uses MYSQL_DATABASE) or database.table for cross-database lookups."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "table_name": {
                        "type": "string",
                        "description": "Optional: bare table name, or database.table for a cross-database lookup."
                    }
                }
            },
            annotations=ToolAnnotations(
                title="Get Schema Info",
                readOnlyHint=True,
                destructiveHint=False
            )
        ),
        Tool(
            name=sample_name,
            description=(
                "Fetch a small sample of rows from a table to understand its data format and content. "
                f"Use alongside {schema_name} before writing complex queries. "
                "Accepts bare table names (uses MYSQL_DATABASE) or database.table for cross-database lookups."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "table_name": {
                        "type": "string",
                        "description": "Table to sample. Use database.table notation for cross-database queries."
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Number of rows to return (default 5, max 20)."
                    }
                },
                "required": ["table_name"]
            },
            annotations=ToolAnnotations(
                title="Get Table Sample",
                readOnlyHint=True,
                destructiveHint=False
            )
        )
    ]

@app.call_tool()
async def call_tool(name: str, arguments: dict) -> list[TextContent]:
    """
    Dispatches tool calls from AI agents to the appropriate implementation logic.
    """
    try:
        # repr() escapes CR/LF so caller-supplied values can't forge log lines.
        logger.info(f"Calling tool: {name!r} with arguments: {arguments!r}")
        base_name = _resolve_tool_name(name)

        if base_name == "execute_sql":
            query = arguments.get("query")
            if not query:
                raise ValueError("Query is required")
            if has_multiple_statements(query):
                return [TextContent(type="text", text=(
                    "Only single statements are supported. "
                    "Instead of USE statements, use fully qualified names: database.table"
                ))]
            return await run_query(query)

        elif base_name == "get_schema_info":
            table_name = arguments.get("table_name")
            if table_name:
                db, tbl = parse_table_arg(table_name)
                schema_filter = f"TABLE_SCHEMA = '{db}'" if db else "TABLE_SCHEMA = DATABASE()"
                query = f"SELECT COLUMN_NAME, DATA_TYPE, IS_NULLABLE, COLUMN_DEFAULT, COLUMN_COMMENT FROM information_schema.COLUMNS WHERE {schema_filter} AND TABLE_NAME = '{tbl}' ORDER BY ORDINAL_POSITION"
            else:
                query = "SELECT TABLE_NAME, COLUMN_NAME, DATA_TYPE, IS_NULLABLE FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() ORDER BY TABLE_NAME, ORDINAL_POSITION"
            return await run_query(query)

        elif base_name == "get_table_sample":
            db, tbl = parse_table_arg(arguments.get("table_name"))
            limit = min(arguments.get("limit", 5), 20)
            table_ref = f"`{db}`.`{tbl}`" if db else f"`{tbl}`"
            query = f"SELECT * FROM {table_ref} LIMIT {limit}"
            return await run_query(query)

        else:
            raise ValueError(f"Unknown tool: {name}")
    except Exception as e:
        logger.error(f"Error in call_tool: {str(e)!r}")
        logger.debug(traceback.format_exc())
        # Return the error as a TextContent so the client can display it.
        # This addresses Issue #50 where errors were not being reported clearly.
        return [TextContent(type="text", text=f"Error calling tool {name}: {str(e)}")]

@app.list_prompts()
async def list_prompts() -> list[Prompt]:
    return [
        Prompt(
            name="explore_database",
            description=(
                "Systematically explore the database: discover available tables, "
                "inspect their schemas, sample the data, and summarize what's there."
            ),
            arguments=[]
        ),
        Prompt(
            name="analyze_table",
            description=(
                "Deep-dive into a specific table: retrieve its schema, sample its data, "
                "and suggest useful queries."
            ),
            arguments=[
                PromptArgument(
                    name="table_name",
                    description="Table to analyze. Use database.table notation for cross-database queries.",
                    required=True
                )
            ]
        ),
    ]

@app.get_prompt()
async def get_prompt(name: str, arguments: dict | None) -> GetPromptResult:
    schema_name = _tool_name("get_schema_info")
    sample_name = _tool_name("get_table_sample")
    if name == "explore_database":
        return GetPromptResult(
            description="Systematic database exploration workflow",
            messages=[
                PromptMessage(
                    role="user",
                    content=TextContent(type="text", text=(
                        "Explore this MySQL database systematically:\n\n"
                        "1. Call list_resources to discover available tables "
                        "(or databases when MYSQL_DATABASE is not set).\n"
                        f"2. Call {schema_name} with no table_name to see all table structures at once, "
                        "or for each table of interest individually.\n"
                        f"3. Call {sample_name} on 2–3 representative tables to understand "
                        "data format and content.\n"
                        "4. Summarize: describe what each table stores, note relationships "
                        "(foreign keys, shared ID columns), and suggest 3–5 queries "
                        "an analyst would find useful."
                    ))
                )
            ]
        )
    elif name == "analyze_table":
        table_name = (arguments or {}).get("table_name", "")
        return GetPromptResult(
            description=f"Analysis workflow for: {table_name}",
            messages=[
                PromptMessage(
                    role="user",
                    content=TextContent(type="text", text=(
                        f"Analyze the table `{table_name}`:\n\n"
                        f"1. Call {schema_name} with table_name=\"{table_name}\" "
                        "to retrieve column names, types, nullability, and comments.\n"
                        f"2. Call {sample_name} with table_name=\"{table_name}\" "
                        "to see representative rows.\n"
                        "3. Based on the schema and sample, provide:\n"
                        "   - A plain-English description of what this table stores\n"
                        "   - Notable columns (primary keys, foreign keys, important fields)\n"
                        "   - Data quality observations (NULLs, patterns, value ranges)\n"
                        "   - 3–5 example SQL queries useful for analysis"
                    ))
                )
            ]
        )
    else:
        raise ValueError(f"Unknown prompt: {name}")

# Quoted strings, quoted identifiers and comments, where ";" is not a separator.
_QUOTED_OR_COMMENT = re.compile(
    r"""'[^']*'|"[^"]*"|`[^`]*`|/\*.*?\*/|\#[^\n]*|--(?=[\x00-\x20]|\Z)[^\n]*""",
    re.DOTALL,
)


def has_multiple_statements(query: str) -> bool:
    """
    Whether the query contains a ";" that separates statements.
    Backslashes and /*! */ or /*+ */ comments are read differently depending on the
    SQL mode and server version, so with those any inner ";" counts as a separator.
    """
    if not re.search(r"\\|/\*[!+M]", query):
        query = _QUOTED_OR_COMMENT.sub("x", query)
    return ";" in query.strip().rstrip(";")


async def run_query(query: str) -> list[TextContent]:
    """
    A helper function that handles the execution of a SQL query,
    formatting the results based on the query type (SHOW, DESCRIBE, SELECT, or DML).
    Uses anyio.to_thread.run_sync to prevent blocking the async event loop.
    """
    def _sync_run():
        with maybe_ssh_tunnel() as (host, port):
            config = get_db_config(host, port)
            try:
                with connect(**config) as conn:
                    with conn.cursor() as cursor:
                        cursor.execute(query)
                        query_upper = query.strip().upper()

                        # Specific handling for 'SHOW TABLES' to provide a cleaner header.
                        if query_upper.startswith("SHOW TABLES"):
                            tables = cursor.fetchall()
                            db_name = config.get("database", "all databases")
                            result = [f"Tables_in_{db_name}"]
                            result.extend([table[0] for table in tables])
                            return [TextContent(type="text", text="\n".join(result))]

                        # Specific handling for inspection queries to format results clearly.
                        elif any(query_upper.startswith(p) for p in ["DESCRIBE ", "DESC ", "SHOW COLUMNS FROM ", "SHOW FIELDS FROM "]):
                            columns = [desc[0] for desc in cursor.description]
                            rows = cursor.fetchall()
                            # Show None values as the string "NULL" for clarity in output.
                            return [TextContent(type="text", text=format_csv(columns, rows, null="NULL"))]

                        # Handling for standard result sets (SELECT, etc.).
                        elif cursor.description is not None:
                            columns = [desc[0] for desc in cursor.description]
                            rows = cursor.fetchall()
                            if not rows:
                                return [TextContent(type="text", text="Query executed successfully. No results returned.")]
                            return [TextContent(type="text", text=format_csv(columns, rows))]

                        # Handling for Data Manipulation Language (DML) queries like INSERT, UPDATE, DELETE.
                        else:
                            conn.commit() # Ensure changes are persistent.
                            return [TextContent(type="text", text=f"Query executed successfully. Rows affected: {cursor.rowcount}")]

            except Error as e:
                # Extract and log specific MySQL error messages.
                error_msg = getattr(e, 'msg', None) or str(e) or 'Unknown MySQL error'
                logger.error(f"Error executing SQL: {error_msg}")
                return [TextContent(type="text", text=f"Error executing query: {error_msg}")]

    return await anyio.to_thread.run_sync(_sync_run)

async def main():
    """
    Main entry point for the MCP server.
    Supports both STDIO (default) and SSE (HTTP) transport modes.
    """
    global TOOL_NAME_PREFIX
    TOOL_NAME_PREFIX = load_tool_name_prefix()
    transport = os.getenv("MCP_TRANSPORT", "stdio").lower()
    if transport == "sse":
        await _run_sse_server()
    else:
        await _run_stdio_server()

async def _run_stdio_server():
    """Runs the server using standard input/output streams."""
    from mcp.server.stdio import stdio_server
    logger.info("Starting MySQL MCP server (STDIO)...")
    async with stdio_server() as (read_stream, write_stream):
        try:
            await app.run(
                read_stream,
                write_stream,
                app.create_initialization_options()
            )
        except Exception as e:
            logger.error(f"Server error: {str(e)}", exc_info=True)
            raise

async def _run_sse_server():
    """
    Runs the server using Server-Sent Events (SSE) over HTTP.
    Requires 'starlette' and 'uvicorn' dependencies.
    """
    try:
        from mcp.server.sse import SseServerTransport
        from starlette.applications import Starlette
        from starlette.routing import Mount, Route
        from starlette.responses import Response
        import uvicorn
    except ImportError:
        logger.error("SSE transport requires additional dependencies. Install with: pip install mysql_mcp_server[sse]")
        raise

    logger.info("Starting MySQL MCP server (SSE)...")

    host = os.getenv("MCP_SSE_HOST", "0.0.0.0")
    port_str = os.getenv("MCP_SSE_PORT") or os.getenv("PORT") or "8000"
    port = int(port_str)

    # Build security settings with DNS rebinding protection.
    # allowed_hosts controls which Host header values are accepted; without this
    # a DNS rebinding attack can relay requests through the victim's browser.
    try:
        from mcp.server.transport_security import TransportSecuritySettings

        allowed_hosts_env = os.getenv("MCP_SSE_ALLOWED_HOSTS", "")
        if allowed_hosts_env:
            allowed_hosts = [h.strip() for h in allowed_hosts_env.split(",") if h.strip()]
        else:
            allowed_hosts = [f"localhost:{port}", f"127.0.0.1:{port}"]
            if host not in ("0.0.0.0", "127.0.0.1", "localhost", "::"):
                allowed_hosts.append(f"{host}:{port}")

        logger.info(
            "SSE DNS rebinding protection enabled. Allowed hosts: %s. "
            "Override with MCP_SSE_ALLOWED_HOSTS (comma-separated).",
            ", ".join(allowed_hosts),
        )
        security_settings = TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=allowed_hosts,
        )
    except ImportError:
        logger.warning(
            "mcp.server.transport_security not available (upgrade mcp>=1.9.0 for DNS rebinding protection). "
            "Running without Origin/Host validation."
        )
        security_settings = None

    sse = SseServerTransport("/messages/", security_settings=security_settings) if security_settings is not None else SseServerTransport("/messages/")

    async def handle_sse(request):
        """Handler for the SSE connection endpoint."""
        async with sse.connect_sse(request.scope, request.receive, request._send) as streams:
            await app.run(streams[0], streams[1], app.create_initialization_options())
        return Response()

    async def health_check(request):
        """Simple health check endpoint."""
        return Response("MySQL MCP Server is running", media_type="text/plain")

    # Define the Starlette application with SSE routes and a health check.
    starlette_app = Starlette(
        routes=[
            Route("/", endpoint=health_check),
            Route("/sse", endpoint=handle_sse),
            Mount("/messages/", app=sse.handle_post_message),
        ]
    )

    # Configure and start the Uvicorn server.
    server_config = uvicorn.Config(starlette_app, host=host, port=port, log_level="info")
    server = uvicorn.Server(server_config)
    await server.serve()

if __name__ == "__main__":
    # Start the asyncio event loop.
    asyncio.run(main())
