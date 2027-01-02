"""Derive a second drawdown interpretation only for an unambiguous rule group."""
from collections import Counter
from decimal import Decimal
from hashlib import sha256
import json

from screen_data import read_json
from screen_pool import MIN_LISTING_YEARS, MIN_MARKET_CAP_USD
from tdx_engine import RuleError, compile_rules

DEMO = "强度:=EXTDATA_USER(3,0)/10; 趋势:=C>MA(C,30); 趋势 AND 强度>=90;"


def compatible(rules):
    """Translate a complete MDD block. Never guess private variable names or limits."""
    edits = {}
    for i, rule in enumerate(rules):
        match rule.tree:
            case ("MDD", "H", "L", float(n)) if n.is_integer() and n > 0:
                pass
            case _:
                continue
        if i < 4 or not rule.name:
            return None
        peak, trough, high, low = rules[i-4:i]
        a, b, c, d, value = peak.name, trough.name, high.name, low.name, rule.name
        positive = (">", rule.tree, 0.)
        if (peak.tree != ("MDDPEAKBARS", "H", "L", n)
                or trough.tree != ("MDDTROUGHBARS", "H", "L", n)
                or high.tree != ("IF", positive, ("REF", "H", a), 0.)
                or low.tree != ("IF", positive, ("REF", "L", b), 0.)):
            return None
        limits = [r for r in rules[i+1:] if isinstance(r.tree, tuple)
                  and r.tree[:2] == ("<=", value) and isinstance(r.tree[2], float)]
        if not limits:
            return None
        edits.update({a: f"HHVBARS(H,{int(n)})", b: f"IF({a}=0,0,LLVBARS(L,{a}))",
                      c: f"REF(H,{a})", d: f"REF(L,{b})", value: f"({c}-{d})/{c}"})
        for limit in limits:
            threshold = format(Decimal(str(limit.tree[2])), "f")
            edits[limit.name] = f"({limit.source}) AND COUNT({value}>{threshold},{a})=0"
    if not edits or any("MDD" in r.source.upper() and r.name not in edits for r in rules):
        return None
    return compile_rules(";".join((r.name + ":=" if r.name else "") + edits.get(r.name, r.source)
                                  for r in rules))


def select(rules, layout):
    alternative = compatible(rules)
    mode = layout.get("drawdownMode", "window" if alternative else "custom")
    if mode == "tdx" and alternative:
        return (alternative, "tdx"), (rules, "window")
    if mode == "window" and alternative:
        return (rules, "window"), (alternative, "tdx")
    if mode != "custom":
        raise RuleError("回撤模式与当前公式不匹配，请核对完整的高低点、回撤幅度及阈值表达式")
    return (rules, "custom"), None


def describe(rules, mode, meta, labels, minimum):
    spec = [mode, [(r.name, r.tree) for r in rules], meta["history"], meta["requireAll"],
            "pool-before-ranking", minimum, MIN_LISTING_YEARS]
    if meta["requireAll"]:
        spec.append("complete-windows-v2")
    identifier = sha256(json.dumps(spec, ensure_ascii=False, allow_nan=False).encode()).hexdigest()[:16]
    return dict(meta, strategyId=identifier, drawdownMode=mode, completeWindows=meta["requireAll"],
                minMarketCap=minimum, minListingYears=MIN_LISTING_YEARS, capUniverse=True, excludeUSDepositary=True,
                rules=[dict(name=r.name, expr=r.source, label=labels.get(r.name, "")) for r in rules])


def strategies(root, *, require_private=False):
    source = root / "strategy.tdx"
    if require_private and (not source.is_file() or not (root / "strategy.json").is_file()):
        raise RuleError("缺少私有策略或配置，暂停云端发布")
    layout = read_json(root / "strategy.json", {})
    if not isinstance(layout, dict):
        raise RuleError("策略配置格式不正确")
    rules = compile_rules(source.read_text(encoding="utf-8-sig") if source.is_file() else DEMO)
    names = [r.name for r in rules[:-1]]
    branches = layout.get("branches", {})
    if not isinstance(branches, dict) or not all(k in names and isinstance(v, list) and
           all(i in names for i in v) for k, v in branches.items()):
        raise RuleError("请核对 strategy.json 中的分组和变量名")
    labels = layout.get("labels", {})
    meta = dict(title=layout.get("title", "本地策略" if source.exists() else "示例 · 价格与强度"),
                branches=branches, percent=layout.get("percent", []),
                history=int(layout.get("history", 1)), requireAll=bool(layout.get("requireAll", False)))
    if not 1 <= meta["history"] <= 10000:
        raise RuleError("最少日线数不正确")
    selected, second = select(rules, layout)

    def program(pair):
        program, mode = pair
        return program, describe(program, mode, meta, labels, MIN_MARKET_CAP_USD)

    return program(selected), program(second) if second else None


def differences(rows, other, meta):
    """Send only changed columns. The alternative is never written into historical ranks."""
    added, removed, changes = [], [], {}
    for row, alt in zip(rows, other, strict=True):
        symbol = row["symbol"]
        if symbol != alt["symbol"] or row["securityId"] != alt["securityId"]:
            raise ValueError("两个模式的证券身份不一致")
        if (row["status"] == "pass") != (alt["status"] == "pass"):
            (added if alt["status"] == "pass" else removed).append(symbol)
        diff = {k: alt[k] for k in ("status", "issues", "hits", "cumulativeCount") if row[k] != alt[k]}
        values = [[i, v] for i, v in enumerate(alt["values"]) if row["values"][i] != v]
        if values:
            diff["columns"] = values
        if diff:
            changes[symbol] = diff
    return dict(meta=meta, counts=dict(Counter(r["status"] for r in other)),
                added=added, removed=removed, changes=changes)
