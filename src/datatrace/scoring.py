"""Answer-quality scoring beyond the classification label.

Two questions a finance or claims lead actually asks:
1. Did the explanation name the real root cause? (keyword rubric per incident family)
2. Did it put the right dollar amounts on "real change" and "reporting error"? (within 1%)
Ground truth comes from the deterministic contract reconciliation, never from a model.

Both checks read the explanation the way a reviewer would. A cause keyword only counts
when it isn't negated earlier in its own clause ("no duplicate members"), and a dollar
amount only counts for a side when the nearest label in its sentence doesn't put it on
the other side, so swapping the real change and the error fails, and an amount the
explanation denies ("the error was not $649,400") does not count as stating it. Amounts are signed: a
minus sign, accounting brackets or the nearest direction word in the clause ("fell",
"understated", "rose", "overstated") must agree with the sign of the reconciled amount,
so the right size in the wrong direction fails. When a side should be zero, an explanation
that puts a nonzero amount on it fails too.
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

_DOWN = re.compile(
    r"\b(?:decreas\w*|declin\w*|fell|fall(?:s|ing|en)?|drop(?:s|ped)? by|lower(?:ed)?|reduc\w*|shr[aiu]nk\w*"
    r"|down|understat\w*|under-?report\w*|under-?count\w*|too low)\b"
)
_UP = re.compile(
    r"\b(?:increas\w*|rose|rise[sn]?|rising|grew|grow(?:s|ing|th)?|up|higher|rais\w*|overstat\w*"
    r"|over-?report\w*|over-?count\w*|inflat\w*|too high)\b"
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


_AND = re.compile(r"\band\b")
_ACROSS_AND = 10_000


def _side(sentence, start, end):
    """'real', 'error' or None: the label nearest to the amount at sentence[start:end].

    A label on the far side of an "and" loses to any label on the near side, so in "real
    growth was about $5 thousand and the duplicate error was..." the $5 thousand stays real
    even though "duplicate" is fewer characters away than "growth".
    """
    best = None
    for side, pattern in (("real", _REAL), ("error", _ERROR)):
        for m in pattern.finditer(sentence):
            if m.end() <= start:
                distance = start - m.end()
                between = sentence[m.end() : start]
            elif m.start() >= end:
                distance = m.start() - end
                between = sentence[end : m.start()]
            else:
                distance = 0
                between = ""
            if _AND.search(between):
                distance += _ACROSS_AND
            if best is None or distance < best[0]:
                best = (distance, side)
    return best[1] if best else None


def _clause(sentence, start, end):
    """Bounds of the clause around sentence[start:end]."""
    before = [m.end() for m in _CLAUSE_START.finditer(sentence, 0, start)]
    after = [m.start() for m in _CLAUSE_START.finditer(sentence, end)]
    # "No real change and the reporting error was $X" has two explicitly
    # different sides. Do not carry the first side's negation or direction
    # into the second. Keep conjunctions within the same side joined.
    for m in _AND.finditer(sentence):
        left, right = sentence[:m.start()], sentence[m.end():]
        different = (_REAL.search(left) and _ERROR.search(right)
                     or _ERROR.search(left) and _REAL.search(right))
        if different:
            if m.end() <= start:
                before.append(m.end())
            elif m.start() >= end:
                after.append(m.start())
    return max(before, default=0), min(after, default=len(sentence))


def _sign(sentence, start, end):
    """+1, -1 or 0 (not stated) for the amount at sentence[start:end]: an explicit sign or
    accounting brackets first, else the nearest direction word in its clause."""
    lead = sentence[:start].rstrip()
    if lead.endswith(("-", "\u2212")) or (lead.endswith("(") and sentence[end:].lstrip().startswith(")")):
        return -1
    if lead.endswith("+"):
        return 1
    lo, hi = _clause(sentence, start, end)
    best = None
    for sign, pattern in ((1, _UP), (-1, _DOWN)):
        for m in pattern.finditer(sentence, lo, hi):
            distance = start - m.end() if m.end() <= start else max(0, m.start() - end)
            if best is None or distance < best[0]:
                best = (distance, sign)
    return best[1] if best else 0


_MONEY_AFTER = re.compile(r"\s?(?:cents?\b|dollars?\b|usd\b)")


def _amounts_with_context(text):
    """(value in dollars, written as money, sentence, start, end) for each dollar-like amount."""
    for sentence in _SENTENCE.split(text or ""):
        lower = sentence.lower()
        for match in _AMOUNT.finditer(sentence):
            value = None if match.group("pct") else _parse(match)
            if value is None:
                continue
            after = _MONEY_AFTER.match(lower, match.end())
            if after and after.group(0).strip().startswith("cent"):
                value /= 100
            money = "$" in match.group(0) or bool(match.group("unit")) or bool(after)
            yield value, money, lower, match.start(), match.end()


def labelled_amounts(text):
    """[(value, side)] for every dollar-like amount, side as in `_side`."""
    return [(value, _side(s, a, b)) for value, _, s, a, b in _amounts_with_context(text)]


def signed_amounts(text):
    """[(value, side, sign, negated, money)]: side as in `_side`, sign as in `_sign`, whether the
    amount's clause is negated ("there is no error of $5"), and whether it is written as money."""
    return [amount[:5] for amount in _signed_with_clause_labels(text)]


def _signed_with_clause_labels(text):
    """As `signed_amounts`, plus the set of labels ('real', 'error') written in the amount's own
    clause, which tells an explicit label apart from one borrowed from a neighbouring clause, and
    whether a negation comes before the amount in that clause ("the error was not $649,400"),
    which denies the amount itself rather than something else in the clause."""
    out = []
    for value, money, s, a, b in _amounts_with_context(text):
        lo, hi = _clause(s, a, b)
        clause = s[lo:hi]
        labels = {side for side, pattern in (("real", _REAL), ("error", _ERROR)) if pattern.search(clause)}
        denied = bool(_NEGATION.search(s[lo:a]))
        out.append((value, _side(s, a, b), _sign(s, a, b), bool(_NEGATION.search(clause)), money, labels, denied))
    return out


def _close(value, cents):
    target = abs(cents) / 100
    return abs(value - target) <= max(0.01 * target, 1.0)


def _levels(reconciliation):
    """Totals the explanation may quote (revenue before and after, reported or expected); they are
    levels, not changes, so they never count as a claimed change or error."""
    out = []
    for key in ("previous_expected_cents", "current_expected_cents"):
        if reconciliation.get(key) is not None:
            out.append(reconciliation[key])
    for level, err in (("previous_expected_cents", "previous_error_cents"), ("current_expected_cents", "current_error_cents")):
        if reconciliation.get(level) is not None and reconciliation.get(err) is not None:
            out.append(reconciliation[level] + reconciliation[err])
    return [c for c in out if c]


def _stated(cents, amounts, side, other_cents, levels=()):
    if cents == 0:
        # Nothing should sit on this side. A nonzero money amount the explanation puts there,
        # without denying it, contradicts the reconciliation, unless it is a quoted total, or
        # it is the other side's amount and only picked up this side's label from a
        # neighbouring clause. An amount whose own clause labels it this side, and not the
        # other, is an explicit claim and always counts.
        other = "error" if side == "real" else "real"
        return not any(
            label == side
            and money
            and value > 1.0
            and not negated
            and not (other_cents and _close(value, other_cents) and (side not in labels or other in labels))
            and not any(_close(value, level) for level in levels)
            for value, label, _, negated, money, labels, _denied in amounts
        )
    # A denied amount ("the error was not $649,400") is not a claim of that amount.
    want = 1 if cents > 0 else -1
    return any(
        _close(value, cents) and label in (side, None) and sign in (0, want) and not denied and money
        for value, label, sign, _neg, money, _labels, denied in amounts
    )


def dollar_split_correct(text, reconciliation):
    """True when the real change and the reporting error both appear with the right signed
    amounts, each on its own side of the explanation, and a side that should be zero carries
    no amount."""
    if not reconciliation:
        return None
    found = _signed_with_clause_labels(text)
    real, error = reconciliation["underlying_change_cents"], reconciliation["current_error_cents"]
    levels = _levels(reconciliation)
    return _stated(real, found, "real", error, levels) and _stated(error, found, "error", real, levels)
