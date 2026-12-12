"""Answer-quality scoring beyond the classification label.

Two questions a finance or claims lead actually asks:
1. Did the explanation name the real root cause? (keyword rubric per incident family)
2. Did it put the right dollar amounts on "real change" and "reporting error"? (within 1%)
Ground truth comes from the deterministic contract reconciliation, never from a model.

Both checks read the explanation the way a reviewer would. A cause keyword only counts
when it isn't negated earlier in its own clause ("no duplicate members"), and a dollar
amount only counts for a side when the nearest label in its sentence doesn't put it on
the other side, so swapping the real change and the error fails.
`scripts/scoring_eval.py` measures this on the recorded runs.
"""

import re

_AMOUNT = re.compile(
    r"(?<![\w.$])\$?\s?(?P<num>\d[\d,]*(?:\.\d+)?)"
    r"(?:\s?(?P<unit>k|K|thousand|M|mn|million|bn|billion)\b)?"
    r"(?P<pct>\s?%|\s?percent\b)?"
)
_UNITS = {"k": 1e3, "thousand": 1e3, "m": 1e6, "mn": 1e6, "million": 1e6, "bn": 1e9, "billion": 1e9}
_SENTENCE = re.compile(r"(?<=[.!?;])\s+|\n+")
_CLAUSE_START = re.compile(r"[.!?;:,\n]|\bbut\b|\bwhile\b|\bwhereas\b")
_NEGATION = re.compile(
    r"\b(?:no|not|never|without|none|nor|neither|zero)\b|n't\b|\bruled out\b|\brather than\b|\binstead of\b"
)
_REAL = re.compile(
    r"\bgenuine|\breal\b|\breally\b|run-?out|\bgrowth\b|\bgrew\b|\borganic|\bunderlying|\blegitimate"
    r"|\bcorrect(?:ed)?\b|\bactual|\btrue\b"
)
_ERROR = re.compile(
    r"\berror|\bbug|\bdefect|overstat|understat|\binflat|duplicat|\bdoubl|fan(?:ned|s)?[- ]?out"
    r"|\bwrong|\bincorrect|\bspurious|\bartifact|\bmistake|\bshortfall|\bdropp|\bmissing|\bexclud"
)


def _family(family):
    return family.split("_", 1)[1] if family.startswith(("realistic_", "healthcare_", "synpuf_")) else family


def _said(pattern, text):
    """True when the pattern matches somewhere it isn't negated earlier in the same clause."""
    for match in re.finditer(pattern, text):
        starts = [m.end() for m in _CLAUSE_START.finditer(text, 0, match.start())]
        clause = text[starts[-1] if starts else 0 : match.start()]
        if not _NEGATION.search(clause):
            return True
    return False


def root_cause_named(family, text, classification=None):
    t = (text or "").lower()
    f = _family(family)
    if f in {"duplicate_join", "crm_migration", "eligibility_spans"}:
        return _said(r"duplicat|fan(?:ned|s)?[- ]?out|multipl|doubl", t) and _said(r"join|customer|member|eligib|enrol", t)
    if f == "dropped_records":
        return _said(r"inner join|unmatched|drop|missing|exclud|lost", t)
    if f in {"date_filter", "cutoff_change", "service_date_cutoff"}:
        return _said(r"<=|\binclusive|\bexclusive|boundary|end[ -](?:date|bound)|upper bound|cut-?off", t)
    if f in {"status_filter", "pending_counted"}:
        return _said(r"pending", t)
    if f in {"growth", "holiday_growth", "runout_growth"}:
        return classification == "genuine_change"
    if f in {"ambiguous", "refund_policy", "reversal_policy"}:
        return _said(r"refund|reversal", t)
    return False


def _parse(match):
    try:
        value = abs(float(match.group("num").replace(",", "")))
    except ValueError:
        return None
    unit = match.group("unit")
    return value * _UNITS[unit.lower()] if unit else value


def amounts(text):
    """Dollar-like numbers in the text; percentages are not amounts."""
    values = []
    for match in _AMOUNT.finditer(text or ""):
        value = None if match.group("pct") else _parse(match)
        if value is not None:
            values.append(value)
    return values


def _side(sentence, start, end):
    """'real', 'error' or None: the label nearest to the amount at sentence[start:end]."""
    best = None
    for side, pattern in (("real", _REAL), ("error", _ERROR)):
        for m in pattern.finditer(sentence):
            if m.end() <= start:
                distance = start - m.end()
            elif m.start() >= end:
                distance = m.start() - end
            else:
                distance = 0
            if best is None or distance < best[0]:
                best = (distance, side)
    return best[1] if best else None


def labelled_amounts(text):
    """[(value, side)] for every dollar-like amount, side as in `_side`."""
    out = []
    for sentence in _SENTENCE.split(text or ""):
        lower = sentence.lower()
        for match in _AMOUNT.finditer(sentence):
            value = None if match.group("pct") else _parse(match)
            if value is not None:
                out.append((value, _side(lower, match.start(), match.end())))
    return out


def _close(value, cents):
    target = abs(cents) / 100
    return abs(value - target) <= max(0.01 * target, 1.0)


def _stated(cents, labelled, side):
    if cents == 0:
        return True
    return any(_close(value, cents) and label in (side, None) for value, label in labelled)


def dollar_split_correct(text, reconciliation):
    """True when the real change and the reporting error both appear with the right amounts,
    each on its own side of the explanation."""
    if not reconciliation:
        return None
    labelled = labelled_amounts(text)
    real, error = reconciliation["underlying_change_cents"], reconciliation["current_error_cents"]
    return _stated(real, labelled, "real") and _stated(error, labelled, "error")
