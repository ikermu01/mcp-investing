"""Stock fundamentals MCP server: FastMCP + Financial Modeling Prep (FMP) "stable" API.

Why not scrape investing.com? It sits behind Cloudflare (every automated request gets
HTTP 403, even robots.txt) and its terms forbid scraping. FMP offers the same kind of
fundamental data through an official, documented API with a free key. See README.md.

Design (same as mi-yahoo-finance):
  - one function decorated with @mcp.tool() = one tool; its docstring is what the model reads;
  - compact JSON responses, errors returned as {"error": ...} so the model can react;
  - in-memory cache (the free plan has a daily call quota, so fundamentals are cached for hours).
The server does NOT hard-code FMP field names: it passes them through, dropping empty
values and metadata, so a renamed field in FMP never breaks a tool.
"""
import json
import logging
import os
import re
import time
from typing import Annotated, Literal

import httpx
from mcp.server.fastmcp import FastMCP
from pydantic import Field

mcp = FastMCP("mi-investing")
# httpx logs every request URL at INFO level, and the URL carries the API key: silence it.
logging.getLogger("httpx").setLevel(logging.WARNING)

# ---------------------------------------------------------------------------
# STEP 1. Configuration
# ---------------------------------------------------------------------------
BASE = "https://financialmodelingprep.com/stable"
API_KEY = os.environ.get("FMP_API_KEY", "").strip()
HEADERS = {"User-Agent": "mi-investing-mcp/0.1 (personal, educational use)"}

SYMBOL_DESC = (
    "Stock ticker as FMP writes it. US without suffix (AAPL, MSFT); other markets with a "
    "suffix: SAN.MC (Madrid), BMW.DE (Frankfurt), AIR.PA (Paris), VOD.L (London). "
    "If unsure, call search_stock first. The free FMP plan only covers a subset of (mostly US, "
    "large-cap) stocks; for the rest FMP answers 'not available under your current subscription'."
)
PERIOD_DESC = "annual = fiscal years; quarter = quarters"

# Seconds each kind of data stays cached (the free plan allows a limited number of calls a day).
TTL_QUOTE = 60
TTL_FUNDAMENTALS = 6 * 3600

# Fields that only describe the filing, not the company's numbers.
META = {
    "symbol", "cik", "reportedCurrency", "filingDate", "acceptedDate", "fillingDate",
    "calendarYear", "fiscalYear", "period", "link", "finalLink",
}


def err(msg: str) -> str:
    # Errors are returned as text: the model reads them and can fix its call.
    return json.dumps({"error": msg}, ensure_ascii=False)


def out(data) -> str:
    return json.dumps(data, ensure_ascii=False)


def normalize(symbol: str) -> str:
    s = symbol.strip().upper()
    if not re.fullmatch(r"[A-Z0-9.\-^=]{1,20}", s):
        raise ValueError("Invalid ticker (use letters, digits, '.', '-'; e.g. AAPL, SAN.MC)")
    return s


def _clean(value):
    """Rounds floats and drops null/empty values (they only waste the model's context)."""
    if isinstance(value, float):
        return round(value, 4)
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items() if v not in (None, "", [], {})}
    if isinstance(value, list):
        return [_clean(v) for v in value]
    return value


# ---------------------------------------------------------------------------
# STEP 2. One single function talks to FMP (if FMP changes, adapt only this)
# ---------------------------------------------------------------------------
_cache: dict[str, tuple[float, object]] = {}


class FMPError(Exception):
    pass


def fmp(path: str, ttl: int = TTL_FUNDAMENTALS, **params):
    """GET {BASE}/{path}?...&apikey=... with cache. Returns the decoded JSON."""
    if not API_KEY:
        raise FMPError(
            "FMP_API_KEY is not set. Get a free key at financialmodelingprep.com and pass it "
            "to the server as the FMP_API_KEY environment variable (see README)."
        )
    key = path + "?" + "&".join(f"{k}={v}" for k, v in sorted(params.items()))
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    try:
        r = httpx.get(f"{BASE}/{path}", params={**params, "apikey": API_KEY},
                      headers=HEADERS, timeout=30)
    except httpx.HTTPError as e:
        # httpx messages can include the URL: never let the key leak into the answer.
        raise FMPError(f"Network error calling FMP: {str(e).replace(API_KEY, '***')}") from None
    try:
        data = r.json()
    except ValueError:
        # Plan limits come as plain text with HTTP 402, e.g. "Premium Query Parameter: ...
        # 'limit' must be between 0 and 5" or "... 'symbol' is not available under your subscription".
        msg = r.text.split(" Please visit")[0].split(" please visit")[0].strip()[:300]
        raise FMPError(f"FMP (HTTP {r.status_code}): {msg or 'empty response'}") from None
    # FMP reports problems (bad key, premium-only endpoint or parameter, quota) like this.
    if isinstance(data, dict) and "Error Message" in data:
        raise FMPError(f"FMP (HTTP {r.status_code}): {data['Error Message']}")
    if r.status_code != 200:
        raise FMPError(f"FMP returned HTTP {r.status_code}: {str(data)[:300]}")
    _cache[key] = (time.time(), data)
    return data


def _first(data, what: str, symbol: str) -> dict:
    """FMP returns lists even for one record: take the first or fail clearly."""
    if isinstance(data, list) and data:
        return data[0]
    raise FMPError(f"No {what} for {symbol} (wrong ticker, or not covered by your FMP plan)")


def _strip_ttm(d: dict) -> dict:
    """'priceToEarningsRatioTTM' -> 'priceToEarningsRatio' (the tool already says it is TTM)."""
    return {(k[:-3] if k.endswith("TTM") else k): v for k, v in d.items()}


def _by_field(rows: list[dict]) -> dict:
    """[{date, a, b}, ...] -> {a: {date: v}, b: {date: v}}, most recent date first
    (same shape as mi-yahoo-finance's financial statements)."""
    rows = sorted(rows, key=lambda r: r.get("date", ""), reverse=True)
    table: dict[str, dict] = {}
    for row in rows:
        date = row.get("date")
        for k, v in row.items():
            if k == "date" or k in META or v is None:
                continue
            table.setdefault(k, {})[date] = round(v, 4) if isinstance(v, float) else v
    return table


def _periods(rows: list[dict]) -> list[dict]:
    """Labels of the periods returned: date + fiscal year/period when FMP gives them."""
    keys = ("date", "fiscalYear", "calendarYear", "period")
    rows = sorted(rows, key=lambda r: r.get("date", ""), reverse=True)
    return [{k: r[k] for k in keys if r.get(k) is not None} for r in rows]


MAIN_EXCHANGES = {"NASDAQ", "NYSE", "AMEX"}


def _rank(it: dict, q: str) -> tuple:
    """Search order: exact ticker, then names starting with the query, then main listings
    (US exchanges and tickers without a market suffix) before secondary ones (APC.DE...)."""
    sym, name = it.get("symbol", "").upper(), (it.get("name") or "").lower()
    return (
        sym != q.upper(),
        not name.startswith(q.lower()),
        it.get("exchange") not in MAIN_EXCHANGES,
        "." in sym,
        len(sym),
    )


# ---------------------------------------------------------------------------
# STEP 3. Tools: what the model will see
# ---------------------------------------------------------------------------
@mcp.tool()
def search_stock(
    query: Annotated[str, Field(description="Company name (or part of it) or ticker. E.g.: 'apple', 'santander', 'NVDA'")],
    limit: Annotated[int, Field(ge=1, le=25)] = 10,
) -> str:
    """Finds the FMP ticker of a company by name or ticker. Use it FIRST when you don't
    know the exact ticker (e.g. for non-US stocks, which need a market suffix).
    Returns JSON: a list of {symbol, name, currency, exchange...}, exact ticker matches first."""
    try:
        q = query.strip()
        if not q:
            return err("Empty query")
        results: dict[str, dict] = {}
        errors = []
        for path in ("search-symbol", "search-name"):  # by ticker, then by name
            try:
                for it in fmp(path, query=q, limit=50) or []:
                    results.setdefault(it.get("symbol"), it)
            except FMPError as e:  # one search failing doesn't bring down the other
                errors.append(str(e))
        if not results:
            return err(errors[0] if errors else f"No stocks found for '{q}'")
        return out(_clean(sorted(results.values(), key=lambda it: _rank(it, q))[:limit]))
    except Exception as e:
        return err(f"{query}: {e}")


@mcp.tool()
def get_company_profile(
    symbol: Annotated[str, Field(description=SYMBOL_DESC)],
) -> str:
    """Company profile: name, sector, industry, country, exchange, currency, market cap,
    price, beta, last dividend, employees, CEO, website and business description.
    Use it for "what is / what does this company do". For valuation use get_valuation_ratios.
    Returns JSON with FMP's field names (companyName, sector, industry, marketCap,
    description...). Amounts in currency UNITS. Missing fields are omitted."""
    try:
        s = normalize(symbol)
        prof = _first(fmp("profile", symbol=s), "profile", s)
        prof.pop("image", None)  # a logo URL is useless to the model
        return out(_clean(prof))
    except Exception as e:
        return err(f"{symbol}: {e}")


@mcp.tool()
def get_quote(
    symbol: Annotated[str, Field(description=SYMBOL_DESC)],
) -> str:
    """Current quote: price, daily change and change %, day and 52-week range, volume,
    market cap, 50/200-day moving averages. Use it for "how much is X worth now".
    Returns JSON with FMP's field names (price, change, changePercentage in %, dayLow,
    dayHigh, yearLow, yearHigh, volume, marketCap, priceAvg50, priceAvg200...).
    Data may be delayed relative to the market."""
    try:
        s = normalize(symbol)
        return out(_clean(_first(fmp("quote", ttl=TTL_QUOTE, symbol=s), "quote", s)))
    except Exception as e:
        return err(f"{symbol}: {e}")


@mcp.tool()
def get_valuation_ratios(
    symbol: Annotated[str, Field(description=SYMBOL_DESC)],
) -> str:
    """Current snapshot (trailing twelve months, TTM) of fundamental ratios and per-share metrics:
    valuation (P/E, PEG, price/sales, price/book, price/free cash flow, EV/EBITDA, EV/sales,
    earnings and FCF yield), profitability (gross/operating/net margins, ROE, ROA, ROIC),
    debt and liquidity (debt/equity, net debt/EBITDA, current ratio, interest coverage),
    dividends (yield, payout) and efficiency (asset turnover, days of inventory...).
    Use it to judge whether a stock is expensive or cheap and how profitable and indebted it is.
    For how these ratios evolved over several years use get_ratios_history.
    Returns JSON {"symbol", "ratios": {...}, "key_metrics": {...}} with FMP's field names
    (the TTM suffix is removed). Ratios as multiples; margins, returns and yields as
    FRACTIONS (0.25 = 25 %); amounts in currency UNITS. Missing fields are omitted."""
    try:
        s = normalize(symbol)
        result = {"symbol": s}
        for name, path in (("ratios", "ratios-ttm"), ("key_metrics", "key-metrics-ttm")):
            try:
                block = _strip_ttm(_first(fmp(path, symbol=s), name, s))
                block.pop("symbol", None)
                result[name] = _clean(block)
            except FMPError as e:  # one failing block doesn't bring down the other
                result[name] = {"error": str(e)}
        if all("error" in result[k] for k in ("ratios", "key_metrics")):
            return err(result["ratios"]["error"])
        return out(result)
    except Exception as e:
        return err(f"{symbol}: {e}")


@mcp.tool()
def get_ratios_history(
    symbol: Annotated[str, Field(description=SYMBOL_DESC)],
    period: Annotated[Literal["annual", "quarter"], Field(description=PERIOD_DESC)] = "annual",
    limit: Annotated[int, Field(ge=1, le=10, description="Number of periods (the free plan allows up to 5)")] = 5,
) -> str:
    """Historical fundamental ratios and per-share metrics, one value per fiscal year (or
    quarter): P/E, price/book, EV/EBITDA, margins, ROE, ROIC, debt/equity, dividend yield, etc.
    Use it to see trends (is the company getting more profitable? is it cheaper than its own
    history?). For today's snapshot use get_valuation_ratios.
    Returns JSON {"symbol", "period", "periods": [...], "ratios": {field: {date: value}},
    "key_metrics": {field: {date: value}}}, most recent date first. Same units as
    get_valuation_ratios (margins/returns/yields as fractions)."""
    try:
        s = normalize(symbol)
        result: dict = {"symbol": s, "period": period}
        for name, path in (("ratios", "ratios"), ("key_metrics", "key-metrics")):
            try:
                rows = fmp(path, symbol=s, period=period, limit=limit)
                if not rows:
                    raise FMPError(f"No {name} history for {s}")
                result.setdefault("periods", _periods(rows))
                result[name] = _by_field(rows)
            except FMPError as e:
                result[name] = {"error": str(e)}
        if all("error" in result[k] for k in ("ratios", "key_metrics")):
            return err(result["ratios"]["error"])
        return out(result)
    except Exception as e:
        return err(f"{symbol}: {e}")


STATEMENTS = {
    "income": "income-statement",
    "balance": "balance-sheet-statement",
    "cash_flow": "cash-flow-statement",
}


@mcp.tool()
def get_financial_statement(
    symbol: Annotated[str, Field(description=SYMBOL_DESC)],
    statement: Annotated[
        Literal["income", "balance", "cash_flow"],
        Field(description="income = income statement (revenue, EBITDA, net income, EPS); "
                          "balance = balance sheet (assets, debt, cash, equity); "
                          "cash_flow = cash flow statement (operating CF, capex, FCF, buybacks, dividends)"),
    ],
    period: Annotated[Literal["annual", "quarter"], Field(description=PERIOD_DESC)] = "annual",
    limit: Annotated[int, Field(ge=1, le=10, description="Number of periods (the free plan allows up to 5)")] = 5,
) -> str:
    """A company's published financial statements over several years (or quarters):
    - income: revenue, gross profit, operating income, EBITDA, net income, EPS, shares...
    - balance: cash, receivables, inventory, total assets, total debt, net debt, equity...
    - cash_flow: operating cash flow, capex, free cash flow, buybacks, dividends paid...
    Use it to analyze growth, solvency and cash generation. For ready-made ratios use
    get_valuation_ratios or get_ratios_history.
    Returns JSON {"symbol", "currency", "statement", "period", "periods": [...],
    "data": {field: {date: amount}}}, most recent date first. Field names are FMP's
    (revenue, netIncome, totalDebt, freeCashFlow...). Amounts in UNITS of "currency"
    (not thousands: 2,098,177,000 = 2,098 million)."""
    try:
        s = normalize(symbol)
        rows = fmp(STATEMENTS[statement], symbol=s, period=period, limit=limit)
        if not rows:
            return err(f"No {statement} statement for {s} (wrong ticker, or not covered by your FMP plan)")
        return out({
            "symbol": s,
            "currency": rows[0].get("reportedCurrency"),
            "statement": statement,
            "period": period,
            "periods": _periods(rows),
            "data": _by_field(rows),
        })
    except Exception as e:
        return err(f"{symbol}: {e}")


def _next_years(rows: list[dict], n: int) -> list[dict]:
    """FMP lists the furthest fiscal year first (and a small limit keeps only those):
    keep the n nearest fiscal years that haven't closed yet, nearest first."""
    today = time.strftime("%Y-%m-%d")
    rows = sorted(rows or [], key=lambda r: r.get("date", ""))
    return [r for r in rows if r.get("date", "") >= today][:n]


@mcp.tool()
def get_analyst_estimates(
    symbol: Annotated[str, Field(description=SYMBOL_DESC)],
    section: Annotated[
        Literal["all", "estimates", "price_target", "grades"],
        Field(description="Which part to return; all = every section"),
    ] = "all",
    limit: Annotated[int, Field(ge=1, le=10, description="Number of fiscal years of estimates")] = 4,
) -> str:
    """What analysts expect for the company:
    - estimates: forecast revenue, EBITDA, net income and EPS per fiscal year (low, high,
      average and number of analysts). Useful for forward P/E and expected growth.
    - price_target: consensus price target per share (high, low, consensus, median),
      in the trading currency; it is not a percentage.
    - grades: count of buy / hold / sell recommendations and the consensus.
    Use it for expectations about the future; for already published data use
    get_financial_statement. Returns JSON {"symbol", <section>: ...} with FMP's field names.
    Estimates cover the next fiscal years not yet closed, nearest first (each with its
    fiscal year-end "date"); amounts in currency UNITS.
    A section the FMP plan doesn't cover returns {"error": ...} without breaking the rest."""
    try:
        s = normalize(symbol)
        calls = {
            "estimates": lambda: _next_years(fmp("analyst-estimates", symbol=s, period="annual", limit=10), limit),
            "price_target": lambda: _first(fmp("price-target-consensus", symbol=s), "price target", s),
            "grades": lambda: _first(fmp("grades-consensus", symbol=s), "grades", s),
        }
        wanted = list(calls) if section == "all" else [section]
        result: dict = {"symbol": s}
        for name in wanted:
            try:
                data = calls[name]()
                if name == "estimates":
                    data = [{k: v for k, v in row.items() if k != "symbol"} for row in data]
                elif isinstance(data, dict):
                    data.pop("symbol", None)
                result[name] = _clean(data)
            except FMPError as e:
                result[name] = {"error": str(e)}
        if all(isinstance(result[k], dict) and "error" in result[k] for k in wanted):
            return err(result[wanted[0]]["error"])
        return out(result)
    except Exception as e:
        return err(f"{symbol}: {e}")


@mcp.tool()
def get_financial_scores(
    symbol: Annotated[str, Field(description=SYMBOL_DESC)],
) -> str:
    """Financial health scores: Altman Z-Score (bankruptcy risk: above ~3 is safe,
    below ~1.8 is distressed) and Piotroski F-Score (0-9, financial strength: 7-9 strong,
    0-3 weak), plus the inputs FMP uses to compute them (working capital, total assets,
    retained earnings, EBIT, market cap, liabilities, revenue).
    Use it for a quick "is this company financially solid?" check.
    Returns JSON with FMP's field names (altmanZScore, piotroskiScore...)."""
    try:
        s = normalize(symbol)
        scores = _first(fmp("financial-scores", symbol=s), "financial scores", s)
        scores.pop("symbol", None)
        return out(_clean(scores))
    except Exception as e:
        return err(f"{symbol}: {e}")


if __name__ == "__main__":
    # stdio: the client (Claude) launches the process and talks over stdin/stdout.
    # IMPORTANT: never use print() here; it corrupts the protocol. Use stderr.
    mcp.run(transport="stdio")
