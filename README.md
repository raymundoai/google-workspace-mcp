# Google Workspace MCP

MCP server for structured Google Docs, Sheets and Drive operations. It exposes
high-level tools for document editing, table formatting, hyperlinks, Drive
organization and spreadsheet updates while keeping OAuth per user.

## Design goals

- semantic operations instead of raw API calls;
- explicit OAuth and consent boundaries;
- style-preserving document changes;
- Google Drive and Sheets helpers behind typed MCP tools;
- deployable through Docker or a remote HTTP runtime.

## Setup

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e .
cp .env.example .env
docs-mcp
```

The repository contains no Google account, document ID, OAuth client or real
test fixture. Use a dedicated development project when testing integrations.
