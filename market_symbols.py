"""Provider symbol conventions shared by the archival and daily readers."""
from urllib.parse import quote

CBOE_PREFIX = "https://cdn-api.cboe.com/api/global/us_indices/daily_prices/"
CBOE_OHLC = tuple((
    "XSP VIX VIX1D VIX9D VIX3M VIX6M VIX1Y VXN RVX VXD VXAPL VXAZN VXIBM VXGS VXGOG "
    "VXSMH SPOTVOL COR1M COR3M COR6M COR9M COR1Y COR10D COR30D COR70D COR90D"
).split())


def history_symbol(symbol, *, legacy_preview=False):
    if symbol == "NE.A":
        return "NE.WSA"
    if symbol.endswith(".W"):
        return symbol[:-2] + ".WS"
    # Preserve the vendor labels used to rebuild the original five-year preview.
    if not legacy_preview:
        if symbol.endswith(".R"):
            return symbol[:-2] + ".RT"
        if symbol.endswith(".U"):
            return symbol
    return symbol.replace("$", ".PR")


def history_url(code):
    return f"https://getmarkethistory.com/api/v1/bars/stocks/us/{quote(code, safe='')}/1d"
