"""Compensation parsing (SPEC.md 5.4). Prefer structured fields; otherwise regex the description
for the documented formats ($180,000 - $220,000, 180k-220k, $95/hr, $1,200/day, $200,000).

Strictness matters: descriptions are full of number pairs ("3 to 5 years", "manage 5 to 10 direct
reports") that must NOT be read as pay. A match therefore REQUIRES a monetary signal (a currency
symbol, a `k`/`K` suffix, or an explicit rate like /hr or per year) AND must clear a plausibility
range for its interval. A false hit would poison the comp-intelligence corpus (SPEC-MODULES 6.1).

The words beside a figure decide what it is, by an allowlist (D-SCORE-39661, D-SCORE-39664): it is
pay when a pay word belongs to it, or when it is a plain yearly range. Several ranges give the
lowest to the highest. "From", "starting at" and "+" give a minimum with no top, "up to" a top
with no minimum, and one plain figure is stored as both ends (its top is unknown:
margin.posted_comp_max). The top is unknown too when a higher figure is not certainly something
else. Unclear is kept by every rule (hard rule 4)."""

from __future__ import annotations

import re
from bisect import bisect_right
from dataclasses import dataclass
from itertools import islice

from kestrel.ingest.location import _STATE_NAMES, _US_STATES
from kestrel.ingest.places import _town_names

_HOURS_PER_YEAR = 2080
_DAYS_PER_YEAR = 260
_WEEKS_PER_YEAR = 52
_MONTHS_PER_YEAR = 12

_PERIOD = r"(?:hour|hr|day|week|wk|month|mo|year|yr|annum)s?\b"
# "a year" is left unread, so the year stays one ingest assumed (D-SCORE-920).
_UNIT = (r"(?:(?:\s*usd\b)?\s*\(?(?:(?:/|(?:per|an?(?!\s+(?:year|yr))|each|every)\b)\s*"
         r"(?P<unit>" + _PERIOD + r")"
         r"|(?P<adverb>(?:hour|week|month|year|annual)ly|daily)\b))?")
# The allowlist of currency marks (round 4). A bare "$" is USD only for a US posting, which
# normalize decides from the location (`Comp.bare_dollar`).
_CURRENCY = {"$": "USD", "US$": "USD", "USD$": "USD", "£": "GBP", "€": "EUR", "CA$": "CAD",
             "C$": "CAD", "CAD$": "CAD", "A$": "AUD", "AU$": "AUD", "AUD$": "AUD", "NZ$": "NZD",
             "NZD$": "NZD", "S$": "SGD", "SG$": "SGD", "SGD$": "SGD", "HK$": "HKD", "HKD$": "HKD",
             "R$": "BRL", "MX$": "MXN", "MXN$": "MXN"}
# A three-letter code written with spaces, tabs or no-break spaces (never a line break: a code
# ending one line is not the currency of a figure starting the next, round 7) before its dollar
# sign ("CAD $100k"): only the codes the allowlist spells as CODE$, so an ordinary word before a
# "$" ("pay $90k") stays a bare "$".
_SPACED_CODES = sorted(k[:-1] for k in _CURRENCY if k.endswith("$") and len(k) == 4)
# A currency mark: a pound or euro sign, or a dollar sign with an optional country prefix
# (CA$, C$, A$, AU$, NZ$, US$), so a Canadian or Australian dollar is never read as USD (#208).
# Any letter prefix is captured, then looked up in the allowlist below: an unlisted prefix is a
# currency nobody verified, never USD (round 4).
# Any other capitalized three-letter code before a spaced "$" ("BRL $5k") is captured too and,
# being unlisted, is a currency nobody verified: never a bare "$" and never USD.
_SYM = (r"(?:(?<![A-Za-z])(?:" + "|".join(_SPACED_CODES) + r"|(?-i:[A-Z]{3}))[ \t\u00a0]+\$"
        r"|(?<![A-Za-z])[A-Za-z]{1,3}\$|\$|£|€)")
# A figure; the "401" of a 401(k) plan is not one.
_NUM = r"(?!401\s*\(?k)\d[\d,]*(?:\.\d+)?"
# "$85,000+" is open at the top; "$85,000 + bonus" and "$85,000+$5,000" are not.
_PLUS = r"\+(?!\s*[\d$£€])"
_RANGE_RE = re.compile(
    # A match starts at a mark or a whole number, never at each space or digit: a posting of only
    # spaces or digits must not take minutes.
    r"(?P<between>\bbetween\s+)?(?:(?P<c1>" + _SYM + r")\s*|(?<!\d)(?<!\d,))"
    r"(?P<n1>" + _NUM + r")(?:\s*(?P<k1>[kK])\b)?"
    r"(?:\s*(?:/|(?:per|an?)\b)\s*(?P<first_unit>" + _PERIOD + r"))?"
    r"\s*(?:-|–|—|(?:up\s+)?to|(?(between)and|(?!)))\s*"
    r"(?P<c2>" + _SYM + r")?\s*(?P<n2>" + _NUM + r")(?:\s*(?P<k2>[kK])\b)?"
    r"(?P<plus>" + _PLUS + r")?" + _UNIT + r"(?P<end_plus>" + _PLUS + r")?",
    re.IGNORECASE,
)
# A single figure MUST carry a currency symbol to count (otherwise any lone number would match).
_SINGLE_RE = re.compile(
    r"(?P<c1>" + _SYM + r")\s*(?P<n1>" + _NUM + r")(?:\s*(?P<k1>[kK])\b)?(?P<plus>" + _PLUS + r")?"
    + _UNIT + r"(?P<end_plus>" + _PLUS + r")?", re.IGNORECASE
)

_BEFORE_CHARS, _AFTER_CHARS, _HEADING_WORDS = 300, 80, 6
# "Any number of", for a pattern that only ever sees that many characters before or after a figure:
# said in the pattern, so a code scanner can tell it is bounded (D-CI-40279).
_BEFORE_RUN, _AFTER_RUN = f"{{0,{_BEFORE_CHARS}}}", f"{{0,{_AFTER_CHARS}}}"

# What the words beside a figure say it is. A figure is pay only when a pay word belongs to it, or
# when it is a plain yearly range with nothing else it could be; every other figure is unclear,
# except one whose own words name other money. A role may be set aside on its top, so the top is
# known only when no unclear figure is higher (D-SCORE-39664).
_JOB = (r"(?:analyst|manager|director|coordinator|specialist|officer|lead|agent|administrator|"
        r"associate|assistant|representative|supervisor|clerk|accountant|writer|engineer|developer|"
        r"nurse|technician|designer|architect|planner|buyer|driver|teacher|underwriter|processor|"
        r"adjuster|counselor|therapist|consultant|scientist|editor|operator|inspector|mechanic|"
        r"electrician|attorney|paralegal|recruiter|auditor|controller|advisor|instructor|cashier|"
        r"cook|chef|counter|machinist|welder|programmer|intern|president|executive|worker)s?")
# "Budget Analyst: $70,000 - $80,000" names the job, not the money.
_NOT_A_JOB = r"\b(?![- ](?:\w+ )?" + _JOB + r"\b)"
_NAMED_PAY = re.compile(
    r"\b(?:(?:compensation|pay|salary|wages?)\s*(?:and|&|\+)\s*benefits|salar(?:y|ies)|wages?|"
    r"compensation|comp|remuneration|ote)\b", re.IGNORECASE)
_PAY_WORD = re.compile(
    _NAMED_PAY.pattern + r"|\b(?:pay|pays|paying|paid(?!\s+(?:time|leave|vacation|parental|sick))|"
    r"earn(?:s|ings?)?|base|rates?|hourly|this (?:job|role|position)(?=\s+is\b))\b", re.IGNORECASE)
# Money that is certainly not pay when no pay word is near it.
_OTHER_MONEY = re.compile(
    r"\b(?:bonus(?:es)?(?![- ]eligible)|sign(?:ing)?[- ]?on|signing|referrals?|stipends?|"
    r"reimburse\w*|allowances?|tuition|scholarships?|relocation|commissions?|quotas?|"
    r"deductibles?|premiums?|401\s?\(?k|hsa|fsa|match(?:es|ing)?|equity|stock|rsus?|per diem|"
    r"expenses?|gifts?|prizes?|grants?|discounts?|fees?|fines?|penalt(?:y|ies)|budgets?|"
    r"revenues?|sales (?:volume|goals?|targets?)|(?:in|annual) sales|payroll|profits?|turnover|"
    r"fund(?:s|ed|ing)?|raised|arr|mrr|aum|deals?|donat\w+|loans?|debts?|parking|hotels?|"
    r"housing|overtime|differentials?|extra)" + _NOT_A_JOB, re.IGNORECASE)
# Pay that is an extra, or someone else's: never the salary, whatever pay word it carries.
_EXTRA_PAY = re.compile(
    r"\b(?:on[- ]call|hardship|deferred|intern(?:ship)?s?|trainee(?:ship)?s?)" + _NOT_A_JOB,
    re.IGNORECASE)
# The posting is itself for an intern or a trainee, so their pay is its own pay.
_OWN_INTERN = re.compile(
    r"\A\W*(?:[A-Z][\w&/-]* ){0,5}(?:Intern|Internship|Trainee)\b(?=\s*[\n:,(–—-])"
    r"|(?i:\bthis (?:[\w-]+ ){0,2}"
    r"(?:internship|traineeship|(?:intern|trainee) (?:role|position|job))\b"
    r"|\bas an? (?:[\w-]+ ){0,3}(?:intern|trainee),? you\b"
    r"|\b(?:hiring|seeking|looking for) an? (?:[\w-]+ ){0,2}(?:intern|trainee)" + _NOT_A_JOB + ")")
_INTERN = re.compile(r"\b(?:intern(?:ship)?|trainee(?:ship)?)s?\b", re.IGNORECASE)
# Words that may name other money: a figure beside one is not pay, but it is not ignored either.
_MAYBE_OTHER = re.compile(
    r"\b(?:education|training|learning|professional development|retention|incentives?|benefits?|"
    r"insurance|coverage|retirement|pensions?|contributions?|contribute|wellness|child ?care|"
    r"meals?|awards?|assets|portfolios?|transactions?|orders?|projects?|accounts?|"
    r"contracts? (?:value|award|worth)|worth|valued?|sav(?:e[sd]?|ings?)|spend(?:ing)?|claims?|"
    r"sales|costs?|prices?|rents?|income|homes?|households?|famil(?:y|ies)|customers?|clients?|"
    r"users?|members?|patients?|students?|tenants?|sellers?|donors?|travel|lodging|moving|visa|"
    r"nights?|weekends?|holidays?|shifts?|additional|raises?|increases?|checks?|investments?|"
    r"capital|equipment|supplies|installed)" + _NOT_A_JOB + "|" + _EXTRA_PAY.pattern,
    re.IGNORECASE)
# "10k-50k users" counts people, not money.
_COUNT = re.compile(r"\s" + _AFTER_RUN + r"(?!for\b)(?:\w+\s+)?"
                    r"(?:users|customers|clients|employees|members|"
                    r"followers|households|units|people)\b", re.IGNORECASE)
# Words that say nothing about what a figure is.
_NEUTRAL = frozenset("""
    a an the of is are be at from to for in on up or and as this that these it its our we you your
    will can per between within across about around approximately approx roughly currently expected
    estimated anticipated target targeted typical posted listed new hiring hire hires range ranges
    ranging base annual annually yearly year years yr annum hourly hour hours hr daily day days
    weekly week weeks monthly month months starting starts start minimum min maximum max least most
    more less than no not over above below exceed gross total cash band scale grade level tier zone
    region area location locations place places city state metro remote remotely onsite hybrid other
    all any every each role roles position positions job jobs opening candidate candidates employee
    employees staff full part time full-time part-time fulltime senior junior mid entry usd dollar
    dollars us depending depends doe doq based commensurate with experience qualifications skills
    eligible offered offers offer works national nationwide rate rates salary salaries pay pays
    paid paying wage wages compensation comp remuneration ote earn earns earnings much high
    s sr jr i ii iii iv details see u.s offer who work working""".split())
_TOKEN = re.compile(r"[^\W\d_][\w'’.-]*")
_STATES = frozenset(name.lower() for name in _STATE_NAMES)
_FULL_BENEFITS = re.compile(
    r"\W" + _AFTER_RUN + r"(?:(?:full|great)\s+)?benefits(?:\s+included)?\W" + _AFTER_RUN,
    re.IGNORECASE)
_FILLER = (r"(?:[\s:(),-]|\b(?:of|is|are|at|from|an?|the|base|annual|hourly|salary|pay|rate|wage|"
           r"compensation|range|usd)\b)*$")
_FROM = re.compile(
    r"\b(?:from|start(?:s|ing)?|at least|minimum|min|over|above|more than|no less than|"
    r"not less than|upwards of)\b\.?" + _FILLER, re.IGNORECASE)
_UP_TO = re.compile(
    r"\b(?:up to|maximum|max|no more than|not (?:to )?exceed(?:ing)?|capped at|"
    r"as (?:much|high) as)\b\.?" + _FILLER, re.IGNORECASE)
_THEN_UP = re.compile(
    r"[\s(]" + _AFTER_RUN + r"(?:min(?:imum)?\b|"
    r"(?:and|or) (?:up(?! to)|above|more|higher)\b|to start\b)",
    re.IGNORECASE)
_OR_MORE = re.compile(
    r"\s" + _AFTER_RUN + r"(?:and|or) (?:up(?! to)|above|more|higher)\b", re.IGNORECASE)
_THEN_MAX = re.compile(r"[\s(]" + _AFTER_RUN + r"(?:max(?:imum)?|or less)\b", re.IGNORECASE)
_AN_END = re.compile(r"\b(?:min|max)(?:imum)?\b|\bup to\b", re.IGNORECASE)
# The period said before the figure ("Hourly rate: $25 - $30").
_PERIOD_BEFORE = re.compile(
    r"\b(hourly|day|daily|weekly|monthly|annual|yearly)\s+(?:base\s+)?"
    r"(?:rate|salary|pay|wages?|compensation|earnings)\b", re.IGNORECASE)
# A period or a unit of work Kestrel does not read ("biweekly", "per visit"): not a year.
_ODD_PERIOD = re.compile(
    r"^\s*/\s*[a-z]|\b(?:per|each|every)\s+(?!year|yr|annum)[a-z]|"
    r"\b(?:bi-?weekly|semi-?monthly|quarterly|weekly|monthly|daily|hourly|"
    r"a (?:day|week|month|shift)|an hour)\b", re.IGNORECASE)
# A client's budget for the work itself is what a lead pays.
_WORK_BUDGET = re.compile(
    r"\W" + _BEFORE_RUN + r"(?:project\s+|contract\s+)?budget\W" + _BEFORE_RUN + r"(?:is|of)?\W"
    + _BEFORE_RUN, re.IGNORECASE)
_THE_WORK = re.compile(r"\b(?:engagement|project|contract|gig)\b", re.IGNORECASE)
# A clause ends at a line break, a bullet, or the end of a sentence.
_CLAUSE_END = re.compile(
    r"[\n•]|(?<!\bmin)(?<!\bmax)(?<!\bapprox)[.!?;](?=\s|$)", re.IGNORECASE)
_JOINED = re.compile(r",(?!\d)|[+&;]|\s[-–—]\s|\b(?:plus|and|with|or|but|while|then)\b",
                     re.IGNORECASE)
_ALSO = re.compile(r"[+&]|\b(?:plus|and|with|or|but)\b", re.IGNORECASE)
_AFTER_ENDS = re.compile(
    r"[.,;:+&]|\s[-–—]\s|(?<!\d)(?!401\D)\d"
    r"|\b(?:plus|and|with|or|but|while|including|excluding|depend\w*|based|commensurate)\b",
    re.IGNORECASE)
# Money written without a mark Kestrel reads: never shown, but it may be a higher top.
_LOOSE_RE = re.compile(
    r"(?<![\w$£€.,])(?P<n1>" + _NUM + r")(?:\s*(?P<k1>k)\b"
    r"|(?=\s*(?:usd|cad|aud|eur|gbp|dollars)\b|\s+(?:per|a)\s+year\b|\s+annually\b))"
    r"|\b(?:usd|cad|aud|eur|gbp)\s*(?P<n2>\d[\d,]*(?:\.\d+)?)(?:\s*(?P<k2>k)\b)?", re.IGNORECASE)
# shortcut: only this many figures are read, and a posting with more has no known top; raise it
# if a real posting lists more.
_MAX_FIGURES = 300

# Plausibility bounds per interval; a match outside these is not compensation.
_PLAUSIBLE = {
    "year": (10_000, 5_000_000),
    "month": (500, 100_000),
    "week": (200, 25_000),
    "day": (50, 10_000),
    "hour": (5, 2_000),
}
# A period only the label states ("Weekly pay, $70,000 - $90,000") is not believed above this.
_LABEL_YEAR_LIMIT = 500_000


@dataclass
class Comp:
    min: float | None
    max: float | None
    currency: str
    interval: str
    # False when no currency was stated and USD was assumed ("80k-100k"; a board that sends no
    # currency), an unlisted mark, or a band whose two ends name different currencies: the
    # blocker check then never compares it with a USD floor (#208).
    currency_known: bool = True
    # The mark was a bare "$": USD only when the posting is in the US (normalize decides).
    bare_dollar: bool = False
    # False when no interval was stated and a year was assumed.
    interval_known: bool = True


def _amount(num: str, k: str | None) -> float:
    v = float(num.replace(",", ""))
    return v * 1000 if k else v


_INTERVAL_START = (("ho", "hour"), ("hr", "hour"), ("d", "day"), ("w", "week"), ("m", "month"))


def _interval(unit: str | None) -> str:
    low = (unit or "").lower()
    return next((name for start, name in _INTERVAL_START if low.startswith(start)), "year")


def _plausible(lo: float, hi: float, interval: str) -> bool:
    low, high = _PLAUSIBLE.get(interval, (0.0, 1e12))
    return lo >= low and hi <= high and hi >= lo


def _make(lo: float, hi: float, symbol: str | None, unit: str | None,
          other: str | None = None) -> Comp | None:
    interval = _interval(unit)
    lo, hi = min(lo, hi), max(lo, hi)
    if not _plausible(lo, hi, interval):
        return None
    first, second = (re.sub(r"\s+", "", m).upper() if m else None for m in (symbol, other))
    if first and first != "$" and first.endswith("$") and first in _CURRENCY and second == "$":
        # "CAD $100k - $120k": the code on the first figure names the band's dollar. A bare "$"
        # first and a code second ("$80k - C$100k") stays a mixed band.
        second = first
    marks = [m for m in (first, second) if m]
    codes = {_CURRENCY.get(m) for m in marks}
    known = bool(marks) and None not in codes and len(codes) == 1
    code = (codes.pop() or "USD") if known else "USD"
    return Comp(lo, hi, code, interval, currency_known=known,
                bare_dollar=known and all(m == "$" for m in marks), interval_known=bool(unit))


@dataclass
class _Figure:
    """One amount or range in the text, and what its words say."""

    start: int
    end: int
    comp: Comp | None  # None when it is money but no reading of it is plausible pay
    reach: float  # the highest it could be, per year; infinite when its period is unknown
    single: bool
    open_top: bool = False
    pay: bool = False


def _figure(m: re.Match, unit: str | None = None) -> _Figure | None:
    """A money match as a figure, or None when it is not money ("$25/hr to 40 hours")."""
    g = m.groupdict()
    single = "n2" not in g
    said = g["unit"] or g["adverb"]
    if single:
        v = _amount(g["n1"], g["k1"])
        lo, hi, second = v, v, None
    else:
        if not said and g["first_unit"] and g["c2"]:
            said = g["first_unit"]  # "$25/hr - $30"
        if g["first_unit"] and (not g["c2"] or _interval(g["first_unit"]) != _interval(said)):
            return None  # "$25/hr to 40 hours", "$90/hr - $700/day"
        k1, second = g["k1"], g["c2"]
        if g["k2"] and not k1 and (g["c1"] or second) and _amount(g["n1"], None) < 1000:
            k1 = g["k2"]  # "$180-220k"
        lo, hi = _amount(g["n1"], k1), _amount(g["n2"], g["k2"])
        marked = g["c1"] or second or k1 or g["k2"]
        if not marked and not said and min(lo, hi) < 10_000:
            return None  # a bare number pair ("3 to 5 years") is not compensation
        if not marked and said and _interval(said) != "year":
            return None  # "answer 100 to 200 a day"
        if not marked and not said:  # never shown, but it may be a higher top
            top = max(lo, hi)
            return _Figure(m.start(), m.end(), None, top, False) if top <= 5_000_000 else None
    comp = _make(lo, hi, g["c1"], said or unit, second)
    if comp is None:
        # As a year's pay it may still be a higher top. "$25 - $30" waits for its label's period.
        yearly = max(lo, hi) if _plausible(lo, hi, "year") else 0.0
        return _Figure(m.start(), m.end(), None, yearly, single)
    if not said and unit and (to_annual(comp.max, comp.interval) or 0) > _LABEL_YEAR_LIMIT:
        return _Figure(m.start(), m.end(), None, float("inf"), single)
    return _Figure(m.start(), m.end(), comp, to_annual(comp.max, comp.interval) or 0.0, single,
                   open_top=bool(g["plus"] or g["end_plus"]))


def _neutral(words: str, *, names: bool = False) -> bool:
    """No word that could say what a figure is. `names` also takes a capitalized word."""
    return all(t.lower().strip(".'’-") in _NEUTRAL or (names and t[0].isupper())
               for t in _TOKEN.findall(words))


def _plain_label(words: str) -> bool:
    """Nothing, a job or a place: what may stand before a yearly range with no pay word."""
    if _OTHER_MONEY.search(words) or _MAYBE_OTHER.search(words):
        return False
    if re.search(r"\b" + _JOB + r"\W*(?:[,(–—-][^$]*)?$", words, re.IGNORECASE):
        return True
    left = [t.strip(".'’-") for t in _TOKEN.findall(words)]
    at = 0
    while at < len(left):
        if left[at].lower() in _NEUTRAL or left[at] in _US_STATES:
            at += 1
            continue
        for size in (3, 2, 1):
            name = " ".join(left[at:at + size])
            if name[:1].isupper() and (name.lower() in _STATES or name.lower() in _town_names()):
                at += size
                break
        else:
            return False
    return True


def _called_pay(before: str, after: str) -> bool:
    """A pay word belongs to the figure: only neutral words between them, and no other money."""
    found = max(_PAY_WORD.finditer(before), key=re.Match.start, default=None)
    opened = after.rfind("(")  # "$60 - $70 an hour (on-call pay $15 an hour)": the next figure's
    if opened > after.rfind(")") and _EXTRA_PAY.search(after, opened):
        after = after[:opened]
    other = _OTHER_MONEY.search(after) or _EXTRA_PAY.search(after)
    if found:
        joined = 0
        for m in _JOINED.finditer(before, 0, found.start()):
            joined = m.end()
        owner, between = before[joined:found.start()], before[found.end():]
        if (_OTHER_MONEY.search(owner) or _MAYBE_OTHER.search(owner) or other
                or _OTHER_MONEY.search(between) or _MAYBE_OTHER.search(between)
                or not _neutral(between, names=True) or _ALSO.search(between)):
            return False
        if _NAMED_PAY.fullmatch(found.group()) and "," not in between:
            return True
        return _neutral(owner, names=True) and _plain_tail(after)
    m = _PAY_WORD.search(after)  # "$90,000 base salary"
    return bool(m and not other and not _MAYBE_OTHER.search(after)
                and _neutral(after) and _plain_label(_last_part(before)))


def _plain_tail(after: str) -> bool:
    return bool(_FULL_BENEFITS.fullmatch(after)) or (
        _neutral(after, names=True) and not _OTHER_MONEY.search(after)
        and not _MAYBE_OTHER.search(after))


def _last_part(words: str) -> str:
    return _JOINED.split(words)[-1]


def _set_end(fig: _Figure, before: str, after: str) -> None:
    """"From" leaves the top unknown, "up to" the minimum."""
    comp = fig.comp
    if comp is None:
        return
    if not fig.single:
        if fig.open_top or _OR_MORE.match(after):
            fig.open_top, comp.max = True, None
    elif _UP_TO.search(before) or _THEN_MAX.match(after):
        comp.min = None
        if fig.open_top or _OR_MORE.match(after):
            fig.open_top, comp.max = True, None  # "up to $90,000 or more" states nothing
    elif fig.open_top or _FROM.search(before) or _THEN_UP.match(after):
        comp.max = None


class _Clauses:
    def __init__(self, text: str) -> None:
        self.text = text
        self.ends = [(m.start(), m.end()) for m in _CLAUSE_END.finditer(text)]
        self.starts = [end for _, end in self.ends]

    def bounds(self, at: int) -> tuple[int, int, int]:
        """(start, end, index) of the clause that holds `at`."""
        i = bisect_right(self.starts, at)
        return (self.starts[i - 1] if i else 0,
                self.ends[i][0] if i < len(self.ends) else len(self.text), i)

    def end_after(self, at: int) -> int:
        return self.bounds(at)[1]

    def previous(self, i: int) -> tuple[int, int] | None:
        """The nearest clause before clause `i` that holds a word or a number."""
        for j in range(i - 1, max(i - 6, -1), -1):
            start = self.starts[j - 1] if j else 0
            if re.search(r"\w", self.text[start:self.ends[j][0]][:_BEFORE_CHARS]):
                return start, self.ends[j][0]
        return None


def _figures(text: str) -> tuple[list[_Figure], list[re.Match], bool]:
    """Every figure in the order written, its match, and whether there were too many to read."""
    found: list[tuple[re.Match, _Figure]] = []
    capped = False
    spans: list[tuple[int, int]] = []

    def add(matches, limit: int) -> None:
        nonlocal capped
        got: list[tuple[re.Match, _Figure]] = []
        taken = iter(sorted(spans))
        span = next(taken, None)
        for count, m in enumerate(matches):
            if count >= limit:
                capped = True
                break
            while span and span[1] <= m.start():
                span = next(taken, None)
            if span and span[0] < m.end():
                continue
            fig = _figure(m)
            if fig:
                got.append((m, fig))
        found.extend(got)
        spans.extend((f.start, f.end) for _, f in got)

    add((m for m in _RANGE_RE.finditer(text)
         if len(m["n1"]) > 4 or m["c1"] or m["c2"] or m["k1"] or m["k2"] or m["unit"]
         or m["adverb"]), _MAX_FIGURES)
    add(_SINGLE_RE.finditer(text), _MAX_FIGURES)
    found.sort(key=lambda pair: pair[1].start)
    return [f for _, f in found], [m for m, _ in found], capped


def _loose_reach(text: str, figures: list[_Figure]) -> list[_Figure]:
    """Unmarked amounts ("170k", "USD 170,000") outside every figure already read."""
    out: list[_Figure] = []
    at = 0
    for m in islice(_LOOSE_RE.finditer(text), _MAX_FIGURES):
        while at < len(figures) and figures[at].end <= m.start():
            at += 1
        if at < len(figures) and figures[at].start < m.end():
            continue
        v = _amount(m["n1"] or m["n2"], m["k1"] or m["k2"])
        if _plausible(v, v, "year"):
            out.append(_Figure(m.start(), m.end(), None, v, True))
    return out


def parse_comp(text: str | None) -> Comp | None:
    """The pay the text states, or None: from the lowest figure it calls pay to the highest. The
    top is None when it is not certain, which every rule keeps (hard rule 4)."""
    if not text:
        return None
    text = re.sub(r"\\([-.$,+])", r"\1", text)  # undo markdown escapes ("\-", "\.") from HTML
    text = re.sub(r"[*#`]", " ", text).replace("|", ":")  # emphasis; a table cell is a label
    if _OWN_INTERN.search(text):
        text = _INTERN.sub("Assistant", text)  # a job like any other
    figures, matches, capped = _figures(text)
    if not figures:
        return None
    clauses = _Clauses(text)
    pay: list[_Figure] = []
    unclear: list[float] = [float("inf")] if capped else []
    for i, m in enumerate(matches):
        got = _read(text, clauses, figures, i, m)
        if got.pay and got.comp:
            pay.append(got)
        elif got.reach:
            unclear.append(got.reach)
    if not pay:
        return None
    for loose in _loose_reach(text, figures):
        start, _, _ = clauses.bounds(loose.start)
        before = _last_part(text[max(start, loose.start - _BEFORE_CHARS):loose.start])
        after = _after(text, loose.end, clauses.end_after(loose.end))
        if not (_COUNT.match(after) or _certainly_other(before, after)):
            unclear.append(loose.reach)
    return _combine(pay, max(unclear, default=0.0))


def _after(text: str, start: int, end: int) -> str:
    """The figure's own words after it."""
    after = text[start:min(end, start + _AFTER_CHARS)]
    stop = _AFTER_ENDS.search(after)
    if stop and stop.group() == ":" and after[:stop.start()].strip():
        return ""  # words that end in a colon name what follows them, not this figure
    return after[:stop.start()] if stop else after


def _certainly_other(before: str, after: str) -> bool:
    """The money word stands right beside the figure: "Equity Research: $140,000" may be a job."""
    if _PAY_WORD.search(before) or _PAY_WORD.search(after):
        return False
    last = max(_OTHER_MONEY.finditer(before), key=re.Match.start, default=None)
    if last and _neutral(before[last.end():]):
        return True
    first = _OTHER_MONEY.search(after)
    return bool(first and len(_TOKEN.findall(after[:first.start()])) <= 2)


def _read(text: str, clauses: _Clauses, figures: list[_Figure], i: int, m: re.Match) -> _Figure:
    """Figure `i` with `pay` set when it is certainly pay, and `reach` 0 when it is certainly
    other money."""
    fig = figures[i]
    start, _, index = clauses.bounds(fig.start)
    previous = figures[i - 1] if i and figures[i - 1].end > start else None
    before = text[max(start, previous.end if previous else 0, fig.start - _BEFORE_CHARS):fig.start]
    stop = clauses.end_after(fig.end)
    if i + 1 < len(figures):
        stop = min(stop, figures[i + 1].start)
    rest = text[fig.end:min(stop, fig.end + _AFTER_CHARS)]
    after = _after(text, fig.end, stop)

    heading, follows_pay = "", bool(previous and previous.pay)
    line = clauses.previous(index) if previous is None else None
    if line:
        if i and figures[i - 1].end > line[0]:
            follows_pay = figures[i - 1].pay
        else:
            heading = text[line[0]:line[1]]
            if len(heading) > _BEFORE_CHARS or len(_TOKEN.findall(heading)) > _HEADING_WORDS:
                heading = ""
    under_other = bool(_OTHER_MONEY.search(heading) or _MAYBE_OTHER.search(heading))
    under_pay = bool(_PAY_WORD.search(heading)) and not under_other and _neutral(heading)

    called = _called_pay(before, after)
    # The text is the figure alone, as a pay field is ("$25 - $30 hourly", "Up to $60 an hour").
    opening = text[:fig.start]
    whole = (not re.search(r"\w", text[fig.end:]) and (
        not opening.strip() or (len(opening) < _AFTER_CHARS and not re.search(r"\d", opening)
                                and _neutral(opening) and bool(m["unit"] or m["adverb"]))))
    if not called and not under_other and _plain_tail(after):
        label = _last_part(before) if previous else before
        # "Minimum salary: $110,000" and "Maximum: $150,000" on the next line are one range.
        ends = (follows_pay and _neutral(before) and _AN_END.search(before + rest)
                and (fig.reach >= figures[i - 1].reach or "min" in before.lower()))
        called = bool(whole or ends or (under_pay and _plain_label(label)))
        if not called and not fig.single and fig.comp and fig.comp.interval == "year":
            called = _plain_label(label) and not _PAY_WORD.search(label)
        if (not called and _WORK_BUDGET.fullmatch(before) and fig.comp
                and (fig.comp.interval in ("hour", "day") or _THE_WORK.search(
                    text[fig.end:clauses.end_after(fig.end)][:_AFTER_CHARS]))):
            called = True

    if not (m["unit"] or m["adverb"]) and not (fig.comp and fig.comp.interval_known):
        said = _PERIOD_BEFORE.findall(before) or (
            _PERIOD_BEFORE.findall(heading) if under_pay else [])
        if _ODD_PERIOD.search(after):
            fig.comp, fig.reach = None, float("inf")
        elif said and called:
            again = _figure(m, said[-1])
            if again is None:
                fig.comp = None
            else:
                fig.comp, fig.reach = again.comp, again.reach
    _set_end(fig, before, rest)
    fig.pay = bool(called and fig.comp and (fig.comp.min or fig.comp.max))
    if not called and (_COUNT.match(after) or _certainly_other(_last_part(before), after)):
        fig.reach = 0.0
    return fig


def _combine(pay: list[_Figure], unclear: float) -> Comp | None:
    first = pay[0].comp
    if first is None:
        return None
    group = [f for f in pay if f.comp and f.comp.currency == first.currency
             and f.comp.currency_known == first.currency_known
             and f.comp.interval == first.interval]
    # Pay in another currency cannot be compared; pay for another period can, as a year of it.
    for f in pay:
        if f not in group:
            same = f.comp and f.comp.currency == first.currency
            unclear = max(unclear, f.reach if same else float("inf"))
    comps = [f.comp for f in group if f.comp]
    lows = [c.min for c in comps if c.min is not None]
    tops = [f.comp.max for f in group if f.comp and f.comp.max is not None and not f.single]
    tops += [f.comp.max for f in group if f.comp and f.single and f.comp.min is None
             and f.comp.max is not None]
    low = min(lows, default=None)
    top = max(tops, default=None)
    if top is None:
        # Figures that state no top. One plain figure is stored as both ends.
        if len(set(lows)) == 1 and all(c.max is not None for c in comps):
            top = low
    else:
        annual = to_annual(top, first.interval) or 0.0
        if max(unclear, max(f.reach for f in group)) > annual or any(
                f.open_top and f.reach >= annual for f in group):
            top = None
        elif low is not None and any(c.min is None and c.max is not None and c.max < low
                                     for c in comps):
            low = None
    if low is None and top is None:
        return None
    return Comp(low, top, first.currency, first.interval, first.currency_known,
                all(c.bare_dollar for c in comps), all(c.interval_known for c in comps))


def to_annual(value: float | None, interval: str | None) -> float | None:
    """Convert a rate to an annual figure (SPEC.md 5.4: hourly at 2080h). Returns None unchanged."""
    if value is None:
        return None
    match interval:
        case "hour":
            return value * _HOURS_PER_YEAR
        case "day":
            return value * _DAYS_PER_YEAR
        case "week":
            return value * _WEEKS_PER_YEAR
        case "month":
            return value * _MONTHS_PER_YEAR
        case _:
            return value
