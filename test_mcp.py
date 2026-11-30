"""Minimal MCP client: launches server.py over stdio, lists the tools and calls a few.
Usage: FMP_API_KEY=... uv run python test_mcp.py [TICKER]"""
import asyncio, os, sys
sys.stdout.reconfigure(encoding="utf-8")  # Windows console
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

SYMBOL = sys.argv[1] if len(sys.argv) > 1 else "AAPL"
CALLS = [
    ("search_stock", {"query": "apple", "limit": 3}),
    ("search_stock", {"query": "santander", "limit": 3}),
    ("get_quote", {"symbol": SYMBOL}),
    ("get_company_profile", {"symbol": SYMBOL}),
    ("get_valuation_ratios", {"symbol": SYMBOL}),
    ("get_ratios_history", {"symbol": SYMBOL, "limit": 3}),
    ("get_financial_statement", {"symbol": SYMBOL, "statement": "cash_flow", "limit": 3}),
    ("get_analyst_estimates", {"symbol": SYMBOL, "limit": 2}),
    ("get_financial_scores", {"symbol": SYMBOL}),
]

async def main():
    params = StdioServerParameters(command=sys.executable, args=["server.py"], env=dict(os.environ))
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            print("TOOLS:", [t.name for t in (await s.list_tools()).tools])
            for name, args in CALLS:
                res = await s.call_tool(name, args)
                print(f"\n== {name} {args}\n{res.content[0].text[:600]}")
asyncio.run(main())
