"""
compat.py: does a print or filament preset belong to one of *your* printers?

A slicer's built-in profile folder holds presets for every printer the vendor
makes. Each process and filament preset says which printers it's for, in one of
two ways:

  compatible_printers            a list of printer preset names
  compatible_printers_condition  an expression, e.g.
      printer_notes=~/.*KOBRA_S1.*/ and nozzle_diameter[0]==0.4

This module answers "is this preset for any of the printers you picked?" so the
upload keeps only those as choices. It is deliberately forgiving: if it can't
understand a condition, it keeps the preset rather than hiding something useful.
"""
import re


def _as_text(value) -> str:
    """Join list values the way Orca compares them ("a;b"), else plain text."""
    if isinstance(value, list):
        return ";".join(str(v) for v in value)
    return "" if value is None else str(value)


def _value(printer: dict, key: str, index: int | None):
    v = printer.get(key)
    if index is not None and isinstance(v, list):
        return v[index] if index < len(v) else None
    return v


# One test in a condition: key=~/regex/, key!~/regex/, key[0]==0.4, key=="text", key!=x
_TEST = re.compile(
    r"""^\s*(?P<key>[a-z_][a-z0-9_]*)(?:\[(?P<idx>\d+)\])?\s*
        (?P<op>=~|!~|==|!=|>=|<=|>|<)\s*
        (?P<val>/.*?/|"[^"]*"|'[^']*'|[^\s()]+)\s*$""", re.X)


def _test(clause: str, printer: dict):
    m = _TEST.match(clause)
    if not m:
        return None                                   # don't understand it
    key, op, raw = m.group("key"), m.group("op"), m.group("val")
    idx = int(m.group("idx")) if m.group("idx") is not None else None
    actual = _value(printer, key, idx)
    if op in ("=~", "!~"):
        pattern = raw.strip("/")
        hit = re.search(pattern, _as_text(actual), re.S) is not None
        return hit if op == "=~" else not hit
    want = raw.strip("\"'")
    try:
        a, b = float(_as_text(actual)), float(want)
    except ValueError:
        a, b = _as_text(actual), want
    return {"==": a == b, "!=": a != b, ">": a > b, "<": a < b,
            ">=": a >= b, "<=": a <= b}[op]


def condition_matches(condition: str, printer: dict):
    """
    Evaluate an Orca compatibility condition against one printer preset.
    Supports and/or (and before or) and simple parentheses-free tests.
    Returns True/False, or None if the condition isn't understood.
    """
    cond = condition.strip()
    if not cond:
        return True
    # Parentheses are rare in vendor presets; strip a single outer pair.
    if cond.startswith("(") and cond.endswith(")") and cond.count("(") == 1:
        cond = cond[1:-1]
    if "(" in cond or ")" in cond:
        return None
    any_or = False
    for alternative in re.split(r"\s+or\s+", cond):
        all_and = True
        for clause in re.split(r"\s+and\s+", alternative):
            r = _test(clause, printer)
            if r is None:
                return None
            all_and = all_and and r
        any_or = any_or or all_and
    return any_or


def fits(preset: dict, printers: dict) -> bool:
    """
    preset: a flattened process or filament preset (compat fields still present).
    printers: {name: flattened printer preset} for the printers you picked.
    """
    names = preset.get("compatible_printers") or []
    if isinstance(names, str):
        names = [n for n in names.split(";") if n]
    if names:
        return any(n in printers for n in names)
    cond = preset.get("compatible_printers_condition") or ""
    if isinstance(cond, list):
        cond = cond[0] if cond else ""
    if not cond.strip():
        return True                     # a generic preset: fits any printer
    results = [condition_matches(cond, p) for p in printers.values()]
    if any(r is None for r in results):
        return True                     # couldn't tell: keep it
    return any(results)


# ---------------------------------------------------------------------------
# Matching presets to one of your stored printers (for the Slice page)
# ---------------------------------------------------------------------------

_NOZZLE_IN_NAME = re.compile(r"(\d+(?:\.\d+)?)\s*(?:mm\s*)?nozzle", re.I)


def nozzle_of(printer: dict):
    v = printer.get("nozzle_diameter")
    if isinstance(v, list):
        v = v[0] if v else None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def nozzle_in_name(name: str):
    m = _NOZZLE_IN_NAME.search(name or "")
    return float(m.group(1)) if m else None


def is_printer(listed: str, name: str, printer: dict, parents=()) -> bool:
    """
    Is the printer preset named `listed` (from a compatible_printers list) this
    printer? True for the printer itself or one it was copied from. A copy you
    made in your slicer ("... 0.4 nozzle - Copy") isn't on any list, so it also
    counts as `listed` when that name is its printer model plus the same nozzle
    size, e.g. "Anycubic Kobra S1 0.4 nozzle". The rest of the name has to be
    only the nozzle, so "Kobra S1 Max" never matches a "Kobra S1".
    """
    if listed == name or listed in parents:
        return True
    model = str(printer.get("printer_model") or "").strip()
    if not model or not listed.startswith(model):
        return False
    rest = listed[len(model):].strip()
    if rest and not re.fullmatch(r"\d+(?:\.\d+)?\s*(?:mm\s*)?nozzle", rest, re.I):
        return False
    want = nozzle_in_name(rest) or 0.4          # Orca's names leave out the 0.4 default
    have = nozzle_of(printer)
    return have is not None and abs(want - have) < 1e-6


def fits_printer(preset_name: str, compat_info: dict, name: str, printer: dict, parents=()) -> bool:
    """
    Does a stored process or filament preset suit one stored printer?
    compat_info is what the preset said before it was stored (its
    compatible_printers list or condition). A nozzle size in the preset's own
    name ("@Anycubic Kobra S1 0.25 nozzle") must also match the printer's.
    Anything that can't be judged is shown rather than hidden.
    """
    have = nozzle_of(printer)
    named = nozzle_in_name(preset_name.split("@", 1)[1] if "@" in preset_name else "")
    if named is not None and have is not None and abs(named - have) > 1e-6:
        return False
    names = (compat_info or {}).get("compatible_printers") or []
    if isinstance(names, str):
        names = [n for n in names.split(";") if n]
    if names:
        return any(is_printer(n, name, printer, parents) for n in names)
    cond = (compat_info or {}).get("compatible_printers_condition") or ""
    if isinstance(cond, list):
        cond = cond[0] if cond else ""
    if cond.strip():
        return condition_matches(cond, printer) is not False
    return True
