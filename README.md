# mcp-investing

A minimal **MCP** (Model Context Protocol) server that lets Claude or any other MCP client query **stock fundamentals** — valuation ratios, financial statements, analyst estimates and financial health scores — through the official [Financial Modeling Prep](https://financialmodelingprep.com) (FMP) API.

> Educational, unofficial project. Not affiliated with FMP or Investing.com. It provides information, not financial advice.

## Why FMP and not investing.com

The original goal was to read the fundamentals shown on [investing.com/equities](https://www.investing.com/equities). That isn't viable:

- investing.com sits behind Cloudflare: any automated request gets **HTTP 403**, even `robots.txt`.
- Getting past it would mean disguising the client as a browser, which bypasses their bot protection and goes against their terms of use. It would also break every time they change the protection.

FMP offers the same kind of data (ratios, statements, estimates) through a documented API with a free key, so this server uses it.

## What it can do

| Tool | What it's for |
|---|---|
| `search_stock` | Find a company's ticker by name or ticker |
| `get_company_profile` | What the company does, sector, country, market cap, CEO… |
| `get_quote` | Current price, daily change, 52-week range, moving averages |
| `get_valuation_ratios` | TTM snapshot: P/E, PEG, EV/EBITDA, P/B, P/FCF, margins, ROE, ROIC, debt, dividend… |
| `get_ratios_history` | The same ratios per fiscal year or quarter, to see trends |
| `get_financial_statement` | Income statement, balance sheet or cash flow statement |
| `get_analyst_estimates` | Revenue/EPS estimates, price target consensus, buy/hold/sell grades |
| `get_financial_scores` | Altman Z-Score and Piotroski F-Score |

Tickers use FMP's format: `AAPL` (US), `SAN.MC` (Madrid), `BMW.DE` (Frankfurt), `AIR.PA` (Paris), `VOD.L` (London). Use `search_stock` if unsure.

Example prompt: *"Is Microsoft expensive compared to its own history? Compare its current P/E and EV/EBITDA with the last 5 years."*

## Installation

Requirements: Python 3.10+, [uv](https://docs.astral.sh/uv/) and a free FMP API key (sign up at financialmodelingprep.com → Dashboard → API key).

```bash
git clone https://github.com/ikermu01/mcp-investing.git
cd mcp-investing
uv sync
```

The key is passed as the `FMP_API_KEY` environment variable. **Don't commit it** to the repository.

## Connect it to your client

Replace `/path/to/mcp-investing` with the folder of this project (on Windows use `/`, e.g. `C:/Users/your-user/mcp-investing`) and `YOUR_KEY` with your FMP key.

### Claude Code

```bash
claude mcp add mcp-investing -s user -e FMP_API_KEY=YOUR_KEY -- uv --directory /path/to/mcp-investing run server.py
```

### OpenCode

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "mcp-investing": {
      "type": "local",
      "command": ["uv", "--directory", "/path/to/mcp-investing", "run", "server.py"],
      "environment": { "FMP_API_KEY": "YOUR_KEY" },
      "enabled": true
    }
  }
}
```

### Other clients (e.g. Claude Desktop)

```json
{
  "mcpServers": {
    "mcp-investing": {
      "command": "uv",
      "args": ["--directory", "/path/to/mcp-investing", "run", "server.py"],
      "env": { "FMP_API_KEY": "YOUR_KEY" }
    }
  }
}
```

## Testing

```bash
FMP_API_KEY=YOUR_KEY uv run python test_mcp.py AAPL      # calls every tool once
npx @modelcontextprotocol/inspector -e FMP_API_KEY=YOUR_KEY uv --directory . run server.py
```

## How it works

Everything lives in `server.py`:

- A single function, `fmp()`, talks to `https://financialmodelingprep.com/stable/…`. It adds the key, caches responses (60 s for quotes, 6 h for fundamentals, to save the daily quota) and turns FMP's `{"Error Message": …}` into `{"error": …}` that the model can read. The key never appears in error messages.
- Each function decorated with `@mcp.tool()` is a tool, and **its docstring is what the model reads** to decide when to use it.
- FMP field names are **not hard-coded**: responses are passed through with empty values and filing metadata removed. Multi-period data is pivoted to `{field: {date: value}}` (most recent first), the same shape as `mi-yahoo-finance`. So a renamed field in FMP never breaks a tool.

## Limitations

- The free FMP plan (checked November 2026) has a daily call limit, returns at most **5 periods** (`limit` ≤ 5; annual and quarterly both work) and only covers a subset of stocks: AAPL or MSFT work, but SAN.MC, BMW.DE and even Santander's NYSE ADR (SAN) answer `not available under your current subscription`. `search_stock` does find them; it's the data that is premium. When something isn't covered, the tool returns FMP's message as `{"error": …}`; in `get_valuation_ratios`, `get_ratios_history` and `get_analyst_estimates` a failing block doesn't break the rest.
- Ratios may differ slightly from other websites (Yahoo, investing.com) because each source uses different denominators (TTM vs. fiscal year, diluted vs. basic EPS…).
